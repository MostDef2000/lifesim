/* R6 (#504): lens inspection controller.
   Extracted from backend/app/web/app.js: ONE owner of the visual-inspection
   flight state — the active selection, the POST + 2s poll (max 60 GETs),
   the received DTOs and the breadcrumb ancestry. Rendering and input
   adapters stay in app.js; this module touches no DOM, no scene and no WS,
   and never submits a gameplay command. The server stays authoritative for
   snapshot identity, dedupe, access and reuse — the client keeps only the
   current chain and infers no rights, hashes or cache keys.
   Dependency direction (R2/R4/R6): entry -> lens; this module imports
   nothing and receives {api, getSession, getActivity} from the entry. */
"use strict";

const LENS_HTTP_ERRORS = {
  403: "Наблюдение недоступно этому персонажу.",
  404: "Место или объект недоступны для осмотра.",
  409: "Снимок ещё не готов или его нельзя повторить.",
  422: "Не удалось осмотреть выбранную область.",
  429: "Лимит осмотров достигнут. Попробуйте позже.",
  503: "Сервис осмотра недоступен.",
};
const LENS_REFUSAL_REASONS = {
  OUT_OF_REACH: "Выбранная деталь вне досягаемости с этого места.",
  NOT_VISIBLE: "Выбранное сейчас не видно с этого места.",
  CLOSED: "Это место закрыто для осмотра.",
  UNAVAILABLE: "Осмотр сейчас недоступен.",
};
const GEOMETRY_FIELDS = ["anchor_offset", "surface_kind", "surface_part",
  "depth", "camera3d", "viewport", "parent_location_id", "entity_version"];

function lensTargetLabel(target) {
  const kind = target && target.kind;
  return { world_object: "Объект", character: "Персонаж", location: "Место",
    region: "Район", creature: "Существо" }[kind] || "Снимок";
}

function deepEqual(a, b) {
  if (a === b) return true;
  if (typeof a !== typeof b || a == null || b == null) return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    return Array.isArray(a) && Array.isArray(b) && a.length === b.length
      && a.every((v, i) => deepEqual(v, b[i]));
  }
  if (typeof a === "object") {
    const ka = Object.keys(a), kb = Object.keys(b);
    return ka.length === kb.length
      && ka.every((k) => Object.prototype.hasOwnProperty.call(b, k) && deepEqual(a[k], b[k]));
  }
  return false;
}

