/* #479 PR-4E: route interaction state machine for the opt-in 3D client.
   DOM-free and three-free so the transitions are Node-testable
   (tests/m481/world3d_4e.test.mjs). Runtime injects the four backend
   effects (quote / confirm / reroute / stop); nothing here fabricates a
   route or a price.

   Flow (hover quote → fix → confirm → moving → arrived):
     idle → hovering → quoted → fixed → submitting → moving → arrived
     quoted → unavailable (unreachable / error)
     fixed/submitting/rerouting → 409 ROUTE_STALE → quoted (fresh quote,
       fixed cleared — the user must fix + confirm again; never auto-retry)
     moving → stopping → stopped
     moving (preview) → hovering → quoted → fixed → rerouting → moving
   Hovering NEVER calls /travel/plan or /actions: only /travel/quote. */

export const ROUTE_STATES = Object.freeze([
  "idle", "hovering", "quoted", "fixed", "submitting", "moving", "arrived",
  "unavailable", "stale", "stopping", "stopped", "rerouting",
]);

export const ROUTE_TRANSITIONS = Object.freeze({
  idle: ["hovering"],
  hovering: ["hovering", "idle", "quoted", "unavailable"],
  quoted: ["idle", "hovering", "fixed", "unavailable"],
  unavailable: ["idle", "hovering"],
  fixed: ["quoted", "idle", "submitting", "rerouting", "stale"],
  stale: ["quoted", "idle"],
  submitting: ["moving", "stale", "quoted", "idle"],
  rerouting: ["moving", "stale", "quoted", "idle"],
  moving: ["hovering", "stopping", "arrived", "idle"],
  stopping: ["stopped", "moving"],
  stopped: ["hovering", "idle"],
  arrived: ["hovering", "idle"],
});

export const ROUTE_STALE_NOTICE = "Маршрут устарел — проверьте новый";
export const ROUTE_FIXED_HINT = "Маршрут зафиксирован — клик ещё раз: идти";
export const ROUTE_QUOTED_HINT = "Кликните место ещё раз, чтобы зафиксировать маршрут";
export const ROUTE_HOVER_DELAY_MS = 250;

export function createRouteState() {
  return {
    state: "idle",
    quote: null,
    destinationId: null,
    fixed: false,
    fixedContext: null,
    inMotion: false,
    stale: false,
    notice: "",
    error: "",
    hoverFrom: null,
    hoverId: null,
    sawActive: false,
  };
}

/* Pure transition table. Unknown transitions return the SAME state object so
   callers can detect a no-op. quote_context is frozen onto fixedContext only
   at the fix step — never re-read from the quote afterwards. */