export function createLensController(options) {
  const api = options.api;
  const getSession = options.getSession || (() => ({ user: null, character: null }));
  const getActivity = options.getActivity || (() => null);

  let disposed = false;
  let status = "idle";  // idle|submitting|pending|ready|failed|unavailable|refused|stopped
  let stack = [];
  let epoch = 0;
  let activeFlight = null;  // {epoch,userRef,charId,controller,timer,waitResolve,kind,body,promise}
  const listeners = new Set();

  function sessionNow() {
    const s = getSession() || {};
    return { user: s.user || null, character: s.character || null };
  }

  function frameNow() {
    return stack.length ? stack[stack.length - 1] : null;
  }

  // Snapshots are copies: the view must never mutate controller-owned
  // frames. Activity staleness is computed here from the live activity
  // reader instead of being written back by the view.
  function snapshotFrame(frame) {
    const copy = { ...frame };
    const ctx = frame.activityContext;
    if (ctx) {
      let act = null;
      try { act = getActivity(ctx.character_id); } catch (e) { act = null; }
      const nowKey = act ? `${act.activity}|${act.slot}` : "";
      if (nowKey !== `${ctx.activity}|${ctx.slot}`) copy.activityStale = true;
    }
    return copy;
  }

  function getSnapshot() {
    const frames = stack.map(snapshotFrame);
    return { status, stack: frames,
      frame: frames.length ? frames[frames.length - 1] : null, epoch };
  }

  function notify() {
    const snap = getSnapshot();
    for (const fn of [...listeners]) {
      try { fn(snap); } catch (e) { /* isolated: the lens outlives a bad view */ }
    }
  }

  function subscribe(fn) {
    if (disposed || typeof fn !== "function") return () => {};
    listeners.add(fn);
    return () => { listeners.delete(fn); };
  }

  function isCurrent(flight) {
    if (!flight || disposed || flight !== activeFlight) return false;
    const { user, character } = sessionNow();
    return flight.userRef === user
      && String(character && character.id) === flight.charId;
  }

  // Invalidate-before-abort: the flight stops being current first, then its
  // transport is aborted and its poll wait is woken so the loop can observe
  // its own staleness and commit nothing.
  function invalidateActive() {
    const flight = activeFlight;
    if (!flight) return;
    activeFlight = null;
    if (flight.timer) { clearTimeout(flight.timer); flight.timer = null; }
    if (flight.controller) {
      try { flight.controller.abort(); } catch (e) { /* already closed */ }
    }
    if (flight.waitResolve) {
      const resolve = flight.waitResolve;
      flight.waitResolve = null;
      resolve();
    }
  }

  function beginFlight(kind, body) {
    invalidateActive();
    epoch += 1;
    const { user, character } = sessionNow();
    let controller = null;
    try { controller = new AbortController(); } catch (e) { controller = null; }
    const flight = {
      epoch, kind, body: body || null,
      userRef: user, charId: String(character && character.id),
      controller, timer: null, waitResolve: null, promise: null,
    };
    activeFlight = flight;
    return flight;
  }

  // Terminal transitions clear the active flight: isCurrent() is false
  // for a completed flight and retry()/cancel() see no live owner.
  function finishFlight(flight) {
    if (activeFlight === flight) activeFlight = null;
  }

  function flightOpts(flight) {
    const opts = { lensFlight: flight };
    if (flight.controller) opts.signal = flight.controller.signal;
    return opts;
  }

  function waitPoll(flight) {
    return new Promise((resolve) => {
      flight.waitResolve = resolve;
      flight.timer = setTimeout(() => {
        flight.timer = null;
        flight.waitResolve = null;
        resolve();
      }, 2000);
    });
  }

  function buildBody(selection, characterId) {
    const body = {
      observer_character_id: String(characterId),
      target: selection.target,
      area: selection.area,
      camera: selection.camera || { view: "scene", yaw: 0, pitch: 0, zoom: 1 },
    };
    const geom = selection.geometry || {};
    for (const field of GEOMETRY_FIELDS) {
      if (geom[field] !== undefined && geom[field] !== null) body[field] = geom[field];
    }
    if (selection.parentObservationId != null) {
      body.parent_observation_id = selection.parentObservationId;
    } else if (selection.sourceAssetId != null) {
      body.source_asset_id = selection.sourceAssetId;
    }
    return body;
  }

  function statusForDto(dto) {
    if (dto.status === "ready") return "ready";
    if (dto.status === "pending") return "pending";
    if (dto.status === "failed" || dto.status === "unavailable") return dto.status;
    return "failed";
  }

  function applyError(frame, error) {
    frame.error = error || null;
    frame.message = LENS_HTTP_ERRORS[error && error.status]
      || "Не удалось получить снимок.";
    const refusal = /OUT_OF_REACH|NOT_VISIBLE|CLOSED|UNAVAILABLE/
      .exec(String((error && (error.detail || error.message)) || ""));
    if (refusal) {
      frame.message = LENS_REFUSAL_REASONS[refusal[0]];
      frame.refused = true;
      return "refused";
    }
    if (error && error.status === 429 && /^\d+$/.test(error.retryAfter || "")) {
      frame.message += ` Повторный запрос через ${error.retryAfter} сек.`;
    }
    return error && error.status === 503 ? "unavailable" : "failed";
  }

  // One POST flight (fresh or retry:true) plus its pending poll. Resolves
  // {error, frame, status} for a current flight, {stale:true} otherwise;
  // HTTP failures are committed to the frame, never thrown to the view.
  async function runPostFlight(frame, retryFlag) {
    const flight = beginFlight("post", frame.body);
    frame.pending = true;
    frame.refused = false;
    frame.retryable = false;
    frame.error = null;
    frame.message = "Готовим снимок…";
    status = "submitting";
    notify();
    let outcome = { error: null, frame, status };
    try {
      const body = retryFlag ? { ...frame.body, retry: true } : frame.body;
      let response = await api("/visual/observations",
        { method: "POST", body, ...flightOpts(flight) });
      for (let attempt = 0; isCurrent(flight); attempt++) {
        const dto = response && response.observation;
        if (!dto || dto.id == null) throw new Error("Missing observation");
        frame.pendingId = dto.id;
        frame.fragment = dto.fragment_url || frame.fragment;
        if (dto.status !== "pending") {
          frame.dto = dto;
          if (dto.status !== "ready" || !dto.asset || !dto.asset.url) {
            frame.retryable = dto.retryable === true;
            frame.message = "Снимок недоступен."
              + (dto.error_code ? ` (${dto.error_code})` : "");
          }
          status = statusForDto(dto);
          break;
        }
        status = "pending";
        if (attempt === 60) {
          frame.message = "Снимок ещё не готов. Ожидание остановлено.";
          status = "stopped";
          break;
        }
        notify();
        await waitPoll(flight);
        if (!isCurrent(flight)) return { stale: true };
        response = await api(`/visual/observations/${dto.id}`, flightOpts(flight));
        const next = response && response.observation;
        if (next && next.id != null && String(next.id) !== String(dto.id)) {
          throw new Error("Observation id mismatch");
        }
      }
      if (!isCurrent(flight)) return { stale: true };
    } catch (error) {
      if (!isCurrent(flight)) return { stale: true };
      status = applyError(frame, error);
      outcome = { error, frame, status };
    }
    if (!isCurrent(flight)) return { stale: true };
    frame.pending = false;
    outcome.status = status;
    finishFlight(flight);
    notify();
    return outcome;
  }

  // GET-only flight: resume a known pending id, or re-read an album/back
  // DTO. Never POSTs — album-only DTOs carry no reconstructable request.
  async function runGetFlight(frame, observationId) {
    const flight = beginFlight("get", frame.body || null);
    frame.pending = true;
    frame.refused = false;
    frame.error = null;
    frame.message = "Готовим снимок…";
    status = "pending";
    notify();
    let outcome = { error: null, frame, status };
    try {
      let response = await api(`/visual/observations/${observationId}`,
        flightOpts(flight));
      for (let attempt = 0; isCurrent(flight); attempt++) {
        const dto = response && response.observation;
        if (!dto || dto.id == null) throw new Error("Missing observation");
        if (String(dto.id) !== String(observationId)) {
          throw new Error("Observation id mismatch");
        }
        frame.pendingId = dto.id;
        frame.fragment = dto.fragment_url || frame.fragment;
        if (dto.status !== "pending") {
          frame.dto = dto;
          if (dto.status !== "ready" || !dto.asset || !dto.asset.url) {
            frame.retryable = dto.retryable === true;
            frame.message = "Снимок недоступен."
              + (dto.error_code ? ` (${dto.error_code})` : "");
          } else {
            frame.message = "";
          }
          status = statusForDto(dto);
          break;
        }
        if (attempt === 60) {
          frame.message = "Снимок ещё не готов. Ожидание остановлено.";
          status = "stopped";
          break;
        }
        notify();
        await waitPoll(flight);
        if (!isCurrent(flight)) return { stale: true };
        response = await api(`/visual/observations/${observationId}`,
          flightOpts(flight));
      }
      if (!isCurrent(flight)) return { stale: true };
    } catch (error) {
      if (!isCurrent(flight)) return { stale: true };
      status = applyError(frame, error);
      outcome = { error, frame, status };
    }
    if (!isCurrent(flight)) return { stale: true };
    frame.pending = false;
    outcome.status = status;
    finishFlight(flight);
    notify();
    return outcome;
  }

  function track(flight, promise) {
    flight.promise = promise;
    return promise;
  }

  function startInspect(selection) {
    if (disposed || !selection || !selection.target || !selection.area) {
      return Promise.resolve(null);
    }
    const { user, character } = sessionNow();
    if (!user || !character || character.id == null) return Promise.resolve(null);
    const body = buildBody(selection, character.id);
    // Coalesce an identical ACTIVE input (direct field comparison): a
    // repeated gesture while submitting/pending joins the same flight
    // instead of POSTing a second time.
    if (activeFlight && activeFlight.kind === "post" && activeFlight.body
      && (status === "submitting" || status === "pending")
      && deepEqual(activeFlight.body, body)) {
      return activeFlight.promise || Promise.resolve(null);
    }
    const frame = {
      body,
      label: selection.label || lensTargetLabel(selection.target),
      mark: selection.mark || undefined,
      lesson: selection.lesson === true,
      albumOnly: false,
      dto: null,
      pending: false,
      pendingId: null,
      refused: false,
      retryable: false,
      message: "",
    };
    if (selection.preview) frame.preview = selection.preview;
    const act = getActivity(selection.target && selection.target.id);
    if (act) {
      frame.activityContext = {
        character_id: act.character_id, activity: act.activity,
        slot: act.slot, day: act.day,
      };
    }
    if (selection.parentObservationId != null) {
      const parent = stack.find((f) => f.dto && String(f.dto.id) === String(selection.parentObservationId));
      stack = parent ? [...stack.slice(0, stack.indexOf(parent) + 1), frame] : [frame];
    } else {
      stack = [frame];
    }
    const promise = runPostFlight(frame, false);
    // runPostFlight registers its flight synchronously before its first
    // await; adopt that flight's promise for coalescing callers.
    if (activeFlight) track(activeFlight, promise);
    return promise;
  }

  function retry() {
    if (disposed) return Promise.resolve(null);
    const frame = frameNow();
    if (!frame) return Promise.resolve(null);
    const { user, character } = sessionNow();
    if (!user || !character || character.id == null) return Promise.resolve(null);
    // Concurrent retry is disabled: an active flight owns the frame.
    if (activeFlight && (status === "submitting" || status === "pending")) {
      return activeFlight.promise || Promise.resolve(null);
    }
    if (frame.albumOnly) {
      const id = frame.dto && frame.dto.id;
      if (id == null) return Promise.resolve(null);
      const promise = runGetFlight(frame, id);
      if (activeFlight) track(activeFlight, promise);
      return promise;
    }
    if (frame.pendingId != null && (!frame.dto || frame.dto.status === "pending")) {
      const promise = runGetFlight(frame, frame.pendingId);
      if (activeFlight) track(activeFlight, promise);
      return promise;
    }
    // retry:true is reserved for confirmed failed/unavailable renders;
    // a refusal (or any other explicit retry) is a fresh POST of the exact
    // original body.
    const eligible = frame.retryable === true && frame.dto
      && (frame.dto.status === "failed" || frame.dto.status === "unavailable");
    const promise = runPostFlight(frame, eligible && !frame.refused);
    if (activeFlight) track(activeFlight, promise);
    return promise;
  }

  function openAlbum(item) {
    if (disposed || !item || item.id == null) return;
    const { user, character } = sessionNow();
    if (!user || !character || character.id == null) return;
    invalidateActive();  // album open voids any outstanding flight
    const area = item.area && typeof item.area === "object"
      ? item.area : { kind: "full", x: 0, y: 0, w: 10000, h: 10000 };
    const frame = {
      body: { observer_character_id: String(character.id), target: item.target,
        area, camera: { view: "scene", yaw: 0, pitch: 0, zoom: 1 } },
      label: item.label || lensTargetLabel(item.target),
      dto: item,
      message: item.status === "pending" ? "Готовим снимок…"
        : (item.status === "ready" ? "" : "Снимок недоступен."),
      retryable: item.retryable === true,
      pending: item.status === "pending",
      pendingId: item.status === "pending" ? item.id : null,
      refused: false,
      albumOnly: true,
      mark: { area },
    };
    stack = [frame];
    status = statusForDto(item);
    if (item.status === "pending") {
      // A known pending id resumes by GET-only poll (never a POST, never
      // retry:true) instead of stranding the card on "not ready yet".
      const promise = runGetFlight(frame, item.id);
      if (activeFlight) track(activeFlight, promise);
      return promise;
    }
    notify();
    return Promise.resolve(null);
  }

  function back() {
    if (disposed) return Promise.resolve(null);
    const frame = frameNow();
    if (!frame) return Promise.resolve(null);
    if (stack.length > 1) {
      invalidateActive();
      stack = stack.slice(0, -1);
      const top = frameNow();
      status = top && top.dto ? statusForDto(top.dto)
        : (top && top.pending ? "pending" : "idle");
      notify();
      return Promise.resolve(null);
    }
    const parentId = frame.dto && frame.dto.parent_observation_id;
    if (parentId == null) return Promise.resolve(null);
    const { character } = sessionNow();
    if (!character || character.id == null) return Promise.resolve(null);
    const promise = runBack(frame, parentId, character);
    if (activeFlight) track(activeFlight, promise);
    return promise;
  }

  // Lazy GET-only Back from an album frame via the safe parent id. The
  // flight is tracked like every other operation: a failure clears the
  // pending flag and lands on a terminal failure status, so retry()
  // starts a fresh GET instead of joining a dead promise.
  async function runBack(frame, parentId, character) {
    const flight = beginFlight("get", null);
    frame.pending = true;
    status = "pending";
    notify();
    const failBack = (error) => {
      frame.pending = false;
      frame.error = error || null;
      frame.message = "Не удалось открыть исходный снимок.";
      status = "failed";
      finishFlight(flight);
      notify();
      return { error: error || null, frame, status };
    };
    let data;
    try {
      data = await api(`/visual/observations/${parentId}`, flightOpts(flight));
    } catch (error) {
      if (!isCurrent(flight)) return { stale: true };
      return failBack(error);
    }
    if (!isCurrent(flight)) return { stale: true };
    const dto = data && data.observation;
    if (!dto || dto.id == null) return failBack(new Error("Missing parent observation"));
    stack = [{
      body: { observer_character_id: String(character.id), target: dto.target,
        area: dto.area || { kind: "full", x: 0, y: 0, w: 10000, h: 10000 },
        camera: { view: "scene", yaw: 0, pitch: 0, zoom: 1 } },
      label: lensTargetLabel(dto.target),
      dto, message: "",
      retryable: dto.retryable === true,
      pending: false, pendingId: null, refused: false,
      albumOnly: true,
      mark: frame.dto && frame.dto.area ? { area: frame.dto.area } : undefined,
    }];
    status = statusForDto(dto);
    finishFlight(flight);
    notify();
    return { error: null, frame: frameNow(), status };
  }

  function cancel() {
    if (disposed || !activeFlight) return;
    if (status !== "submitting" && status !== "pending") return;
    invalidateActive();
    const frame = frameNow();
    if (frame && frame.pending) {
      frame.pending = false;
      frame.message = "Снимок ещё не готов. Ожидание остановлено.";
    }
    status = "stopped";
    notify();
  }

  function reset() {
    invalidateActive();
    stack = [];
    status = "idle";
    notify();
  }

  function dispose() {
    reset();
    listeners.clear();
    disposed = true;
  }

  return {
    startInspect, cancel, retry, openAlbum, back,
    getSnapshot, subscribe, isCurrent, reset, dispose,
  };
}