export function routeStep(state, event, payload = {}) {
  const copy = (patch) => ({ ...state, ...patch });
  switch (event) {
    case "hover": {
      const id = String(payload.locationId);
      if (!ROUTE_TRANSITIONS[state.state]?.includes("hovering")) return state;
      if (state.state === "hovering" && state.hoverId === id) return state;
      return copy({
        state: "hovering",
        hoverFrom: state.state === "hovering" ? state.hoverFrom : state.state,
        hoverId: id,
        fixed: false,
        fixedContext: null,
        stale: false,
        notice: "",
        error: "",
        inMotion: state.state === "moving" ? true : state.inMotion,
      });
    }
    case "hoverLeave": {
      if (state.state !== "hovering" || state.hoverId === null) return state;
      const back = state.hoverFrom || "idle";
      if (back === "fixed") return copy({ state: "quoted", hoverFrom: null, hoverId: null });
      if (back === "moving") {
        return copy({ state: "moving", hoverFrom: null, hoverId: null, inMotion: true });
      }
      if (back === "quoted" || back === "unavailable") {
        return copy({ state: back, hoverFrom: null, hoverId: null });
      }
      return copy({ ...createRouteState(), state: "idle" });
    }
    case "quoteOk": {
      const quote = payload.quote;
      if (!quote || typeof quote !== "object" || !quote.quote_context) return state;
      if (state.state !== "hovering" && state.state !== "quoted") return state;
      return copy({
        state: "quoted",
        quote,
        destinationId: quote.destination_id !== undefined && quote.destination_id !== null
          ? String(quote.destination_id) : state.hoverId,
        fixed: false,
        fixedContext: null,
        stale: false,
        notice: "",
        error: "",
        hoverFrom: null,
        hoverId: null,
      });
    }
    case "quoteFailed": {
      if (state.state !== "hovering" && state.state !== "quoted") return state;
      const error = payload.error || "Маршрут недоступен";
      // #479 PR-4F: an unavailable route still remembers the HOVERED entity
      // so the blocked pin/chip anchor to the entity the player pointed at.
      const destinationId = state.hoverId !== null && state.hoverId !== undefined
        ? String(state.hoverId) : state.destinationId;
      return copy({
        state: "unavailable",
        destinationId,
        quote: state.inMotion ? state.quote : null,
        fixed: false,
        fixedContext: null,
        stale: false,
        notice: "",
        error,
        hoverFrom: null,
        hoverId: null,
      });
    }
    case "fix": {
      if (state.state !== "quoted" || !state.quote?.quote_context) return state;
      return copy({
        state: "fixed",
        fixed: true,
        fixedContext: state.quote.quote_context,
        stale: false,
        notice: "",
        error: "",
      });
    }
    case "unfix": {
      if (state.state !== "fixed") return state;
      return copy({ state: "quoted", fixed: false, fixedContext: null });
    }
    case "confirm": {
      if (state.state !== "fixed" || !state.fixedContext) return state;
      return copy({
        state: state.inMotion ? "rerouting" : "submitting",
        error: "",
        notice: "",
      });
    }
    case "confirmOk": {
      if (state.state !== "submitting" && state.state !== "rerouting") return state;
      return copy({
        state: "moving",
        inMotion: true,
        fixed: false,
        fixedContext: null,
        stale: false,
        notice: "",
        error: "",
        sawActive: false,
        hoverFrom: null,
        hoverId: null,
      });
    }
    case "stale": {
      if (!["submitting", "rerouting", "fixed"].includes(state.state)) return state;
      const fresh = payload.quote && typeof payload.quote === "object" ? payload.quote : null;
      if (!fresh) {
        // 409 without a fresh quote: no route preview exists to fix — go
        // unavailable and keep the honest stale notice visible in the chip
        // and announced in the live region. Never auto-retry.
        return copy({
          state: "unavailable",
          quote: state.inMotion ? state.quote : null,
          fixed: false,
          fixedContext: null,
          stale: true,
          notice: ROUTE_STALE_NOTICE,
          error: ROUTE_STALE_NOTICE,
        });
      }
      return copy({
        state: "quoted",
        quote: fresh,
        destinationId: fresh.destination_id !== undefined && fresh.destination_id !== null
          ? String(fresh.destination_id) : state.destinationId,
        fixed: false,
        fixedContext: null,
        stale: true,
        notice: ROUTE_STALE_NOTICE,
        error: "",
      });
    }
    case "submitCancelled": {
      if (state.state !== "submitting" && state.state !== "rerouting") return state;
      return { ...createRouteState(), state: "idle" };
    }
    case "submitFailed": {
      if (state.state !== "submitting" && state.state !== "rerouting") return state;
      const error = payload.error || "Не удалось подтвердить маршрут";
      return copy({
        state: "quoted",
        fixed: false,
        fixedContext: null,
        stale: false,
        notice: error,
        error,
      });
    }
    case "stopStart": {
      // Stop is valid ONLY from an active moving state: rerouting/submitting/
      // stopping previews reject locally (zero POST); inMotion clears on
      // entering stopping so a double click cannot submit twice.
      if (state.state !== "moving") return state;
      return copy({
        state: "stopping",
        inMotion: false,
        fixed: false,
        fixedContext: null,
        error: "",
        notice: "",
      });
    }
    case "stopOk": {
      if (state.state !== "stopping") return state;
      return { ...createRouteState(), state: "stopped" };
    }
    case "stopFailed": {
      if (state.state !== "stopping") return state;
      const error = payload.error || "Не удалось остановить движение";
      return copy({ state: "moving", inMotion: true, error, notice: error });
    }
    case "arrival": {
      if (state.state !== "moving") return state;
      return { ...createRouteState(), state: "arrived", destinationId: state.destinationId };
    }
    case "cancel": {
      if (state.state === "fixed") {
        return copy({ state: "quoted", fixed: false, fixedContext: null, stale: false, notice: "" });
      }
      if (state.inMotion && ["hovering", "quoted", "unavailable"].includes(state.state)) {
        return copy({
          state: "moving",
          fixed: false,
          fixedContext: null,
          stale: false,
          notice: "",
          error: "",
          hoverFrom: null,
          hoverId: null,
        });
      }
      if (["hovering", "quoted", "unavailable"].includes(state.state)) {
        return { ...createRouteState(), state: "idle" };
      }
      return state;
    }
    case "background": {
      if (state.state === "fixed") return routeStep(state, "cancel");
      if (["quoted", "hovering", "unavailable"].includes(state.state)) {
        return routeStep(state, "cancel");
      }
      return state;
    }
    case "reset":
      return createRouteState();
    default:
      return state;
  }
}

export function quoteEtaLabel(quote) {
  if (!quote || quote.eta_game_minutes === null || quote.eta_game_minutes === undefined) return "";
  const eta = Number(quote.eta_game_minutes);
  return Number.isFinite(eta) ? `${eta} мин` : "";
}

/* Server price fields only — never a hardcoded currency symbol. */
export function quotePriceLabel(quote) {
  if (!quote) return "";
  if (quote.price_unit === "free" || Number(quote.price) === 0) return "бесплатно";
  const unit = quote.price_unit ? ` ${quote.price_unit}` : "";
  return `${quote.price ?? ""}${unit}`.trim();
}

export function routeErrorText(error) {
  const data = error && error.data && typeof error.data === "object" ? error.data : {};
  const detail = String((error && error.detail) ?? data.detail ?? "");
  if (detail === "ROUTE_UNREACHABLE") return "Маршрут недоступен";
  if (detail === "ROUTE_STALE") return ROUTE_STALE_NOTICE;
  if (detail === "NOT_INTERRUPTIBLE") return "Нельзя прервать текущее занятие";
  if (detail === "NO_ACTIVE_MOVE") return "Нет активного движения";
  if (detail === "authority_required") return "Нет подтверждения присутствия";
  if (detail === "autonomous") return "Персонаж на автопилоте — маршрут недоступен";
  return "Не удалось подтвердить маршрут. Проверьте связь";
}

function isStaleError(error) {
  const data = error && error.data && typeof error.data === "object" ? error.data : {};
  const detail = String((error && error.detail) ?? data.detail ?? "");
  return Boolean(error && error.status === 409 && detail === "ROUTE_STALE");
}

function freshQuoteOf(error) {
  const data = error && error.data && typeof error.data === "object" ? error.data : {};
  const quote = data.quote;
  return quote && typeof quote === "object" ? quote : null;
}

/* Async route controller over the pure table. Effects are injected:
     requestQuote(locationId) -> Promise<quote>
     confirmMove({ locationId, quoteContext }) -> Promise<result>
     requestReroute({ locationId, quoteContext }) -> Promise<result>
     requestStop() -> Promise<result>
   onChange(snapshot) fires on every transition. */
export function createRouteController({
  requestQuote,
  confirmMove,
  requestReroute,
  requestStop,
  debounceMs = ROUTE_HOVER_DELAY_MS,
  timers = globalThis,
  onChange,
  onArrived,
  onToast,
} = {}) {
  let state = createRouteState();
  let disposed = false;
  let hoverTimer = null;
  let pendingHoverId = null;
  let quoteSequence = 0;

  const snapshot = () => ({
    state: state.state,
    destinationId: state.destinationId,
    quote: state.quote,
    path: Array.isArray(state.quote?.path) ? state.quote.path : [],
    quoteContext: state.quote?.quote_context ?? null,
    fixedContext: state.fixedContext,
    fixed: state.fixed,
    inMotion: state.inMotion,
    stale: state.stale,
    notice: state.notice,
    error: state.error,
    etaGameMinutes: state.quote?.eta_game_minutes ?? null,
    price: state.quote?.price ?? null,
    priceUnit: state.quote?.price_unit ?? null,
  });

  function commit(next) {
    if (next === state) return false;
    state = next;
    onChange?.(snapshot());
    return true;
  }

  function step(event, payload) {
    return commit(routeStep(state, event, payload));
  }

  function clearHoverTimer() {
    if (hoverTimer !== null) {
      timers.clearTimeout(hoverTimer);
      hoverTimer = null;
    }
  }

  function hoverLocation(locationId) {
    if (disposed || locationId === null || locationId === undefined) return;
    const id = String(locationId);
    // Idempotent hover (the pointer may emit repeated pointerover events on
    // the same anchor): never restart the debounce or re-quote the same
    // destination while its hover/quote/fix is already pending or shown.
    const activeId = state.hoverId ?? state.destinationId;
    if (pendingHoverId === id && String(activeId) === id
        && ["hovering", "quoted", "fixed"].includes(state.state)) return;
    // Hover gating: fixed/submitting/rerouting/stopping never arm a quote
    // debounce (no /travel/quote); the pure table owns the allowed set.
    const preview = routeStep(state, "hover", { locationId: id });
    if (preview === state) return;
    clearHoverTimer();
    quoteSequence += 1; // invalidate any in-flight quote response
    pendingHoverId = id;
    commit(preview);
    hoverTimer = timers.setTimeout(() => {
      hoverTimer = null;
      if (disposed || pendingHoverId !== id) return;
      issueQuote(id);
    }, debounceMs);
  }

  async function issueQuote(id) {
    const sequence = ++quoteSequence;
    if (!state.quote && state.state === "hovering") onChange?.(snapshot());
    try {
      const quote = await requestQuote(id);
      // Superseded / cancelled hover responses are discarded (sequence guard).
      if (disposed || sequence !== quoteSequence || pendingHoverId !== id) return;
      step("quoteOk", { quote });
    } catch (error) {
      if (disposed || sequence !== quoteSequence || pendingHoverId !== id) return;
      step("quoteFailed", { error: routeErrorText(error) });
    }
  }

  function hoverLeave() {
    if (disposed) return;
    clearHoverTimer();
    pendingHoverId = null;
    quoteSequence += 1;
    step("hoverLeave");
  }

  function fix() {
    if (disposed) return false;
    return step("fix");
  }

  function activateLocation(locationId) {
    if (disposed) return false;
    const id = String(locationId);
    if (state.state === "fixed" && state.fixed && String(state.destinationId) === id) {
      return confirm();
    }
    if (state.state === "quoted" && state.quote && String(state.destinationId) === id) {
      fix();
      return true;
    }
    return false;
  }

  function confirm() {
    if (disposed) return false;
    if (state.state !== "fixed" || !state.fixedContext) return false;
    const reroute = state.inMotion === true;
    if (!step("confirm")) return false;
    const locationId = state.destinationId;
    const quoteContext = state.fixedContext;
    const call = reroute
      ? (requestReroute?.({ locationId, quoteContext })
        ?? Promise.reject(Object.assign(new Error("reroute unavailable"),
          { status: 0, detail: "reroute unavailable" })))
      : (confirmMove?.({ locationId, quoteContext })
        ?? Promise.reject(Object.assign(new Error("confirm unavailable"),
          { status: 0, detail: "confirm unavailable" })));
    Promise.resolve(call).then((result) => {
      if (disposed) return;
      if (step("confirmOk", { result })) onToast?.("Маршрут принят");
    }).catch((error) => {
      if (disposed) return;
      if (error && error.cancelled) {
        // Continuation token became stale after the POST was accepted: the
        // submission is cancelled silently (no generic failure toast).
        step("submitCancelled");
        return;
      }
      if (isStaleError(error)) {
        step("stale", { quote: freshQuoteOf(error) });
        onToast?.(ROUTE_STALE_NOTICE, true);
        return;
      }
      step("submitFailed", { error: routeErrorText(error) });
      onToast?.(routeErrorText(error), true);
    });
    return true;
  }

  function stop() {
    // Stop is gated strictly on state === "moving": a second click (already
    // stopping), a reroute preview or a pending submit is rejected locally
    // with zero backend calls.
    if (disposed || state.state !== "moving") return false;
    clearHoverTimer();
    pendingHoverId = null;
    quoteSequence += 1;
    if (!step("stopStart")) return false;
    const call = requestStop?.()
      ?? Promise.reject(Object.assign(new Error("stop unavailable"),
        { status: 0, detail: "stop unavailable" }));
    Promise.resolve(call).then(() => {
      if (disposed) return;
      if (step("stopOk")) onToast?.("Движение остановлено");
    }).catch((error) => {
      if (disposed) return;
      const message = routeErrorText(error);
      step("stopFailed", { error: message });
      onToast?.(message, true);
    });
    return true;
  }

  /* Esc / RMB: cancel the fix first, then the route chip. A plain moving
     state (no preview) is NOT consumed — Stop is the explicit action. */
  function cancel() {
    if (disposed) return false;
    if (["submitting", "rerouting", "stopping"].includes(state.state)) return false;
    clearHoverTimer();
    pendingHoverId = null;
    quoteSequence += 1;
    return step("cancel");
  }

  /* Empty-ground click cancels a fix (or a hover preview). */
  function backgroundClick() {
    if (disposed) return false;
    return step("background");
  }

  /* Snapshot poll → arrival detection: only settle after the server task was
     observed active (or the character already sits at the destination). */
  function observeMotion({ activeMove = false, locationId = null, finishedMove = false } = {}) {
    if (disposed) return;
    if (!state.inMotion && state.state !== "moving") return;
    if (activeMove) {
      if (state.state === "moving" && !state.sawActive) {
        state = { ...state, sawActive: true };
      }
      return;
    }
    const atDestination = state.destinationId !== null && locationId !== null
      && locationId !== undefined && String(locationId) === String(state.destinationId);
    if (state.state !== "moving") {
      if (state.inMotion && (state.sawActive || atDestination || finishedMove)) {
        commit({ ...state, inMotion: false, sawActive: false });
      }
      return;
    }
    // A snapshot that merely omits the task (e.g. an older in-flight poll)
    // is not arrival: the character must sit at the destination or the task
    // must be observed terminal.
    if (atDestination || (state.sawActive && finishedMove)) {
      const destinationId = state.destinationId;
      if (step("arrival")) onArrived?.(destinationId);
    }
  }

  function dispose() {
    disposed = true;
    clearHoverTimer();
    onChange = null;
  }

  return {
    snapshot,
    hoverLocation,
    hoverLeave,
    fix,
    activateLocation,
    confirm,
    stop,
    cancel,
    backgroundClick,
    observeMotion,
    dispose,
  };
}
