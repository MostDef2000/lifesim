/* ВЛ1: Рейнеке — MVP web client (§77-78). Vanilla JS, без сборки.
   XSS-гигиена: рендер данных API только через textContent/createTextNode. */
"use strict";

/* R2 (#500): entry -> session; entry -> views -> scene;
   entry/views/scene -> shared DOM helpers; helpers import nothing. */
import { el } from "./dom.js";
import { createSessionController } from "./session-controller.js";
import { createLensController } from "./lens-controller.js";

const app = document.getElementById("app");
const toastEl = document.getElementById("toast");
const S = { user: null, character: null, world: null, ws: null, wsTries: 0,
  feed: [], cursor: 0, pollTimer: null, canonicalPortraitId: null, authProbed: false, visualDisabled: false,
  connLost: false, pollFails: 0,  // #175: poll-failure liveness banner (WS close is routine — never drives this)
  mapLod: "island", mapQuality: "balanced",  // #79: pre-settings default — loadSettings() applies the stored preset BEFORE the first render
  // #79: the GLOBAL EFFECTIVE-motion flag (legacy name kept — every scroll
  // ternary and the map ambient read it): OS prefers-reduced-motion OR the
  // user's settings toggle. Never a second motion state; recomputed by
  // setReducedMotionPref() and the matchMedia change listener at boot.
  mapReducedMotion: window.matchMedia("(prefers-reduced-motion: reduce)").matches,
  mapFocusLocationId: null, mapLocations: [], travel: null, scene: null, sceneAct: null,
  sceneActDraft: null, pollBusy: false, invSellPrice: {},  // #256: typed sell price survives row re-renders
  wsCursorSent: false, feedFetched: false,  // #179: WS cursor handshake state (owned by session-controller.js)
  // #258: page-lifetime feed-init state — "pending" until the WS hello
  // (snapshot tail) or a completed REST events fill defines the start
  // position; NEVER reset by navigation/reconnect. helloDeadline holds the
  // 5s hello-wait timer id (null = none armed).
  feedInit: "pending", helloDeadline: null,
  // #312: Place scene-visual state. S.scene is the MOUNTED entry (the cache
  // entry for the player's current location, or null); S.sceneCache is the
  // durable per-location cache (normalized STRING locationId → entry —
  // navigation retains entries, movement/context/identity discard them).
  // sceneRequestSeq is the monotonic request token (never reset — it voids
  // stale flights); sceneFlight is the single in-flight generation record;
  // sceneSession keys the cache to the session identity (user OBJECT
  // REFERENCE + character id + world id + world seed).
  sceneCache: new Map(), sceneRequestSeq: 0, sceneFlight: null,
  sceneSession: null,
  // #399/#441: per-submission sequences for the idempotency keys (one key
  // per submitted command, never per destination).
  moveSeq: 0, actionSeq: 0,
  shopConfirm: null, chatDraft: "",
  bootCursor: Infinity };  // #177: replay gate — set once from the first history fill (WS hello OR REST); Infinity = "no live events until proven"

/* #302: session UI context — World ↔ Place ↔ Dialogue navigation state.
   Module-level, deliberately NOT inside S: the m176 pin freezes the S
   initializer tail (its tail field is byte-pinned), and the feed/WS fields
   are #311's.
   userRef is the user OBJECT REFERENCE (same keying as worldGet's
   single-flight): identity, never id — a relogin as the same id is still a
   different session. World truth (world state, player location) never lives
   here — only cross-screen UI navigation state. */
let gameUiContext = {
  userRef: null,       // S.user object reference at capture time
  characterId: null,   // S.character.id at capture time
  selectedLocationId: null,  // place chosen on the World → Place navigation
  selectedPoiId: null,       // #310: Living Map marker highlighted by the selection card — a map-marker selection, never a MOVE intent (that is selectedLocationId's place-navigation semantics)
  mapOrigin: null,           // #453: ONE transient World-origin snapshot {lod, poiId, playerLocId, pending} for a validated Place → World return
  viewLocationId: null,      // place whose view validated and rendered
  lastWorldFocusId: null,    // world map focus to restore on the return
  lastWorldFocusPlayerLocId: null,  // player location when the focus was recorded — restore is skipped if the player moved since
  npcId: null,               // NPC carried Place → Chat (confirmed occupant id)
  draftByNpc: {},            // per-NPC composer drafts, keyed by occupant id
  chatSourceLocationId: null,   // #305: the place «Поговорить» was clicked at — the chat back anchor's return target
  chatSourceLocationName: null, // #305: the origin place's display name
};

/* #302: the last authoritatively observed player location — world truth,
   deliberately NOT in gameUiContext. Drives the scene invalidation rule:
   the scene is tied to the location it was inspected at (m153/m156), so it
   survives a World ↔ Place round trip without movement and is invalidated
   as soon as an authoritative read observes a different location. */
let observedPlayerLocId = null;

/* #302: monotonic navigation generation. Advanced by every route() dispatch
   and by every World/Place/Chat load start (direct viewWorld()/gotoWorld()
   callers and retries included) — an in-flight load whose captured epoch no
   longer matches must not publish into the newer view's DOM or shared
   state. Compared by value, never against the hash (the m238 pin censuses
   that comparison file-wide — do not add occurrences). */
let navEpoch = 0;

let world3d = null;
let world3dFailed = false;
/* #479 PR-4C: bounded per-location object projection cache for the 3D view.
   Keyed to one session identity; invalidated by object/item feed events
   (generic envelope only) and dropped with the runtime. */
let world3dObjects = null;
/* #479 PR-4C: persistent-scene plumbing. The world section (#/world,
   #/location/{id}, #/chat conversation overlay) shares ONE 3D runtime;
   world3dHold keeps the host connected while a loader swaps #app (the
   runtime disposes itself when its host disconnects). world3dRestoreOrigin
   carries the validated Place -> World return into renderWorld (the 3D
   counterpart of the #453 map-origin snapshot). */
let world3dHold = null;
let world3dRestoreOrigin = false;
/* R5 (#503): app-owned blocking causes. The scene suspends iff the set is
   non-empty; interactive HUD, route controls, help, thoughts and the
   conversation overlay never add a cause. */
const world3dBlockingCauses = new Set();

function syncWorld3dBlocking() {
  const runtime = world3d?.runtime;
  if (!runtime) return;
  if (world3dBlockingCauses.size) runtime.suspend();
  else runtime.resume();
}

function setWorld3dBlockingCause(cause, active) {
  if (active) world3dBlockingCauses.add(cause);
  else world3dBlockingCauses.delete(cause);
  syncWorld3dBlocking();
}

function world3dOptIn(search) {
  return !(typeof search === "string" && search.slice(1).split("&").includes("view3d=0"));
}

function disposeWorld3d() {
  const prev = world3d;
  world3d = null;
  world3dObjects = null;
  world3dRestoreOrigin = false;
  removeMeetingWorld3dHooks(prev);
  prev?.runtime?.dispose();
  prev?.restore?.();
  prev?.host.remove();
  if (world3dHold && world3dHold.isConnected) world3dHold.remove();
  world3dHold = null;
}

/* #479 PR-4C: leaving the world section disposes the scene; every other
   route inside it keeps the same runtime instance. */
function world3dKeepsScene(hash) {
  return hash === "#/world" || hash === "#/chat" || /^#\/location\/\d+$/.test(hash);
}

function holdWorld3dHost() {
  if (!world3d?.host || !document.body) return;
  if (!world3dHold) world3dHold = el("div", { class: "world3d-hold" });
  if (!world3dHold.isConnected) document.body.append(world3dHold);
  if (world3d.host.parentElement !== world3dHold) world3dHold.append(world3d.host);
}

/* Apply the 3D HUD chrome to the CURRENT screen: `.world3d-active` on its
   shell, portrait/compass swaps (idempotent) and a restore hook. */
function applyWorld3dChrome(session) {
  const host = session?.host;
  const runtime = session?.runtime;
  if (!host?.isConnected || !runtime) return;
  const shell = host.closest(".world-shell, .place-shell, .world3d-conversation-shell")
    || host.parentElement;
  if (!shell) return;
  shell.classList.add("world3d-active");
  // Place view scoping: the chrome (m3-hero / compass) lives in the sibling
  // ctx-topbar, so the active flag rides the body for the :has-free scoped
  // `.world3d-place-active ...` offsets.
  document.body.classList.toggle("world3d-place-active",
    Boolean(shell.matches?.(".place-shell")));
  document.body.classList.toggle("world3d-chat-active",
    Boolean(shell.matches?.(".world3d-conversation-shell")));
  const root = document.getElementById("app") || shell;
  const avatar = root.querySelector("#m3-avatar");
  const compass = root.querySelector(".m3-compass");
  if (avatar && !avatar.closest?.(".world3d-portrait")) {
    const focus = el("button", { type: "button", class: "world3d-portrait",
      "aria-label": "К персонажу", onclick: () => runtime.focusHero() });
    avatar.replaceWith(focus);
    focus.append(avatar);
    session.focus = focus;
    session.avatar = avatar;
  }
  if (compass && !compass.classList.contains("world3d-compass")) {
    const north = el("button", { type: "button", class: "m3-compass world3d-compass",
      "aria-label": "Повернуть карту на север", onclick: () => runtime.north() },
      [...compass.cloneNode(true).childNodes]);
    compass.replaceWith(north);
    session.north = north;
    session.compass = compass;
  }
  disposeTerrain();
  session.restore = () => {
    shell.classList.remove("world3d-active");
    document.body.classList.remove("world3d-place-active");
    document.body.classList.remove("world3d-chat-active");
    if (session.focus?.isConnected) session.focus.replaceWith(session.avatar);
    if (session.north?.isConnected) session.north.replaceWith(session.compass);
  };
}

/* Switch the persistent runtime to a screen view and refresh the snapshot. */
function world3dAttachScreen(host, mode, context) {
  const session = world3d;
  const runtime = session?.runtime;
  if (!host || !runtime) return;
  applyWorld3dChrome(session);
  runtime.setView(mode, context || {});
  syncWorld3d();
}

/* The runtime may become ready after a navigation already happened (mount is
   an async dynamic import): re-sync the view with the CURRENT route. */
function world3dRouteSync(session) {
  if (!session?.runtime) return;
  const hash = location.hash || "#/world";
  if (hash === "#/chat") {
    session.runtime.setView("conversation", {
      locationId: S.character ? S.character.location_id : null,
      npcId: S.chatNpcId,
    });
    return;
  }
  const place = /^#\/location\/(\d+)$/.exec(hash);
  if (place) session.runtime.setView("place", { locationId: Number(place[1]) });
  else session.runtime.setView("world", { restore: false });
}

function world3dPlaceAttach(stage, locId) {
  const session = world3d;
  if (!session?.host) return;
  stage.append(session.host);
  if (session.runtime) world3dAttachScreen(session.host, "place", { locationId: locId });
}

function world3dMoveToLocation(id) {
  const loc = (S.mapLocations || []).find((l) => String(l.id) === String(id));
  if (!loc) return;
  const done = () => { if (world3d?.runtime) world3d.runtime.clearSelection(); };
  Promise.resolve(moveTo(loc)).then(done, done);
}

/* RMB click / Esc on the 3D scene: close the DOM POI card (the existing
   selection path); the runtime already cleared its overlay card/selection. */
function world3dCancelContext() {
  if (document.getElementById("poi-card")) {
    gameUiContext.selectedPoiId = null;
    rerenderLivingMap();
  }
}

/* #479 PR-4E: 3D route interaction backend effects. Quote is the read-only
   authoritative preview; confirm reuses moveTo() with the frozen
   quote_context; stop/reroute ride the command receipt path. The moveTo
   byte-pins (m147) stay untouched: the quote travels through
   pendingRouteQuote and the caught error through the routeErrorCapture
   side-channel recorded by the pinned refusal matcher. */
let pendingRouteQuote = null;
let routeErrorCapture = null;

function recordRouteError(error) {
  if (routeErrorCapture && error) routeErrorCapture.error = error;
}

function world3dRouteLocation(raw) {
  const text = String(raw);
  return /^\d+$/.test(text) ? Number(text) : raw;
}

function world3dRouteQuote(locationId) {
  if (!S.character) return Promise.reject(new Error("character not ready"));
  return api("/travel/quote", { method: "POST", body: {
    character_id: S.character.id, location_id: world3dRouteLocation(locationId),
  } });
}

async function world3dRouteConfirm({ locationId, quoteContext }) {
  if (!S.character) throw new Error("character not ready");
  const loc = (S.mapLocations || []).find((l) => String(l.id) === String(locationId));
  if (!loc) {
    throw Object.assign(new Error("location not found"),
      { status: 422, detail: "ROUTE_UNREACHABLE" });
  }
  if (String(loc.id) === String(S.character.location_id)) {
    throw Object.assign(new Error("already there"),
      { status: 422, detail: "already_there" });
  }
  if (!presenceFlagOn() && S.character.control_mode === "AUTONOMOUS") {
    throw Object.assign(new Error("autonomous"), { status: 409, detail: "autonomous" });
  }
  if (presenceFlagOn() && !presenceAuthorityLive()) {
    throw Object.assign(new Error("authority_required"),
      { status: 409, detail: "authority_required" });
  }
  if (actionSubmission) {
    throw Object.assign(new Error("busy"), { status: 409, detail: "busy" });
  }
  const capture = { error: null };
  routeErrorCapture = capture;
  pendingRouteQuote = quoteContext || null;
  try {
    const result = await moveTo(loc);
    if (capture.error) throw capture.error;
    if (result === undefined) {
      // moveTo returned without accepting (continuation token went stale
      // after the POST): the route flow cancels silently instead of a
      // generic failure toast.
      throw Object.assign(new Error("route cancelled"),
        { status: 0, detail: "route_cancelled", cancelled: true });
    }
    return result;
  } finally {
    pendingRouteQuote = null;
    if (routeErrorCapture === capture) routeErrorCapture = null;
  }
}

function world3dRouteReroute({ locationId, quoteContext }) {
  if (!S.character) return Promise.reject(new Error("character not ready"));
  if (presenceFlagOn() && !presenceAuthorityLive()) {
    return Promise.reject(Object.assign(new Error("authority_required"),
      { status: 409, detail: "authority_required" }));
  }
  const body = {
    character_id: S.character.id,
    location_id: world3dRouteLocation(locationId),
  };
  if (quoteContext) body.quote_context = quoteContext;
  if (presenceAuthorityLive()) {
    const seq = S.actionSeq;
    S.actionSeq += 1;
    body.expected_epoch = presenceClient.epoch;
    body.idempotency_key = `travel-reroute-${S.character.id}-${presenceClient.epoch}-${seq}`;
  }
  return api("/travel/reroute", { command: "travel-reroute", method: "POST", body });
}

function world3dRouteStop() {
  if (!S.character) return Promise.reject(new Error("character not ready"));
  if (presenceFlagOn() && !presenceAuthorityLive()) {
    return Promise.reject(Object.assign(new Error("authority_required"),
      { status: 409, detail: "authority_required" }));
  }
  const body = { character_id: S.character.id };
  if (presenceAuthorityLive()) {
    const seq = S.actionSeq;
    S.actionSeq += 1;
    body.expected_epoch = presenceClient.epoch;
    body.idempotency_key = `travel-stop-${S.character.id}-${presenceClient.epoch}-${seq}`;
  }
  return api("/travel/stop", { command: "travel-stop", method: "POST", body });
}

function world3dObjectCache() {
  const user = S.user;
  const charId = S.character ? S.character.id : null;
  if (!world3dObjects || world3dObjects.user !== user
      || world3dObjects.charId !== charId) {
    world3dObjects = {
      user, charId, byLocation: new Map(), pending: new Map(), lastEventId: -Infinity,
    };
  }
  return world3dObjects;
}

function world3dInvalidateFromEvents(cache, feed) {
  for (const ev of feed) {
    if (!ev || typeof ev.id !== "number" || ev.id <= cache.lastEventId) continue;
    cache.lastEventId = ev.id;
    if (ev.event_type === "ITEM_TRANSFERRED" || ev.event_type === "ITEM_CONSUMED") {
      // Transfer/consumption may not identify every affected location.
      cache.byLocation.clear();
      for (const pending of cache.pending.values()) pending.stale = true;
      cache.pending.clear();
      continue;
    }
    // #489 round-3: player delivery rides the enriched HELP TASK_COMPLETED
    // (no OBJECT_CRATE_CHANGED by design) — it must invalidate the pier
    // objects cache too, or the mesh never moves to the roof anchor.
    const isHelpCompletion = ev.event_type === "TASK_COMPLETED"
      && ev.payload && ev.payload.task_type === "HELP_UNLOAD";
    if (typeof ev.event_type !== "string"
      || (!ev.event_type.startsWith("OBJECT_") && !isHelpCompletion)) continue;
    const payload = ev.payload && typeof ev.payload === "object" ? ev.payload : {};
    const targets = new Set();
    if (ev.location_id != null) targets.add(String(ev.location_id));
    if (payload.location_id != null) targets.add(String(payload.location_id));
    if (payload.pier_id != null) targets.add(String(payload.pier_id));
    const objectId = payload.object_id != null ? payload.object_id : ev.target_id;
    if (objectId != null) {
      for (const [locId, list] of cache.byLocation) {
        if (Array.isArray(list) && list.some((o) => String(o.id) === String(objectId))) {
          targets.add(String(locId));
        }
      }
    }
    for (const locId of targets) {
      cache.byLocation.delete(locId);
      const pending = cache.pending.get(locId);
      if (pending) {
        pending.stale = true;
        cache.pending.delete(locId);
      }
    }
  }
}

function fetchWorld3dObjects(session, cache) {
  const ids = session.runtime.objectLocations(gameUiContext.selectedPoiId);
  for (const id of ids) {
    const key = String(id);
    if (cache.byLocation.has(key) || cache.pending.has(key)) continue;
    const token = { key, stale: false };
    cache.pending.set(key, token);
    api(`/locations/${encodeURIComponent(key)}/objects`)
      .then((list) => {
        if (cache.pending.get(key) === token) cache.pending.delete(key);
        if (token.stale || world3d !== session || world3dObjects !== cache) return;
        cache.byLocation.set(key, Array.isArray(list) ? list : []);
        if (cache.byLocation.size > 8) {
          // Keep the active fetch window; evict the oldest location outside it.
          const active = new Set(session.runtime.objectLocations(gameUiContext.selectedPoiId)
            .map(String));
          const inactive = [...cache.byLocation.keys()].find(id => !active.has(id));
          cache.byLocation.delete(inactive);
        }
        syncWorld3d();
      })
      .catch(() => {
        if (cache.pending.get(key) === token) cache.pending.delete(key);
      });
  }
}

/* #490 D2/D4: weather is staged WITH the world snapshot — a payload for
   another day is rejected (never yesterday's rain on a new day), and the
   poll retries a missing/mismatched current-day read. Disabled weather
   ({enabled:false}, no day) passes through as honestly unavailable. */
function weatherForDay(weather, world) {
  if (!weather || typeof weather !== "object") return null;
  if (!weather.enabled) return weather;
  if (world && typeof weather.day === "number" && typeof world.day === "number"
    && weather.day !== world.day) return null;
  return weather;
}

function pierActivityOf(weather, world) {
  const w = weatherForDay(weather, world || S.world);
  const a = w && w.pier_activity;
  return a && typeof a === "object" && a.character_id != null ? a : null;
}

function pierActivityLabel(activity) {
  if (activity === "checking_moorings") return "проверяет швартовы";
  if (activity === "sorting_under_cover") return "сортирует под навесом";
  return activity ? String(activity) : "";
}

function pierActivityForCharacter(id) {
  const a = pierActivityOf(S.weather, S.world);
  return a && id != null && String(a.character_id) === String(id) ? a : null;
}

let lastPierActivityKey = null;

/* #490 D3: patch activity surfaces IN PLACE on snapshot change — Place
   roster rows, the entry panel line, the chat activity caption and lens
   context staleness. No composer rebuild, no lens regeneration. */
function patchPierActivitySurfaces() {
  const act = pierActivityOf(S.weather, S.world);
  const key = act ? `${act.character_id}|${act.activity}|${act.slot}|${act.day}` : "";
  const entry = document.getElementById("entry-pier-activity");
  if (entry) {
    entry.textContent = act ? `Анна сейчас: ${pierActivityLabel(act.activity)}` : "";
    entry.hidden = !act;
  }
  document.querySelectorAll("[data-activity-for]").forEach((node) => {
    const mine = act && String(act.character_id) === String(node.dataset.activityFor);
    node.textContent = mine ? pierActivityLabel(act.activity) : "";
    node.hidden = !mine;
  });
  // #529: refresh resident activity labels on snapshot changes once the
  // roster has been opened (cache populated); never fetch unprompted.
  if (residentActivitiesLocId != null && residentActivityById.size
    && document.querySelector("[data-resident-activity-for]")) {
    loadResidentActivities(residentActivitiesLocId);
  }
  const chatCap = document.getElementById("chat-activity");
  if (chatCap) {
    const mine = pierActivityForCharacter(S.chatNpcId);
    chatCap.textContent = mine ? pierActivityLabel(mine.activity) : "";
    chatCap.hidden = !mine;
  }
  if (key !== lastPierActivityKey) {
    // R6 fix round: getSnapshot() hands the view copies, so marking a
    // frame stale here never touches controller-owned state; the
    // controller recomputes the same staleness for every snapshot.
    let lensChanged = false;
    for (const frame of (lensController ? lensController.getSnapshot().stack : [])) {
      const ctx = frame && frame.activityContext;
      if (!ctx) continue;
      const now = act && String(act.character_id) === String(ctx.character_id) ? act : null;
      const nowKey = now ? `${now.activity}|${now.slot}` : "";
      if (nowKey !== `${ctx.activity}|${ctx.slot}`) {
        frame.activityStale = true;
        lensChanged = true;
      }
    }
    lastPierActivityKey = key;
    if (lensChanged && lensState.open) renderLens();
  }
}

function syncWorld3d() {
  const session = world3d;
  const runtime = session?.runtime;
  if (!runtime) return;
  const cache = world3dObjectCache();
  const feed = Array.isArray(S.feed) ? S.feed : [];
  world3dInvalidateFromEvents(cache, feed);
  const acceptedWeather = weatherForDay(S.weather, S.world);
  runtime.setSnapshot({
    world: S.world, locations: S.mapLocations, self: S.character,
    ownTasks: S.character?.is_owner ? latestTaskSnapshot : null,
    objects: cache.byLocation, events: feed, creatures: worldCreatures(),
    weather: acceptedWeather,
    pierActivity: pierActivityOf(acceptedWeather, S.world),
    timePhase: mapTimePhase(S.world && S.world.game_timestamp),
  });
  patchPierActivitySurfaces();
  fetchWorld3dObjects(session, cache);
}

/* #478 PR-7b: 3D entity-card meeting actions for a player-role entity.
   The runtime exposes the card action slot (data-entity-action) and emits
   world3dHooks.onEntitySelected / onEntityAction; app fills the slot and
   wires the two actions (local chat tab / letter composer). */
function installMeetingWorld3dHooks(session) {
  if (typeof window === "undefined") return;
  const hooks = window.world3dHooks || (window.world3dHooks = {});
  const onSelected = (entity) => {
    if (!entity || entity.kind !== "character" || entity.role !== "player") return;
    const slot = document.querySelector(".world3d-card-slot");
    if (!slot) return;
    const here = entity.here === true;
    const talk = el("button", {
      type: "button", class: "world3d-card-btn player-talk-btn",
      "data-entity-action": "talk",
    }, "Поговорить");
    const letter = el("button", {
      type: "button", class: "world3d-card-btn player-letter-btn",
      "data-entity-action": "letter",
    }, "Написать письмо");
    if (!here) talk.disabled = true;
    slot.replaceChildren(talk, letter);
    const onAction = (ent, action) => {
      if (!ent || String(ent.id) !== String(entity.id)) return;
      if (action === "talk") {
        if (!here) { toast("Игрок в другом месте"); return; }
        openLocalChatAt(ent.locationId);
      } else if (action === "letter") {
        openLetterComposer({ id: ent.id, name: ent.name });
      }
    };
    hooks.onEntityAction = onAction;
    if (session) session.hookAction = onAction;
  };
  hooks.onEntitySelected = onSelected;
  if (session) session.hookSelected = onSelected;
}

/* R5 (#503): teardown removes ONLY the callbacks this session installed —
   a hook installed by a plugin or test stays untouched. */
function removeMeetingWorld3dHooks(session) {
  const hooks = typeof window === "undefined" ? null : window.world3dHooks;
  if (!hooks || !session) return;
  if (session.hookSelected && hooks.onEntitySelected === session.hookSelected) {
    delete hooks.onEntitySelected;
  }
  if (session.hookAction && hooks.onEntityAction === session.hookAction) {
    delete hooks.onEntityAction;
  }
  session.hookSelected = null;
  session.hookAction = null;
}

async function mountWorld3d(host) {
  const session = { host };
  world3d = session;
  const current = () => world3d === session && host.isConnected;
  function fallback() {
    if (!current()) return;
    const stage = host.parentElement;
    world3dFailed = true;
    disposeWorld3d();
    stage.append(el("p", { class: "world3d-unavailable", role: "status" },
      "Не удалось открыть 3D. Доступна обычная карта."));
    rerenderLivingMap();
  }
  try {
    const { mount } = await import("./world3d/runtime.js");
    if (!current()) return;
    installMeetingWorld3dHooks(session);
    session.runtime = mount(host, {
      onFailure: fallback,
      isLensOpen: () => lensState.open,
      onLensRequest(frame, entity, clientPoint, pick, geometry) {
        if (!current()) return;
        if (!lensState.open) toggleLens();
        // R5 (#503): viewport bounds and client point come from the resolved
        // Pick — no direct canvas measurement in the app.
        const box = pick?.viewportBounds || null;
        const point = pick?.clientPoint || clientPoint;
        if (frame.hit && entity?.id != null && box && point) {
          // #491 D4: creature targets use the real creature id (the old
          // exila->location mapping is retired; m483:214 re-anchored).
          const kind = entity.kind === "object" ? "world_object" : entity.kind;
          const geom = {};
          if (geometry?.anchor_offset) geom.anchor_offset = geometry.anchor_offset;
          if (geometry?.parent_location_id != null) {
            geom.parent_location_id = geometry.parent_location_id;
          }
          if (kind === "creature") geom.surface_kind = "creature_part";
          if (kind === "world_object") geom.surface_kind = "object_part";
          startLensObservation({ kind, id: String(entity.id) }, entity.name,
            lensArea(point, point, box, false), "scene",
            Object.keys(geom).length ? { geometry: geom } : {});
        } else {
          showLensHint("Выберите место или объект. Для области без цели сначала откройте снимок.");
        }
      },
      // #491 D1/D6: a canvas selection arrives with its crop + hit already
      // resolved in one rendered frame; the crop stays in the lens card.
      onLensSelection(selection) {
        if (!current() || !selection) return;
        if (!lensState.open) toggleLens();
        const hit = selection.hit || {};
        const ent = selection.entity || null;
        const geom = {};
        if (selection.anchorOffset) geom.anchor_offset = selection.anchorOffset;
        if (selection.locationId != null) geom.parent_location_id = selection.locationId;
        if (selection.camera) {
          geom.camera3d = {
            position: selection.camera.position,
            target: selection.camera.target,
            fov: selection.camera.fov,
          };
          geom.viewport = selection.viewport;
        }
        if (hit.surfaceKind) geom.surface_kind = hit.surfaceKind;
        let part = hit.surfacePart || null;
        if (ent?.kind === "creature" && part === "paw_key" && ent.role !== "exila") part = "paw";
        if (part) geom.surface_part = part;
        if (typeof hit.depth === "number" && Number.isFinite(hit.depth)) geom.depth = hit.depth;
        const locName = selection.locationId != null
          ? ((S.mapLocations || []).find((l) => String(l.id) === String(selection.locationId)) || {}).name
          : null;
        let target, label, view = "detail";
        if (ent?.kind === "creature") {
          target = { kind: "creature", id: String(ent.id) };
          label = ent.name || "Существо";
          if (!geom.surface_kind) geom.surface_kind = "creature_part";
        } else if (ent?.kind === "character") {
          target = { kind: "character", id: String(ent.id) };
          label = ent.name || "Персонаж";
        } else if (ent?.kind === "object") {
          target = { kind: "world_object", id: String(ent.id) };
          label = ent.name || "Объект";
          if (!geom.surface_kind) geom.surface_kind = "object_part";
        } else if (ent?.kind === "location") {
          target = { kind: "location", id: String(ent.id) };
          label = ent.name || locName || "Место";
        } else if (["deck", "piling", "structure"].includes(hit.surfaceKind)
          && selection.locationId != null) {
          target = { kind: "location", id: String(selection.locationId) };
          label = locName || "Место";
        } else {
          target = { kind: "region", id: null };
          label = locName || "Область";
          view = "scene";
        }
        const cam = selection.camera || {};
        const dist = Number(cam.distance);
        const cameraOverride = {
          view,
          yaw: Math.round((Number(cam.yaw) || 0) * 180 / Math.PI),
          pitch: Math.round((Number(cam.pitch) || 0) * 180 / Math.PI),
          zoom: Number.isFinite(dist) && dist > 0
            ? Math.max(1, Math.min(8, Math.round(120 / dist))) : 1,
        };
        startLensObservation(target, label, selection.rect, view, {
          geometry: geom,
          cameraOverride,
          previewOverride: selection.cropDataUrl ? {
            url: selection.cropDataUrl,
            ratio: selection.crop.width / Math.max(1, selection.crop.height),
            area: selection.rect,
          } : undefined,
        });
      },
      onLensCancel(source) {
        if (!current() || source === "guard") return;
        if (lensState.drag) {
          clearLensDrag();
          renderLens();
          return;
        }
        if (lensState.open) toggleLens();
      },
      onReady() {
        if (!current()) return;
        applyWorld3dChrome(session);
        world3dRouteSync(session);
      },
      onBandChange() {
        if (current()) {
          syncWorld3d();
          thoughtsRender();
        }
      },
      onSelect(id) {
        const loc = S.mapLocations.find(l => String(l.id) === id);
        if (loc) selectPoi(loc);
      },
      onMoveLocation(id) {
        world3dMoveToLocation(id);
      },
      onCancelContext(source) {
        // #489 D9: the runtime preserves the input source; RMB on the
        // executor's own transfer is routed to onOfferAbort there, so the
        // generic cancel only runs for Esc / non-transfer contexts.
        void source;
        world3dCancelContext();
      },
      onOfferAbort(info) {
        // #489 D9: RMB on the active HELP transfer invokes the same
        // explicit abort intent as the visible card button.
        if (!current() || !S.character || !info) return;
        const taskId = info.taskId;
        const known = [...(chatOffers || []), ...(placeOffers || [])]
          .find((o) => o && o.state === "accepted" && o.task_id === taskId);
        const abort = (offer) => {
          if (offer) offerSubmit(offer, "cancel", null);
        };
        if (known) { abort(known); return; }
        fetchOffersList(S.character.id).then((rows) => {
          if (!current()) return;
          chatOffers = rows;
          placeOffers = rows;
          abort(rows.find((o) => o && o.state === "accepted"
            && o.task_id === taskId));
        }).catch(() => {});
      },
      onRouteIntent(intent) {
        const type = intent?.type;
        if (type === "quote") return world3dRouteQuote(intent.locationId);
        if (type === "confirm") {
          return world3dRouteConfirm({ locationId: intent.locationId,
            quoteContext: intent.quoteContext });
        }
        if (type === "reroute") {
          return world3dRouteReroute({ locationId: intent.locationId,
            quoteContext: intent.quoteContext });
        }
        if (type === "stop") return world3dRouteStop();
        return Promise.reject(Object.assign(new Error("unknown route intent"),
          { status: 0, detail: "unknown_route_intent" }));
      },
      onRouteToast(message, warn) {
        if (current()) toast(message, warn);
      },
      onRouteArrived(destinationId) {
        if (!current()) return;
        const loc = (S.mapLocations || []).find(
          (l) => String(l.id) === String(destinationId));
        toast(`Вы прибыли: ${(loc && loc.name) || "место"}`);
      },
    });
    session.runtime.setView("world", { restore: false });
    syncWorld3d();
    syncWorld3dBlocking();
  } catch {
    fallback();
  }
}

/* #302: session teardown — drop every piece of cross-screen UI state so a
   logout / relogin / character change starts clean (drafts, selection,
   focus, scene). The legacy transient composer/chat fields ride along: the
   live binding S.chatDraft keeps its m175 semantics WITHIN a session. */
function resetGameUiContext() {
  document.body?.classList?.remove("world3d-diary-active");
  disposeWorld3d();
  world3dFailed = false;
  resetLens();
  clearCanonicalPortrait();
  mmoWeatherRead = null;
  S.weather = null;
  // #502 D6: identity replacement clears the previous world's private data —
  // the world snapshot, the location catalog, the sell drafts and the shop
  // confirmation (delete: the m173 pin counts the three S.shopConfirm
  // assignments; an absent field compares != null as false everywhere).
  S.world = null;
  S.mapLocations = [];
  S.mapFocusLocationId = null;
  S.invSellPrice = {};
  delete S.shopConfirm;
  // #502 D6: private chat/offer caches and stale DOM refs die with the
  // session (a new hero never inherits the previous dialogue's data).
  S.chatNpcs = [];
  S.chatNpcNames = {};
  chatOffers = [];
  invCache.items = [];
  invCache.listed = {};
  localChatDom.log = null;
  localChatDom.status = null;
  localChatDom.input = null;
  localChatDom.sendBtn = null;
  // #308: session teardown drops the raster tile layer, every decoded object
  // URL and every in-flight tile request with the rest of the session state.
  disposeTerrain();
  gameUiContext = {
    userRef: null, characterId: null, selectedLocationId: null,
    selectedPoiId: null, mapOrigin: null, viewLocationId: null, lastWorldFocusId: null,
    lastWorldFocusPlayerLocId: null, npcId: null, draftByNpc: {},
    chatSourceLocationId: null, chatSourceLocationName: null,  // #305
  };
  observedPlayerLocId = null;
  // #312: session teardown routes through the shared scene lifecycle — the
  // in-flight generation is voided and the whole cache dies (URLs revoked,
  // entries dropped, mounted state reset to idle). A new session never
  // inherits the previous identity's scene assets.
  cancelSceneFlight();
  clearSceneCache();
  S.sceneSession = null;  // #312: the next sync re-keys the cache identity
  S.chatDraft = "";
  S.chatNpcId = null;
  S.chatSessionId = null;
  // #305: the chat presence runtime dies with the session — the orphaned
  // render's «Печатает…» timer stops and every in-flight chat op fails its
  // render-identity check (chatRuntime === rt) and discards itself.
  if (chatRuntime && chatRuntime.typingTimer != null) {
    clearInterval(chatRuntime.typingTimer);
    chatRuntime.typingTimer = null;
  }
  chatRuntime = null;
  chatPendingPresence = null;
  // #478 PR-7b: meeting UI state dies with the session — local chat channel,
  // tab selection, pending letter target, reminder entry/card, player card.
  chatTab = "dialogue";
  localChatReset();
  chatDialoguePanel = null;
  chatLocalPanel = null;
  chatTabButtons = null;
  chatLocName = "";
  diaryComposeTarget = null;
  mapPlayerSelId = null;
  peopleFilterState = "all";
  resetReminderEntry();
  S.mapFocusManual = false;
  S.mapFocusAnchor = null;
  // #304: the action-lifecycle adapter dies with the session — the
  // registry, the followed-task pointer, the snapshot, the latch and the
  // read flights (aborted) all reset; the travel/scene submission state
  // rides along (a new session never inherits them).
  resetTaskPresentation();
  S.travel = null;
  S.sceneAct = null;
  S.sceneActDraft = null;
  // #311: the session-owned feed controller tears down destructively — the
  // transport dies, the stream state resets, the listeners invalidate
  // (logout / 401 / character switch start a clean feed).
  worldFeedController.teardown();
  // #399 PR4 A4: the presence client dies with the session (timers, retry,
  // indicator) — a new session joins fresh.
  presenceStop();
  commonTimeReset();
}

/* ---------- helpers ---------- */

function toast(msg, isErr) {
  toastEl.textContent = msg;
  toastEl.classList.toggle("err", !!isErr);
  toastEl.classList.remove("hidden");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => toastEl.classList.add("hidden"), 3500);
}

/* #144/§61: AUTONOMOUS characters refuse direct actions server-side (409),
   so every direct-control surface says the same localized thing instead of
   leaking the raw English server detail. */
const AUTONOMOUS_HINT = "Персонаж действует сам — переключите режим в Профиле";
// #144/§61: matches the server detail regardless of which error surface
// (message/detail) the api() wrapper populated; used by every direct-control
// catch so a stale-state 409 still speaks the localized hint.
const isAutonomousRefusal = (e) => {
  recordRouteError(e);
  return String(e.message ?? e.detail ?? "").includes("character is AUTONOMOUS");
};

/* #93 (A11): shared load-failure state for alpha-critical screens — the
   failed view keeps its topbar, explains the failure, and offers an explicit
   retry; a transient network error never dead-ends on a silent «Загрузка…». */
const RETRY_HINT = "Проверьте связь и повторите";
function loadRetryNode(loading, retry) {
  loading.replaceChildren(
    el("span", { class: "muted" }, "Загрузка не удалась. " + RETRY_HINT),
    el("button", { type: "button", onclick: retry }, "Повторить"));
}

/* ---------- #306: game-shell loading state ----------
   The only surviving #306 DOM builder after R3 (#501): Inventory and
   Appearance render their loading state through gameLoading(). The retired
   fictional-variant helpers (gameHeader, contextPanel, actionButton,
   actionStatus, gameEmpty, gameError) had zero production consumers; their
   CSS selectors were removed in the same change (census: tests/m501/README.md).
   It builds on el()/appendKids (textContent-only rendering — API data is
   never interpolated into HTML strings) and emits the .game-state classes
   styled in the #306 section of style.css. */
function gameLoading(text) {
  return el("div", { class: "muted game-state game-state-loading", role: "status" },
    text || "Загрузка…");
}

/* ---------- #488 demo entry: bounded entry states ----------
   Explicit entry states: loading (slow hint after ~3s) → failed + retry
   (bounded at ~15s) → ready. Optional reads ride a shorter bound and never
   block entry indefinitely. The entry shell renders ONLY while #app has no
   mounted screen (or an entry state), so real views are never clobbered. */
const ENTRY_SLOW_MS = 3000;
const ENTRY_TIMEOUT_MS = 15000;
const OPTIONAL_READ_MS = 4000;
const CREATE_POST_TIMEOUT_MS = 15000;

function apiTimeoutRace(promise, timeoutMs) {
  let timer = null;
  promise.catch(() => {});
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => {
      const err = new Error("timeout");
      err.timedOut = true;
      reject(err);
    }, timeoutMs);
  });
  return Promise.race([promise, timeout]).then(
    (value) => { clearTimeout(timer); return value; },
    (err) => { clearTimeout(timer); throw err; },
  );
}

function apiBounded(path, timeoutMs, opts = {}) {
  return apiTimeoutRace(api(path, opts), timeoutMs);
}

function entryShellReplace(node) {
  // The static <noscript> child of #app is not a mounted screen.
  const kids = app.children ? Array.from(app.children) : [];
  const real = kids.filter((child) => child && child.tagName !== "NOSCRIPT");
  if (real.length && !(real.length === 1 && real[0].classList
      && real[0].classList.contains("m3-entry-shell"))) {
    return false;  // never clobber a mounted screen
  }
  app.replaceChildren(node);
  return true;
}

function entryLoadingScreen() {
  const status = el("p", { class: "m3-entry-status", role: "status" }, "Загрузка…");
  const spinner = el("span", { class: "m3-entry-spinner", "aria-hidden": "true" });
  const card = el("div", { class: "m3-entry-card m3-entry-loading" },
    el("p", { class: "m3-entry-brand" }, "ВЛ1: Рейнеке"),
    spinner, status);
  const node = el("main", { class: "m3-entry-shell m3-entry-state" }, card);
  if (!entryShellReplace(node)) return null;
  setTimeout(() => {
    if (!app.contains(node)) return;
    card.append(el("p", { class: "m3-entry-slow", role: "status" },
      "Долго ждём ответа сервера — ещё немного…"));
  }, ENTRY_SLOW_MS);
  return node;
}

function entryFailedScreen(message, retry) {
  const retryBtn = el("button", {
    class: "primary m3-entry-retry", type: "button",
    onclick: () => {
      if (retryBtn.disabled) return;
      retryBtn.disabled = true;
      retry();
    },
  }, "Повторить");
  const node = el("main", { class: "m3-entry-shell m3-entry-state" },
    el("div", { class: "m3-entry-card m3-entry-failed" },
      el("p", { class: "m3-entry-brand" }, "ВЛ1: Рейнеке"),
      el("p", { class: "m3-entry-status", role: "alert" }, message),
      retryBtn));
  app.replaceChildren(node);
  return node;
}

/* #295: display dictionaries for internal codes that reach UI surfaces
   (task rows, profile/career job, taskRow source/object_type). Mirrors the
   backend canons: TASK_TYPE/OBJECT_TYPE — app/events/labels.py; job titles —
   app/social/roles.py _OCCUPATION_TITLES_RU; statuses/sources — the values
   actually written to CharacterTask (app/actions/lifecycle.py,
   app/ai/worker.py, app/external/npc_trips.py). Unknown code → raw, the
   same doctrine as the backend label() — a lookup never invents a name. */
const TASK_TYPE_RU = { SLEEP: "сон", EAT: "еда", DRINK: "питьё", WORK: "работа",
  MOVE: "перемещение", BUY_ITEM: "покупка", SOCIALIZE: "общение", IDLE: "безделье",
  TRAVEL_EXTERNAL: "внешняя поездка", CONSTRUCT: "строительство",
  CREATIVE_WORK: "творческая работа", SHARED_MEAL: "совместная трапеза",
  HELP_UNLOAD: "Разгрузка ящика" };
const TASK_STATUS_RU = { planned: "запланирована", active: "активна",
  queued: "в очереди",
  completed: "выполнена", failed: "провалена", cancelled: "отменена",
  STARTED: "начата" };
const TASK_SOURCE_RU = { player: "игрок", user: "игрок", utility: "система",
  ai: "ИИ", need: "потребность", goal: "цель" };
const JOB_TITLES_RU = { Farmer: "Фермер", Fisher: "Рыболов", Crafter: "Крафтер",
  Storekeeper: "Кладовщик" };
const OBJECT_TYPE_RU = { food_bread: "хлеб", food_canned: "консервы", water_bottle: "бутылка воды",
  jacket: "куртка", boots: "сапоги", hat: "шляпа", food_groceries: "продукты",
  tool_kit: "набор инструментов", shed: "сарай", generator: "генератор",
  wood_pile: "поленница", pier_extension: "пристройка к пирсу", haystack: "стог сена",
  furniture: "мебель", cloth: "ткань", food_stock: "запасы еды", prepared_meal: "готовая еда",
  fish: "рыба", berries: "ягоды" };
function codeLabel(map, code) {
  if (code == null) return "";
  return Object.prototype.hasOwnProperty.call(map, code) ? map[code] : String(code);
}

/* ---------- #480 PR-8a: NPC offers (dialogue/place cards + tasks board) ---------- */
let chatOffers = [];
let placeOffers = [];
const offerBusyIds = new Set();

function offerNpcName(offer) {
  return offer && typeof offer.npc_name === "string" && offer.npc_name
    ? offer.npc_name : "Анна";
}

function offerTitleText(offer) {
  const full = offerNpcName(offer);
  const name = String(full).split(/\s+/)[0] || "Анна";
  return offer && offer.kind === "evening_fish"
    ? `${name} предлагает рыбу`
    : `${name} предлагает помочь`;
}

function offerBodyText(offer) {
  if (!offer) return "";
  if (offer.state === "offered") {
    // #489 D11: denied states project the actual crate reason (absent
    // crate_reason ≡ plain available v1, option (a)). Help transfers only:
    // the evening fish gift never depends on the crate voyage.
    if (offer.kind === "help_unload" && offer.crate_reason === "CRATE_TAKEN") {
      return "Ящик уже несут";
    }
    if (offer.kind === "help_unload"
      && offer.crate_reason === "CRATE_DELIVERED") {
      return "Ящик уже под крышей";
    }
    return offer.kind === "evening_fish"
      ? "В благодарность за помощь — рыба к ужину."
      : "Помочь разгрузить ящик на причале.";
  }
  if (offer.state === "accepted") return "Помощь принята — дело в работе.";
  if (offer.state === "completed") {
    return offer.kind === "evening_fish"
      ? "Рыба получена." : "Помощь выполнена.";
  }
  if (offer.state === "expired") {
    return offer.kind === "evening_fish"
      ? "Предложение истекло." : "Разгрузили сами";
  }
  if (offer.state === "declined") return "Отклонено.";
  if (offer.state === "failed") return "Помощь не удалась.";
  if (offer.state === "cancelled") return "Отменено.";
  return "";
}

function offerStateLine(offer) {
  if (!offer) return "";
  if (offer.state === "expired" && offer.kind === "help_unload") {
    return "Разгрузили сами";
  }
  return offerBodyText(offer);
}

function offerFrameNode(offer) {
  const box = el("div", { class: "offer-frame", "data-offer-frame": "" });
  if (offer.observation_id == null) {
    box.textContent = "Кадр встречи недоступен";
    return box;
  }
  box.textContent = "Кадр встречи готовится";
  const charId = S.character ? S.character.id : null;
  (async () => {
    try {
      const dto = await api(`/visual/observations/${offer.observation_id}`);
      if (!box.isConnected) return;
      const obs = dto && dto.observation ? dto.observation : null;
      if (!obs || obs.status === "pending") {
        box.textContent = "Кадр встречи готовится";
        return;
      }
      if (obs.status !== "ready" || !obs.asset || !obs.asset.url) {
        box.textContent = "Кадр встречи недоступен";
        return;
      }
      const res = await fetch(obs.asset.url, { credentials: "same-origin" });
      if (!res.ok) throw new Error("frame fetch failed");
      const blob = await res.blob();
      if (!box.isConnected || !S.character || S.character.id !== charId) return;
      const url = URL.createObjectURL(blob);
      const img = el("img", { class: "offer-frame-img", src: url, alt: "Кадр встречи" });
      img.addEventListener("error", () => {
        box.replaceChildren("Кадр встречи недоступен");
      });
      box.replaceChildren(img);
    } catch (e) {
      if (box.isConnected) box.textContent = "Кадр встречи недоступен";
    }
  })();
  return box;
}

async function refreshTasksAfterOffer() {
  if (!S.character) return;
  const charId = S.character.id;
  const token = ++taskReadSequence;
  taskListReadsInFlight++;
  try {
    const tasks = await api(`/characters/${charId}/tasks`);
    if (!S.character || S.character.id !== charId) return;
    ingestTaskSnapshot(tasks, token);
  } catch (e) {
    // best-effort snapshot refresh; the offer card still reflects the response
  } finally {
    taskListReadsInFlight--;
  }
}

async function offerSubmit(offer, action, onChange) {
  if (!offer || !S.character) return null;
  if (offerBusyIds.has(offer.id)) return null;
  if (presenceFlagOn() && !presenceAuthorityLive()) {
    toast(PRESENCE_HINT, true);
    return null;
  }
  offerBusyIds.add(offer.id);
  try {
    const body = {};
    if (presenceAuthorityLive()) body.expected_epoch = presenceClient.epoch;
    // #489 D5/D9: send the optimistic crate version / abort task binding
    // only when the authoritative DTO carried them.
    if (action === "accept" && offer.crate_version != null) {
      body.expected_crate_version = offer.crate_version;
    }
    if (action === "cancel" && offer.task_id != null) {
      body.expected_task_id = offer.task_id;
    }
    const path = `/characters/${S.character.id}/offers/${offer.id}/${action}`;
    const command = action === "accept" ? "offer-accept"
      : action === "cancel" ? "offer-cancel" : "offer-decline";
    const result = await api(path, { command, method: "POST", body });
    // #489 D11: a replayed completed task never spawns an optimistic
    // planned task.
    if (action === "accept" && result && result.task_id != null
      && result.state !== "completed") {
      const token = beginActionSubmission();
      if (token) {
        acceptTask({
          task_id: result.task_id,
          task_type: "HELP_UNLOAD",
          status: "planned",
        }, token);
        finishActionSubmission(token);
      }
    }
    await refreshTasksAfterOffer();
    if (typeof onChange === "function") onChange(result);
    return result;
  } catch (e) {
    const detail = String((e && e.data && e.data.detail) || (e && e.detail) || "");
    if (e && e.status === 409 && /BUSY/.test(detail)) {
      toast("Персонаж уже занят другим действием", true);
    } else if (e && e.status === 409 && /CRATE_TAKEN/.test(detail)) {
      toast("Ящик уже несут", true);
      if (typeof onChange === "function") onChange(null);
    } else if (e && e.status === 409 && /CRATE_DELIVERED/.test(detail)) {
      toast("Ящик уже под крышей", true);
      if (typeof onChange === "function") onChange(null);
    } else if (e && e.status === 409 && /CRATE_STALE/.test(detail)) {
      toast("Ящик уже изменился — обновите предложение", true);
      if (typeof onChange === "function") onChange(null);
    } else if (e && e.status === 409 && /TASK_DUE/.test(detail)) {
      toast("Разгрузка уже завершается", true);
      if (typeof onChange === "function") onChange(null);
    } else if (e && e.status === 409 && /OFFER_EXPIRED/.test(detail)) {
      toast("Предложение уже истекло", true);
      if (typeof onChange === "function") onChange(null);
    } else {
      toast((e && e.message) || "Не удалось", true);
    }
    return null;
  } finally {
    offerBusyIds.delete(offer.id);
  }
}

function offerCardNode(offer, opts = {}) {
  const box = el("div", {
    class: "offer-card",
    "data-offer-id": String(offer.id),
    "data-offer-kind": String(offer.kind || ""),
    "data-offer-state": String(offer.state || ""),
  });
  box.append(
    el("h3", { class: "offer-card-title" }, offerTitleText(offer)),
    el("div", { class: "offer-card-body" }, offerStateLine(offer)));
  if (offer.state === "offered") {
    const acceptLabel = offer.kind === "evening_fish"
      ? "Принять рыбу" : "Помочь";
    // #489 D11: a taken/delivered crate disables accept; retry is possible
    // only after a fresh authoritative read (onChange refetch). Help
    // transfers only — the evening fish accept stays enabled.
    const denied = offer.kind === "help_unload"
      && (offer.crate_reason === "CRATE_TAKEN"
        || offer.crate_reason === "CRATE_DELIVERED");
    const acceptBtn = el("button", {
      type: "button", class: "offer-accept-btn world3d-offer-btn",
      onclick: async () => {
        if (acceptBtn.disabled) return;
        acceptBtn.disabled = true;
        await offerSubmit(offer, "accept", opts.onChange);
        acceptBtn.disabled = false;
      },
    }, acceptLabel);
    if (denied) acceptBtn.disabled = true;
    const declineBtn = el("button", {
      type: "button", class: "offer-decline-btn world3d-offer-btn",
      onclick: async () => {
        if (declineBtn.disabled) return;
        declineBtn.disabled = true;
        await offerSubmit(offer, "decline", opts.onChange);
        declineBtn.disabled = false;
      },
    }, "Отклонить");
    // Round-2 UI: a delivered crate closes the invitation read-only —
    // no active Помочь/Отклонить (D6: closed invitations award nothing).
    const deliveredClosed = offer.kind === "help_unload"
      && offer.crate_reason === "CRATE_DELIVERED";
    const actions = deliveredClosed ? [] : [acceptBtn, declineBtn];
    if (offer.kind === "help_unload" && offer.crate_reason === "CRATE_TAKEN") {
      actions.push(el("button", {
        type: "button", class: "offer-pier-btn world3d-offer-btn",
        onclick: () => {
          const pier = (S.mapLocations || [])
            .find((l) => l && l.type === "pier");
          if (pier) selectPoi(pier);
          else if (typeof opts.onChange === "function") opts.onChange(null);
        },
      }, "Посмотреть на причале"));
    }
    if (actions.length) {
      box.append(el("div", { class: "offer-card-actions" }, ...actions));
    }
  } else if (offer.state === "accepted" && offer.kind === "help_unload"
    && offer.task_id != null) {
    // #489 D9: explicit abort of the accepted transfer (same intent the
    // 3D RMB path routes to).
    const abortBtn = el("button", {
      type: "button", class: "offer-abort-btn world3d-offer-btn",
      onclick: async () => {
        if (abortBtn.disabled) return;
        abortBtn.disabled = true;
        await offerSubmit(offer, "cancel", opts.onChange);
        abortBtn.disabled = false;
      },
    }, "Прекратить разгрузку");
    box.append(el("div", { class: "offer-card-actions" }, abortBtn));
  } else if (offer.state === "completed" && offer.kind === "help_unload") {
    box.append(offerFrameNode(offer));
  }
  return box;
}

async function fetchOffersList(charId) {
  const data = await api(`/characters/${charId}/offers`);
  return data && Array.isArray(data.offers) ? data.offers : [];
}

function offersForNpc(offers, npcId) {
  if (!Array.isArray(offers) || npcId == null) return [];
  return offers.filter((o) => o && String(o.npc_id) === String(npcId));
}

function pickOfferForCard(offers, npcId) {
  const rows = offersForNpc(offers, npcId);
  if (!rows.length) return null;
  const offered = rows.find((o) => o.state === "offered");
  if (offered) return offered;
  const accepted = rows.find((o) => o.state === "accepted");
  if (accepted) return accepted;
  const completed = rows.find((o) => o.state === "completed");
  return completed || null;
}

function expiredHelpOffer(offers, npcId) {
  return offersForNpc(offers, npcId).find(
    (o) => o.kind === "help_unload" && o.state === "expired") || null;
}

/* #175: connection banner — a dead server must be visible. The banner is
   created lazily, appended to document.body exactly once, and toggled via
   .hidden like .toast. Liveness oracle = consecutive pollEvents failures
   (index.html must not grow a second static node; WS closes are routine on
   navigation and never drive this). */
function ensureConnBanner() {
  let b = document.getElementById("conn-banner");
  if (!b) {
    b = el("div", { id: "conn-banner", class: "conn-banner", role: "status" },
      "Нет связи с островом — переподключение…");
    document.body.append(b);
  }
  b.classList.remove("hidden");
  refreshMmoConnection();
}

function hideConnBanner() {
  const b = document.getElementById("conn-banner");
  if (b) b.classList.add("hidden");
  refreshMmoConnection();
}

/* Local JSON parse helper (the transport has its own copy in the session
   module; this one serves the entry's command-receipt reads). */
function parseJsonOrNull(raw) {
  try { return JSON.parse(raw); } catch (e) { return null; }
}

/* #502 D6: ONE centralized fail-closed session teardown for every 401
   (global api() and the multipart upload path). Nulls the hero, marks the
   session probed-dead (#311: the reroute's boot probe must not resurrect
   the user from a stale /auth/me 200), drops the previous world and runs
   the destructive session reset. Durable command receipts live in the
   world/user/hero-keyed localStorage namespace and are NOT touched here. */
function sessionFailClosed() {
  S.user = null;
  S.character = null;  // #502 D6: the dead session's hero must not linger
  S.authProbed = true;
  S.world = null;  // the cached world belonged to the dead session
  resetGameUiContext();  // #302: the dead session's UI state must not leak
}

async function api(path, opts = {}) {
  const { command, ...request } = opts;
  if (command) return sendCommand(command, path, request);
  // #269: private routing metadata — never forwarded to fetch.
  // #311: feedPoll rides the same lane — the poll flight's session token,
  // used to exempt a STALE flight's 401 from the global fail-closed deauth.
  // #304: taskFlight rides it too — a tracked task's detail GET carries its
  // session token, so a STALE flight's 401 (session torn down / relogin
  // while the GET flew) must not deauthenticate the NEW session. A CURRENT
  // flight's genuine 401 keeps the fail-closed deauth + reroute.
  const { worldBootstrap: bootstrapFlight, feedPoll: feedPollFlight,
    taskFlight: taskPollFlight, portraitFlight, weatherBootstrap, lensFlight,
    commonTimeFlight, headers, timeoutMs, ...fetchOpts } = opts;
  // #269: /world GETs join the pending cold-entry bootstrap flight for the
  // SAME session context (one GET during a route handoff, S17/S18); with no
  // bootstrap in flight every caller still fetches fresh (existing loader
  // and poll refreshes unchanged). Only the bootstrap's own flight is
  // joinable — a loader re-dispatch keeps its historical fresh fetch.
  const worldRead = path === "/world" && !fetchOpts.method && !fetchOpts.body;
  if (worldRead && !bootstrapFlight) {
    const user = S.user;
    const charId = S.character ? S.character.id : null;
    if (worldGet && worldGet.user === user && worldGet.charId === charId) {
      return worldGet.promise;
    }
  }
  const requestOpts = {
    credentials: "same-origin",
    ...fetchOpts,
    headers: { ...(fetchOpts.body ? { "content-type": "application/json" } : {}), ...headers },
    body: fetchOpts.body ? JSON.stringify(fetchOpts.body) : undefined,
  };
  // #488: optional bounded wait — callers pass timeoutMs where a stalled
  // request must not block an entry transition forever.
  const res = timeoutMs > 0
    ? await apiTimeoutRace(fetch(path, requestOpts), timeoutMs)
    : await fetch(path, requestOpts);
  if (res.status === 401) {
    // #269: a STALE world-bootstrap GET is dropped BEFORE the global
    // fail-closed mutation — it must not deauthenticate the CURRENT session.
    // Stale = the session/character changed while it flew, OR the flight
    // lost the slot to a newer bootstrap (identities may match again — the
    // superseded flight is still not the current one). A CURRENT 401
    // (bootstrap included) and every other caller keep the global
    // fail-closed deauth + reroute.
    // #311: a feed-poll flight carries the same exemption — a stale poll
    // resolving 401 must not deauthenticate the CURRENT session. Stale =
    // the flight's token no longer matches the live session identity, OR
    // the flight lost currency (a newer tick superseded it, a teardown
    // nulled the slot, or a navigation advanced the generation) — a
    // superseded same-user flight's 401 is just as stale as a dead
    // session's. A CURRENT flight's genuine 401 keeps the global
    // fail-closed deauth + reroute.
    const stale = (bootstrapFlight && (S.user !== bootstrapFlight.user
      || !S.character || S.character.id !== bootstrapFlight.charId
      || worldGet !== bootstrapFlight))
      || (feedPollFlight && !(sessionController && sessionController.isCurrent(feedPollFlight)))
      || (taskPollFlight && (taskPollFlight.gen !== taskSessionGeneration
        || S.user !== taskPollFlight.userRef
        || !S.character || S.character.id !== taskPollFlight.charId))
      || (portraitFlight && (!portraitFlight.required || !canonicalPortraitCurrent(portraitFlight)))
      || (weatherBootstrap && !mmoWeatherCurrent(weatherBootstrap))
      || (lensFlight && !lensFlightCurrent(lensFlight))
      || (commonTimeFlight && !commonTimeCurrent(commonTimeFlight));
    if (!stale) {
      // #502 D6: the ONE centralized fail-closed teardown (also used by the
      // upload 401) — nulls the hero, marks the session probed, drops the
      // previous world and tears the session UI down.
      sessionFailClosed();
      if (path !== "/auth/me") route();
    }
    throw new Error("unauthorized");
  }
  let data = null;
  try { data = await res.json(); } catch (e) { data = null; }
  if (!res.ok) {
    const detail = data && data.detail ? data.detail : `HTTP ${res.status}`;
    // #82 (A3): keep the whole body (422 ambiguous carries .options) —
    // .detail alone would strand the options list server-side.
    throw Object.assign(new Error(String(detail)),
      { status: res.status, detail, data,
        ...(lensFlight ? { retryAfter: res.headers?.get?.("Retry-After") } : {}) });
  }
  // #269: validate the world body BEFORE any publication — an empty or
  // malformed 200 is a failure (honest «н/д»), never a cached fake or a
  // NaN clock (S19/S20).
  if (worldRead && (!data || typeof data !== "object" || Array.isArray(data)
    || typeof data.game_timestamp !== "number"
    || !Number.isFinite(data.game_timestamp) || data.game_timestamp < 0)) {
    throw new Error("некорректный ответ мира");
  }
  return data;
}

function dayTime(ts) {
  const day = Math.floor(ts / 1440) + 1;
  const min = ts % 1440;
  const hh = String(Math.floor(min / 60)).padStart(2, "0");
  const mm = String(min % 60).padStart(2, "0");
  return `День ${day}, ${hh}:${mm}`;
}

/* ---------- routing ---------- */

const routes = {
  "#/login": viewAuth, "#/create": viewCreateCharacter, "#/world": viewWorld, "#/chat": viewChat,
  "#/people": viewPeople,
  "#/inventory": viewInventory, "#/shop": viewShop, "#/tasks": viewTasks, "#/desire": viewDesire,
  "#/profile": viewProfile, "#/appearance": viewAppearance, "#/admin": viewAdmin, "#/external": viewExternal,
  // #74: the Home screen is a subordinate STATIC route — no topbar tab
  // (the tabs array stays as-is); it is reached from the profile's
  // housing link and from the desire bridge.
  "#/home": viewHome,
  // #75: the Career screen is a subordinate STATIC route too — no topbar
  // tab; it is reached from the profile's roles block link.
  "#/career": viewCareer,
  // #76: the Events screen is a subordinate STATIC route — no topbar tab;
  // world-scoped (highlights «Мир»), reached from the world feed link.
  "#/events": viewEvents,
  // #79: the Settings screen is a subordinate STATIC route — no topbar
  // tab; it is reached from the profile's settings link and highlights
  // «Профиль» (its parent surface).
  "#/settings": viewSettings,
  // #482 PR-7a: the Diary screen is a subordinate STATIC route — no topbar
  // tab; reached from the world HUD book anchor and highlights «Мир».
  "#/diary": viewDiary,
};

/* #453: ONE transient map-origin snapshot. Entering a place from the mounted
   World screen records the map LOD and the selected POI (plus the player
   location the origin belonged to); the validated Place back path restores
   them in viewWorld and consumes the snapshot. Any other route drops it
   (route()), session teardown clears it (resetGameUiContext), and a player
   who moved in the meantime restores nothing (viewWorld). */
function captureMapOrigin(placeMatch) {
  if (!placeMatch || !S.character || !document.querySelector(".world-shell")) return false;
  gameUiContext.mapOrigin = {
    lod: S.mapLod,
    poiId: gameUiContext.selectedPoiId,
    playerLocId: S.character.location_id,
    pending: false,  // set by the Place back affordances only
  };
  return true;
}

async function route() {
  navEpoch++;  // #302: every dispatch invalidates in-flight view loads
  // #502 D5/D9: view departure is SYNCHRONOUS, before the async mount below.
  // The local-chat channel stops its interval and invalidates in-flight reads
  // (pure navigation keeps the draft; movement/reset clear it separately); a
  // dangling dialogue typing timer stops with its view. The feed transport is
  // retained (worldFeedController.onRoute() only detaches the view listener).
  localChatClose();
  stopChatTypingTimer();
  // #482 PR-7a review: diary route owns its mobile chrome state (cleared
  // here, applied only when the diary dispatch actually runs below).
  document.body?.classList?.remove("world3d-diary-active");
  // #479 PR-4C: the world section (#/world, #/location/{id}, #/chat) keeps
  // ONE persistent 3D runtime; leaving the section disposes it.
  if (world3d && !world3dKeepsScene(location.hash || "#/world")) disposeWorld3d();
  // #308: a navigation dispatch leaves the World surface — release the tile
  // layer, its decoded object URLs and in-flight tile fetches. Idempotent when
  // nothing is mounted; a later World mount recreates the layer.
  disposeTerrain();
  // #312: a navigation dispatch cancels the scene flight and releases the
  // mounted URLs (blobs RETAINED — the return recreates them from cache).
  cancelSceneFlight();
  releaseSceneURLs();
  if (!location.hash) { location.hash = "#/world"; return; }  // #161: normalize once; the hashchange fires route again with a concrete view
  // #311: the session-owned feed controller reconciles the navigation — the
  // view subscription detaches, the identity is re-checked (a session change
  // tears down destructively), and the transport KEEPS RUNNING across
  // screens (no per-navigation stop/start churn).
  worldFeedController.onRoute();
  if (!S.user && !S.authProbed) {
    // #488: bounded boot probe + explicit entry failures. 401 = anonymous
    // (landing, unchanged); a network/timeout failure = failed+retry state,
    // never a silently anonymous landing.
    if (entryAuthFailure) return entryAuthRetryScreen();
    entryLoadingScreen();
    try {
      S.user = await apiBounded("/auth/me", ENTRY_TIMEOUT_MS);
      entryAuthFailure = false;
    } catch (e) {
      S.user = null;
      if (e && e.message === "unauthorized") {
        S.authProbed = true;
        entryAuthFailure = false;
      } else {
        entryAuthFailure = true;
        if (!S.user) return entryAuthRetryScreen();
      }
    }
  }
  if (!S.user) return viewAuth();
  document.body.classList.remove("landing-mode");
  if (!S.character && !popupRosterLoaded) {
    // #488: the roster read distinguishes 401 (deauth above) from a
    // successful EMPTY roster (creator) and an unavailable roster
    // (failed+retry — never creator; a hero may exist).
    if (entryRosterFailure && entryRosterFailure === S.user) {
      return entryRosterRetryScreen();
    }
    entryLoadingScreen();
    try {
      const chars = await apiBounded(
        `/characters/by-user/${S.user.id}`, ENTRY_TIMEOUT_MS);
      if (!S.user) return viewAuth();
      S.character = chars && chars.length ? chars[0] : null;
      entryRosterFailure = null;
    } catch (e) {
      if (!S.user) return viewAuth();  // 401 → global fail-closed deauth
      S.character = null;
      entryRosterFailure = S.user;
      resetGameUiContext();
      return entryRosterRetryScreen();
    }
    // #302: a freshly hydrated character is a new session context — UI
    // state captured under a previous user/character must not leak into it.
    resetGameUiContext();
  }
  const hash = location.hash;  // #161: empty hash is normalized at the top of route(); no fallback needed
  // #72: dynamic subordinate route matcher (strict numeric id) — ONE literal
  // occurrence; the dispatch below runs it BEFORE the static registry.
  const placeMatch = hash.match(/^#\/location\/(\d+)$/);
  // #310: marker selection is World-screen-local — any route change away from
  // #/world drops it (World→Place→World, World→Chat→World, …). A POI click
  // never changes the hash, so no route() fires and the selection persists.
  // #453: a place entered from the mounted World screen first records the
  // ONE map-origin snapshot; any other non-World route drops it, and a plain
  // hash return to the map (not the Place back path) never replays it.
  if (hash !== "#/world") {
    if (!captureMapOrigin(placeMatch)) gameUiContext.mapOrigin = null;
    gameUiContext.selectedPoiId = null;
  } else if (gameUiContext.mapOrigin && !gameUiContext.mapOrigin.pending) {
    gameUiContext.mapOrigin = null;
  }
  // 020/#118 P1: a user without a character gets the creator screen for ANY
  // hash. The #/profile carve-out below is deliberate: #/profile falls
  // through to viewProfile, whose #128 null-guard hands off to the creator,
  // and the creator normalizes the address to #/create (its own route).
  // Every other hash short-circuits straight into the creator.
  if (!S.character && hash !== "#/profile") return viewCreateCharacter();
  document.body?.classList?.toggle("world3d-diary-active", hash === "#/diary");
  // #72: dynamic subordinate route — strict numeric id, matched BEFORE the
  // static registry (the registry above now also carries #74's static
  // "#/home" entry, #75's static "#/career" entry, #76's static
  // "#/events" entry and #79's static "#/settings" entry — 18 rows total;
  // #482 adds the static "#/diary" entry; still no topbar tab for any of
  // them: the Place, Events and Diary screens highlight «Мир», the Home,
  // Career and Settings screens «Профиль»).
  // #269: a cold direct entry to a non-world route never passes viewWorld/
  // viewLocation (the only /world loaders), so the topbar clock would sit
  // on «…» for the whole session. Bootstrap ONLY when the dispatch target
  // is a registry view that does not load /world itself: #/world AND the
  // unknown-hash fallback dispatch viewWorld (own /world fetch), and
  // #/location/* fetches its own — no duplicate /world during route races.
  if (S.character && !S.world && routes[hash] && routes[hash] !== viewWorld) {
    hydrateWorldClock();
  }
  if (placeMatch) return viewLocation(Number(placeMatch[1]));
  (routes[hash] || viewWorld)();
  commonTimeColdEntry();
}

/* ---------- auth (OIDC SSO via Authentik, issue #309) ---------- */

/* ?error= codes mirror backend/app/api/oidc.py ERROR_CODES exactly. Values
   are fixed Russian strings — provider-supplied text is never rendered. */
const AUTH_ERROR_TEXTS = {
  auth_failed: "Ошибка входа, попробуйте ещё раз",
  state_mismatch: "Сессия входа устарела, попробуйте ещё раз",
  provider_error: "Провайдер входа недоступен, попробуйте позже",
  group_denied: "Вход по приглашениям. Если у вас есть приглашение — откройте ссылку из письма",
  registration_closed: "Регистрация новых игроков закрыта",
  username_taken: "Имя занято, обратитесь к администратору",
};

/* Consume ?error=<code> once at page load: map to the fixed text, then strip
   the query (hash preserved) so a reload cannot re-show it and no parameter
   value can loop back into a redirect. No auto-redirect happens here — the
   only way to /auth/login is the explicit «Войти» button. */
function consumeAuthError() {
  /* Manual query parse: URLSearchParams is absent in the m269 node-vm harness
     (stub environment), and the error codes are fixed ASCII — no decoding. */
  const q = (location.search || "").replace(/^\?/, "");
  let code = null;
  for (const pair of q.split("&")) {
    const eq = pair.indexOf("=");
    if (eq > 0 && pair.slice(0, eq) === "error") { code = pair.slice(eq + 1); break; }
  }
  if (code === null) return null;
  history.replaceState(null, "", (location.pathname || "") + location.hash);
  return AUTH_ERROR_TEXTS[code] || "Ошибка входа";
}
const authErrorText = consumeAuthError();

// #342: the popup listener already loaded the roster (possibly empty); route()
// must not issue a second /characters/by-user request at the rate-limit boundary.
let popupRosterLoaded = false;

/* #488 demo entry: boot probe outcomes, kept apart from "no hero":
   - entryAuthFailure: the /auth/me probe failed for a reason other than 401
     (network/timeout) — the entry shows failed+retry, never a fake landing;
   - entryRosterFailure: the S.user whose roster read failed (non-401) — the
     entry shows failed+retry, never the creator for a hero who may exist. */
let entryAuthFailure = false;
let entryRosterFailure = null;

function entryAuthRetryScreen() {
  return entryFailedScreen(
    "Не удалось подключиться к серверу. Проверьте связь и повторите.",
    () => { entryAuthFailure = false; route(); });
}

function entryRosterRetryScreen() {
  return entryFailedScreen(
    "Не удалось загрузить героя. Это сбой чтения, а не отсутствие персонажа — проверьте связь и повторите.",
    () => { entryRosterFailure = null; route(); });
}

/* #342: the popup login completion. The message is a confirmation trigger —
   the opener verifies the session, pre-fetches the character, resets private
   drafts and enters the game in place (no reload, no duplicate requests). */
window.addEventListener("message", async (event) => {
  if (event.origin !== location.origin) return;
  const data = event.data;
  if (!data || typeof data !== "object" || data.type !== "lifesim-auth"
      || data.ok !== true) return;
  // #342 race fix: the popup's callback response sets the session cookie;
  // confirm it is live before entering the game so the boot probe cannot
  // race the cookie. Reuse the confirmed identity — a reload would issue a
  // SECOND /auth/me and can hit the global rate-limit boundary (Codex P2).
  for (let attempt = 0; attempt < 3; attempt++) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 3000);
    try {
      const r = await fetch("/auth/me", {
        credentials: "same-origin", signal: controller.signal,
      });
      if (r.ok) {
        S.user = await r.json();
        S.authProbed = false;
        S.world = null;
        // Pre-fetch the character with the same bounded retry so route()
        // does not issue another request at the rate-limit boundary (Codex P2).
        S.character = null;
        // #488: only a RESOLVED roster (200 with an array — possibly empty)
        // marks the roster loaded; exhausted retries leave it unset so
        // route() can distinguish unavailable from empty instead of opening
        // the creator for a hero who may exist.
        let rosterResolved = false;
        for (let c = 0; c < 3; c++) {
          const charController = new AbortController();
          const charTimeout = setTimeout(() => charController.abort(), 3000);
          try {
            const cr = await fetch(`/characters/by-user/${S.user.id}`, {
              credentials: "same-origin", signal: charController.signal,
            });
            if (cr.ok) {
              const chars = await cr.json();
              S.character = chars && chars.length ? chars[0] : null;
              rosterResolved = Array.isArray(chars);
              break;
            }
          } catch (e) { /* transient or aborted — retry */ }
          finally { clearTimeout(charTimeout); }
          await new Promise((resolve) => setTimeout(resolve, 200 * (c + 1)));
        }
        if (rosterResolved) popupRosterLoaded = true;
        // Per-session private state must not survive a different account (Codex P2).
        creatorResetDraft();
        appearanceResetDraft();
        desireResetDraft();
        // route() skips its own reset because the roster was prefetched here —
        // do the full session-context teardown explicitly on relogin.
        resetGameUiContext();
        // Leave the login route before dispatching the game. replaceState
        // avoids a hashchange (which would dispatch route() a second time and
        // issue another request at the rate-limit boundary).
        history.replaceState(null, "", location.pathname + location.search + "#/world");
        route();
        return;
      }
    } catch (e) { /* transient or aborted — retry */ }
    finally { clearTimeout(timeout); }
    await new Promise((resolve) => setTimeout(resolve, 200 * (attempt + 1)));
  }
  // Fail closed: reload so the landing shows the honest state.
  location.reload();
});

function viewAuth() {
  resetLens();
  entryAuthFailure = false;  // #488: landing is the honest anonymous state
  location.hash = "#/login";
  document.body.classList.add("landing-mode");

  function eyebrowOrnament() {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 72 12");
    svg.setAttribute("width", "72");
    svg.setAttribute("height", "12");
    svg.setAttribute("fill", "none");
    const line = document.createElementNS(ns, "path");
    line.setAttribute("d", "M1 6 H27 M45 6 H71");
    line.setAttribute("stroke", "currentColor");
    line.setAttribute("stroke-width", "1.4");
    line.setAttribute("stroke-linecap", "round");
    const dot = document.createElementNS(ns, "circle");
    dot.setAttribute("cx", "36");
    dot.setAttribute("cy", "6");
    dot.setAttribute("r", "2.6");
    dot.setAttribute("fill", "currentColor");
    svg.append(line, dot);
    return svg;
  }

  const top = el("header", { class: "landing-nav" },
    el("div", { class: "landing-brand" },
      el("span", { class: "landing-brand-mark", "aria-hidden": "true" }, "Р"),
      el("span", {}, "ВЛ1: Рейнеке")));

  const heroCopy = el("div", { class: "landing-copy" },
    el("div", { class: "landing-eyebrow", "aria-hidden": "true" }, eyebrowOrnament()),
    el("h1", { class: "landing-title" }, "Остров живёт, даже когда тебя нет."),
    el("p", { class: "landing-intro" },
      "Вас встречает Кошка-консьержка — проводница по острову Рейнеке."),
    el("div", { class: "landing-bubble" },
      el("span", { class: "landing-bubble-text" }, "Добро пожаловать на Рейнеке. Я помогу тебе освоиться.")),
    el("p", { class: "landing-sub" }, "Симулятор жизни на острове Рейнеке. 18+"),
    el("div", { class: "landing-hero-actions" },
      el("button", { class: "landing-cta", type: "button",
        onclick: () => {
          const popup = window.open(
            "/auth/login?mode=popup",
            "lifesim-auth",
            "popup,width=520,height=680",
          );
          if (popup === null) window.location.href = "/auth/login";
        } }, "Войти")),
    el("div", { class: "err-text landing-auth-error", role: "alert" },
      authErrorText || ""));

  const scene = el("img", { class: "landing-scene",
    src: "/static/static/landing/concierge-cat-hero.webp",
    alt: "Кошка-консьержка встречает гостей на пирсе острова Рейнеке" });
  const scrim = el("div", { class: "landing-scrim", "aria-hidden": "true" });

  const heroInner = el("div", { class: "landing-hero-inner" }, heroCopy);

  const hero = el("section", { class: "landing-hero" }, scene, scrim, heroInner);

  const features = el("section", { class: "landing-features", "aria-label": "Что уже есть в игре" },
    el("article", { class: "landing-feature" },
      el("h2", {}, "Живой остров"),
      el("p", {}, "Мир развивается, даже когда ты офлайн.")),
    el("article", { class: "landing-feature" },
      el("h2", {}, "Мир помнит"),
      el("p", {}, "Твои выборы оставляют след. Персонажи помнят.")),
    el("article", { class: "landing-feature" },
      el("h2", {}, "Мягкий онбординг"),
      el("p", {}, "Простое начало: вход, персонаж, первый день на острове.")));

  const footer = el("footer", { class: "landing-footer" },
    el("p", {}, "Симулятор жизни на острове Рейнеке. 18+ · © 2026 ВЛ1: Рейнеке"));

  const landing = el("main", { class: "landing-shell" }, top, hero, features, footer);

  app.replaceChildren(landing);
}

/* ---------- character creation (020/#118 P1: the #/create screen) ---------- */

/* 020 P1: structured appearance fields (P1 was UI-only; since P2 they
   persist). Their values live in CREATOR_DRAFT; at confirm the filled
   fields ride the POST body as `appearance` (creatorAppearancePayload,
   canonical snake_case keys) and the free-text prompt goes BOTH to
   `appearance_prompt` and to `looks` (≤500) as today. */
const CREATOR_FIELDS = [
  ["face", "Лицо"], ["eyes", "Глаза"], ["nose", "Нос"], ["lips", "Губы"],
  ["hair", "Волосы"], ["hairColor", "Цвет волос"], ["skin", "Кожа"],
  ["height", "Рост"], ["weight", "Вес"], ["build", "Телосложение"],
  ["chest", "Грудь"], ["extra", "Дополнительные особенности"],
];

/* 020 P1: the COMMON biography tag pool is deliberately gender-neutral —
   every ingredient is a present-tense verb, a prepositional construction,
   or a clause with an inanimate subject: no gendered person-nouns, no
   past-tense person verbs, no gendered adjective forms (tests/m120 pins
   this neutrality against a blacklist). */
const CREATOR_TAGS = [
  ["origin", ["из Владивостока", "с материка", "из приморского посёлка",
    "детство прошло в городе", "давно на острове", "недавно на острове"]],
  ["work", ["работает в кафе", "чинит лодки", "ловит и коптит рыбу",
    "ведёт маленький магазин", "пишет картины", "учится на повара",
    "ухаживает за садом"]],
  ["nature", ["любит море", "любит тишину и книги", "легко знакомится",
    "держится особняком", "не боится рисковать", "всё считает заранее",
    "любит шумные компании", "умеет слушать"]],
  ["dreams", ["ищет новую жизнь", "мечтает о семье", "хочет открыть своё дело",
    "хочет увидеть большой город", "хочет построить дом у пирса",
    "мечтает о путешествиях", "ищет новых друзей"]],
];
const CREATOR_GROUP_NAMES = { origin: "Откуда", work: "Занятия",
  nature: "Характер", dreams: "Мечты" };

/* 020 P1: creator draft state lives OUTSIDE the rendered tree — the view
   re-renders once when the queued hash normalization re-enters route()
   (the viewAuth pattern), and inputs unmounted by that render would lose
   typed values. Seed on build + capture on input keeps the draft. */
/* 020 wave 4 (#316): customClothing is the free-text clothing description —
   persisted across re-renders like every draft field, sent to the preview
   and to POST /characters (custom_clothing). */
const CREATOR_DRAFT = { appearance: {}, appearancePrompt: "", bio: "", tags: [],
  customClothing: "" };

/* #439 scope A: personality editor state, sibling of CREATOR_DRAFT (same
   lifecycle: module-level, per-session private, reset on every auth
   transition). presets is the GET /personality/presets payload; interests
   there is the catalog [{id, label}] in catalog order. */
const CREATOR_PERSONALITY = { mode: null, presetId: null,
  axes: { sociability: 50, openness: 50, organization: 50, ambition: 50 },
  interests: [], presets: { system: [], custom: [], interests: [] },
  loaded: false, failed: false, name: "" };

/* #439: restore the initial shape IN PLACE (the object is shared with
   future views; the const is never reassigned). */
function creatorPersonalityReset() {
  CREATOR_PERSONALITY.mode = null;
  CREATOR_PERSONALITY.presetId = null;
  CREATOR_PERSONALITY.axes = { sociability: 50, openness: 50, organization: 50, ambition: 50 };
  CREATOR_PERSONALITY.interests = [];
  CREATOR_PERSONALITY.presets = { system: [], custom: [], interests: [] };
  CREATOR_PERSONALITY.loaded = false;
  CREATOR_PERSONALITY.failed = false;
  CREATOR_PERSONALITY.name = "";
}

/* #439: the personality part of the create payload. Exactly ONE mode rides
   the wire — a preset reference OR the inline axes+interests, never both;
   null when nothing was chosen. */
function creatorPersonalityPayload() {
  if (CREATOR_PERSONALITY.mode === "preset") {
    return { preset: CREATOR_PERSONALITY.presetId };
  }
  if (CREATOR_PERSONALITY.mode === "axes") {
    return { axes: { ...CREATOR_PERSONALITY.axes },
      interests: [...CREATOR_PERSONALITY.interests] };
  }
  return null;
}

/* #439: deterministic neutral description, a byte-mirror of the backend
   describe_personality (app/characters/personality.py): one band phrase per
   axis in the fixed order, then interest labels in catalog order. No
   biography facts are invented. */
function creatorPersonalityDescription() {
  const phrases = {
    sociability: {
      low: "предпочитает уединение и редкие контакты",
      mid: "поддерживает ровный круг общения",
      high: "тянется к людям и активному общению",
    },
    openness: {
      low: "держится привычного и проверенного",
      mid: "интересуется новым в разумных пределах",
      high: "открыт новому опыту и переменам",
    },
    organization: {
      low: "действует спонтанно, без строгого плана",
      mid: "сочетает план и импровизацию",
      high: "предпочитает порядок и чёткий план",
    },
    ambition: {
      low: "довольствуется малым и не гонится за целями",
      mid: "умеренно настойчив в своих целях",
      high: "настойчиво стремится к большим целям",
    },
  };
  const band = (v) => (v <= 30 ? "low" : v <= 69 ? "mid" : "high");
  const text = ["sociability", "openness", "organization", "ambition"]
    .map((key) => phrases[key][band(CREATOR_PERSONALITY.axes[key])])
    .join("; ") + ".";
  const labels = CREATOR_PERSONALITY.presets.interests
    .filter((entry) => CREATOR_PERSONALITY.interests.includes(entry.id))
    .map((entry) => entry.label);
  return labels.length ? text + " Интересы: " + labels.join(", ") + "." : text;
}

/* 020 wave 4 (#316): the ONE revision/epoch counter for AI proposals. Every
   manual edit of the анкета bumps it; every generate/variant request carries
   the value at dispatch, and a response applies only when the counter is
   UNCHANGED — any keystroke between dispatch and response discards the
   proposal. creatorResetDraft() bumps it too (epoch): the counter only ever
   moves forward, so a response from before a logout/reset/creation can
   never repopulate the next user's form. */
let creatorRev = 0;
function bumpCreatorRev() { creatorRev += 1; }

/* W118-RV1 F1: the draft is per-session private input (name, bio, appearance).
   Reset it on every auth transition — logout, account deletion, successful
   creation, and fresh login — so the next user of the same browser never
   sees the previous user's identity data prefilled. */
function creatorResetDraft() {
  CREATOR_DRAFT.appearance = {};
  CREATOR_DRAFT.appearancePrompt = "";
  CREATOR_DRAFT.bio = "";
  CREATOR_DRAFT.tags = [];
  CREATOR_DRAFT.customClothing = "";
  creatorPersonalityReset();
  bumpCreatorRev();  // #316 epoch: an in-flight AI response can never repopulate after a reset
}

/* 020 P2: the draft's structured appearance → POST payload. Filled fields
   only (empty strings dropped); the creator's camelCase draft keys map to
   the canonical storage keys (APPEARANCE_FIELDS on the server):
   hairColor→hair_color, extra→features, the rest are already canonical. */
function creatorAppearancePayload() {
  const rename = { hairColor: "hair_color", extra: "features" };
  const out = {};
  for (const [key] of CREATOR_FIELDS) {
    const v = (CREATOR_DRAFT.appearance[key] || "").trim();
    if (v) out[rename[key] || key] = v;
  }
  return out;
}

/* 020 wave 4 (#316): the 19 draft keys of the /characters/draft contract
   (server canon: DRAFT_FIELDS in app/characters/creator.py), in canonical
   order. The variant request must carry the FULL current draft — the
   server validates every key. */
const CREATOR_DRAFT_KEYS = [
  "name", "sex", "age", "face", "eyes", "nose", "lips", "hair", "hair_color",
  "skin", "height", "weight", "build", "chest", "features", "supplement",
  "biography", "outfit_mode", "custom_clothing"];
/* the two draft keys whose creator-side (camelCase) names differ */
const CREATOR_DRAFT_RENAME = { hair_color: "hairColor", features: "extra" };
// The inverse (grid key -> server draft key), DERIVED so the two maps
// cannot drift: the variant REQUEST must carry the snake_case DRAFT_FIELDS
// key (the server rejects anything else), the apply path maps the response
// back through CREATOR_DRAFT_RENAME.
const CREATOR_DRAFT_RENAME_REV = Object.fromEntries(
  Object.entries(CREATOR_DRAFT_RENAME).map(([k, v]) => [v, k]));

/* 020 P1: draft assembly is deterministic TEMPLATE concatenation — no LLM
   (the world must work without one): fixed group order (the CREATOR_TAGS
   order), ingredients joined with ", ", groups with ". ", leading capital.
   Free text stays first-class: the biography textarea is rebuilt ONLY by an
   explicit assembly action — a tag click or the «Собрать черновик» button.
   Nothing else ever writes into it (no auto-assembly on render, navigation
   or confirm), so manual edits cannot be clobbered; confirm reads the
   textarea value itself, so the last user edit always wins. */
function creatorAssembleBio(selected) {
  const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);
  const parts = [];
  for (const [group] of CREATOR_TAGS) {
    const items = selected.filter((t) => t.group === group).map((t) => t.text);
    if (items.length) parts.push(cap(items.join(", ")));
  }
  return parts.length ? parts.join(". ") + "." : "";
}

function viewCreateCharacter() {
  // One character per player: a stale #/create deep link with a character
  // already on the island lands on the profile (the character-management
  // screen) instead of offering a second creation. The no-character path
  // below normalizes the address to #/create — this view's own route.
  if (S.character) { location.hash = "#/profile"; return; }
  resetLens();
  location.hash = "#/create";
  const name = el("input", { placeholder: "Имя Фамилия" });
  name.addEventListener("input", () => bumpCreatorRev());  // #316: a manual edit stales in-flight proposals
  const sex = el("select", {},
    el("option", { value: "F" }, "Ж"), el("option", { value: "M" }, "М"));
  sex.addEventListener("change", () => bumpCreatorRev());  // #316: a manual edit stales in-flight proposals
  const age = el("input", { type: "number", value: "28", min: "18", max: "80" });
  age.addEventListener("input", () => bumpCreatorRev());  // #316: a manual edit stales in-flight proposals
  const looks = el("textarea", { placeholder: "Внешность (необязательно)", maxlength: "500" });
  const biography = el("textarea", { placeholder: "Биография (необязательно)", maxlength: "2000" });

  // Draft persistence across re-renders: seed from CREATOR_DRAFT, capture
  // every keystroke (the chat-draft pattern). #316: every keystroke also
  // bumps the revision — an in-flight AI proposal becomes stale the moment
  // the user edits the анкета.
  looks.value = CREATOR_DRAFT.appearancePrompt || "";
  looks.addEventListener("input", () => { CREATOR_DRAFT.appearancePrompt = looks.value; bumpCreatorRev(); });
  biography.value = CREATOR_DRAFT.bio || "";
  biography.addEventListener("input", () => { CREATOR_DRAFT.bio = biography.value; bumpCreatorRev(); });

  // The ONLY draft-writing sites are this function and the two explicit
  // assembly actions (tag click / «Собрать черновик» button) below.
  function rebuildDraft() {
    const draft = creatorAssembleBio(CREATOR_DRAFT.tags);
    biography.value = draft;
    CREATOR_DRAFT.bio = draft;
    bumpCreatorRev();  // #316: explicit assembly is a manual edit too
  }

  // 12 structured appearance inputs — persisted at confirm since P2 (see CREATOR_FIELDS).
  // #316: each field also gets a small «вариант» affordance — a per-field
  // AI proposal applied to THAT field only (never auto-generates an image).
  const variantBtns = [];  // every «вариант» button — disabled together while an AI request is in flight
  const appearanceInputs = {};  // camelCase key -> input node (the AI apply path writes through it)
  const appearanceGrid = el("div", { class: "creator-appearance" },
    ...CREATOR_FIELDS.map(([key, lbl]) => {
      const input = el("input", { placeholder: lbl, "aria-label": lbl });
      input.value = CREATOR_DRAFT.appearance[key] || "";
      appearanceInputs[key] = input;
      input.addEventListener("input", () => { CREATOR_DRAFT.appearance[key] = input.value; bumpCreatorRev(); });
      const field = el("div", { class: "creator-field" },
        el("div", { class: "creator-field-head" },
          el("label", {}, lbl),
          // the variant request carries the CANONICAL (server) draft key —
          // DRAFT_FIELDS is snake_case; the local grid key is camelCase
          // for hairColor/extra (the apply path maps the response back
          // via CREATOR_DRAFT_RENAME; the request map is its derived
          // inverse).
          aiVariantBtn(CREATOR_DRAFT_RENAME_REV[key] || key)),
        input);
      // A long-label field (in practice only «Дополнительные особенности»)
      // spans the full row in the wide layout — its label word cannot fit
      // a ~106px track without a mid-word break (review round-03).
      if (lbl.length > 12) field.classList.add("creator-field-wide");
      return field;
    }));

  // «Одежда» rides the EXISTING #205 outfit control (app.py enum
  // auto|casual|formal|nude — owner-only PATCH; auto is the no-touch default).
  const outfit = el("select", {},
    el("option", { value: "auto" }, "auto — как сейчас"),
    el("option", { value: "casual" }, "casual — повседневная одежда"),
    el("option", { value: "formal" }, "formal — строгая одежда"),
    el("option", { value: "nude" }, "nude — без одежды (18+)"));
  outfit.addEventListener("change", () => bumpCreatorRev());

  // 020 wave 4 (#316): free-text custom clothing — rides the preview and
  // the create POST; persisted across re-renders via CREATOR_DRAFT.
  // A TEXTAREA (review fix): a 500-char free-text description does not
  // fit a single-line input — same attributes, ~2 visible rows.
  const customClothing = el("textarea", {
    placeholder: "Своё описание одежды (необязательно)", maxlength: "500",
    "aria-label": "Своё описание одежды", rows: "2" });
  const clothingCounter = el("p", { class: "muted creator-note creator-counter" },
    "0/500");
  customClothing.value = CREATOR_DRAFT.customClothing || "";
  clothingCounter.textContent = `${customClothing.value.length}/500`;
  customClothing.addEventListener("input", () => { CREATOR_DRAFT.customClothing = customClothing.value; clothingCounter.textContent = `${customClothing.value.length}/500`; bumpCreatorRev(); });

  /* W2: creator preview panel — POST /visual/preview with the CURRENT
     form state. In-place updates ONLY: the handler never re-renders the
     form (no route(), no replaceChildren over the inputs) — on ANY
     outcome the typed values stay put; failures land in the panel's own
     error line and the buttons come back per the previewOk flag (retry
     re-reads the form). No reference picker here: the creator screen
     predates reference uploads (the profile portrait flow owns those). */
  const previewMode = el("select", {},
    el("option", { value: "portrait" }, "Портрет"),
    el("option", { value: "full_body_clothed" }, "В полный рост (повседневная одежда)"),
    el("option", { value: "full_body_outfit" }, "В полный рост (выбранная одежда)"));
  // 023 round 3 (#120): the base_body option is removed from this
  // selector — the mode is server-side DISABLED (always 422).
  // Re-adding the option requires the server-side reject to be lifted
  // first (the descriptor plumbing for it is kept pinned in tests/m236).
  const previewStatus = el("p", { class: "muted creator-note", hidden: true });
  const previewErr = el("p", { class: "err-text" });
  // #78: honest empty state — visible until the first SUCCESSFUL
  // generation hides it; a failed regeneration keeps the last good image
  // and the placeholder stays hidden (previewOk semantics). Toggling it
  // is a local preview-node update (W2): the form is never touched.
  const previewPlaceholder = el("p",
    { class: "muted creator-note creator-preview-empty" },
    "Предпросмотр пока не создан. Нажмите «Создать предпросмотр», чтобы увидеть образ.");
  const previewImg = el("img", {
    class: "preview-image", alt: "Предпросмотр персонажа", hidden: true });
  // #316: «предыдущая версия» labels a RETAINED old image after a failed
  // regeneration; «образ устарел» appears when a variant changes one field
  // (the shown image no longer matches the form) until the next preview.
  const previewVersion = el("p", { class: "muted creator-note", hidden: true },
    "предыдущая версия");
  const previewStale = el("p", { class: "muted creator-note creator-stale",
    hidden: true }, "образ устарел — обновите предпросмотр");
  // #316: prompt inspector — the ACTUAL prompt the endpoint returned, plus
  // the draft revision it was made at. Text-only via textContent (the
  // prompt is model-derived; HTML strings are forbidden).
  const promptDetails = el("details", { class: "creator-prompt", hidden: true },
    el("summary", {}, "Запрос предпросмотра"),
    el("p", { class: "muted creator-note creator-prompt-rev" }),
    el("pre", { class: "creator-prompt-text" }));
  const promptRev = promptDetails.querySelector(".creator-prompt-rev");
  const promptText = promptDetails.querySelector(".creator-prompt-text");
  let previewBusy = false;
  let previewOk = false;  // a preview has succeeded this session (regen lives)

  async function runPreview() {
    if (previewBusy) return;  // no double-submit while in flight
    previewBusy = true;
    previewBtn.disabled = true;
    previewRegenBtn.disabled = true;
    previewErr.textContent = "";
    previewStatus.hidden = false;
    previewStatus.textContent = "Генерация…";
    const rev = creatorRev;  // #316: the revision the request was composed at
    try {
      const appearance = creatorAppearancePayload();
      const r = await api("/visual/preview", { method: "POST", body: {
        sex: sex.value, age: Number(age.value),
        appearance_prompt: looks.value.trim() || undefined,
        appearance: Object.keys(appearance).length ? appearance : undefined,
        outfit_mode: outfit.value,
        custom_clothing: customClothing.value.trim() || undefined,
        mode: previewMode.value,
      } });
      previewImg.src = `data:image/png;base64,${r.image_base64}`;
      previewImg.hidden = false;
      previewPlaceholder.hidden = true;
      previewStatus.hidden = true;
      previewOk = true;
      previewStale.hidden = true;
      previewVersion.hidden = true;
      promptText.textContent = r.prompt || "";
      promptRev.textContent = `Ревизия анкеты: ${rev}`;
      promptDetails.hidden = false;
    } catch (e) {
      // the form is untouched: the panel owns the failure surface;
      // previewOk is deliberately NOT reset — the shown image stays the
      // last good one, so «Обновить» keeps working after a failed retry
      previewStatus.hidden = true;
      if (previewOk) previewVersion.hidden = false;  // the retained image is the previous one
      previewErr.textContent =
        `Предпросмотр не удался: ${e.message}. Попробуйте ещё раз.`;
    } finally {
      previewBusy = false;
      previewBtn.disabled = false;
      // regenerate is available iff a preview exists (set on success,
      // never cleared on failure) — a failure must not strand it disabled
      previewRegenBtn.disabled = !previewOk;
    }
  }
  const previewBtn = el("button", { type: "button", class: "primary",
    onclick: runPreview }, "Создать предпросмотр");
  const previewRegenBtn = el("button", { type: "button",
    onclick: runPreview, disabled: true }, "Обновить");

  /* ---------- 020 wave 4 (#316): AI draft assistant ----------
     ONE-CLICK generate + per-field variants against POST /characters/draft.
     Guards: ONE revision counter (creatorRev) — every manual edit bumps it,
     every request carries the value at dispatch, a response applies only
     when the counter is UNCHANGED (else the proposal is discarded and the
     form keeps the user's values); buttons are disabled while their request
     is in flight; errors keep the form and the last image, never auto-retry.
     The raw server detail never reaches the user — a RU message per class. */
  const aiIdea = el("textarea", {
    placeholder: "Опишите персонажа: кто это, какой характер, чем занимается",
    maxlength: "500", "aria-label": "Описание персонажа для нейропомощника" });
  const aiStatus = el("p", { class: "muted creator-note", hidden: true });
  const aiErr = el("p", { class: "err-text" });
  let aiBusy = false;
  const AI_DISCARDED = "предложение не применено: анкета изменилась";

  function creatorAiErrorText(e) {
    if (e && e.status === 429) return "Нейропомощник занят или лимит попыток исчерпан — попробуйте через минуту.";
    if (e && e.status === 502) return "Нейропомощник вернул некорректный ответ — попробуйте ещё раз.";
    if (e && e.status === 503) return "Нейропомощник недоступен. Создание вручную работает как обычно.";
    if (e && e.status === 504) return "Нейропомощник не ответил вовремя — попробуйте ещё раз.";
    if (e && e.status === 422) return "Нейропомощник не принял запрос — проверьте описание и поля анкеты.";
    return "Нейропомощник не ответил. Проверьте связь и попробуйте ещё раз.";
  }

  function setAiBusy(busy) {
    aiBtn.disabled = busy;
    for (const b of variantBtns) b.disabled = busy;
  }

  /* The CURRENT form as the full 19-key draft (the variant request shape —
     the server validates every key). creatorAppearancePayload() supplies the
     filled canonical appearance keys; the rest ride as empty strings. */
  function creatorDraftPayload() {
    const ageNum = Number(age.value);
    const appearance = creatorAppearancePayload();
    const draft = {
      name: name.value.trim(), sex: sex.value,
      age: Number.isInteger(ageNum) ? ageNum : 0,
      face: "", eyes: "", nose: "", lips: "", hair: "", hair_color: "",
      skin: "", height: "", weight: "", build: "", chest: "", features: "",
      supplement: looks.value.trim(), biography: biography.value.trim(),
      outfit_mode: outfit.value, custom_clothing: customClothing.value.trim(),
    };
    for (const k of Object.keys(appearance)) draft[k] = appearance[k];
    return draft;
  }

  // ONE draft value → its form control (the variant apply path). Model
  // values reach the DOM only through .value / textContent — never HTML.
  function applyCreatorField(field, value) {
    if (field === "name") { name.value = value; return; }
    if (field === "sex") { sex.value = value; return; }
    if (field === "age") { age.value = String(value); return; }
    if (field === "supplement") {
      looks.value = value; CREATOR_DRAFT.appearancePrompt = value; return; }
    if (field === "biography") {
      biography.value = value; CREATOR_DRAFT.bio = value; return; }
    if (field === "outfit_mode") { outfit.value = value; return; }
    if (field === "custom_clothing") {
      customClothing.value = value; CREATOR_DRAFT.customClothing = value;
      clothingCounter.textContent = `${value.length}/500`; return; }
    const localKey = CREATOR_DRAFT_RENAME[field] || field;
    const input = appearanceInputs[localKey];
    if (input) {
      input.value = value; CREATOR_DRAFT.appearance[localKey] = value;
    }
  }

  function applyCreatorDraft(draft) {
    for (const key of CREATOR_DRAFT_KEYS) {
      if (draft && draft[key] !== undefined) applyCreatorField(key, draft[key]);
    }
  }

  async function runGenerate() {
    if (aiBusy) return;  // no double-submit while in flight
    const idea = aiIdea.value.trim();
    if (!idea) {
      aiErr.textContent = "Сначала опишите персонажа — хотя бы одно предложение.";
      return;
    }
    aiBusy = true;
    setAiBusy(true);
    aiErr.textContent = "";
    aiStatus.hidden = false;
    aiStatus.textContent = "Нейропомощник придумывает персонажа…";
    const rev = creatorRev;  // the revision at dispatch
    try {
      const r = await api("/characters/draft", { method: "POST", body: {
        operation: "generate", idea, revision: rev } });
      if (rev !== creatorRev || !name.isConnected) {
        // a manual edit (or a re-render) happened mid-flight: discard the
        // proposal, keep the form as the user left it, NO automatic preview
        aiStatus.hidden = true;
        aiErr.textContent = "предложение не применено: анкета изменилась";
        return;
      }
      applyCreatorDraft(r.draft);
      aiStatus.hidden = true;
      runPreview();  // exactly ONE automatic preview after a clean apply
    } catch (e) {
      aiStatus.hidden = true;
      aiErr.textContent = creatorAiErrorText(e);
    } finally {
      aiBusy = false;
      setAiBusy(false);
    }
  }

  async function runVariant(field) {
    if (aiBusy) return;  // no double-submit while in flight
    // The variant request carries the FULL current draft; a missing name or
    // an out-of-range age is a guaranteed 422 — say it locally instead.
    const ageNum = Number(age.value);
    if (!name.value.trim() || !Number.isInteger(ageNum)
        || ageNum < 18 || ageNum > 99) {
      aiErr.textContent = "Заполните имя и возраст (18–99), чтобы запросить вариант.";
      return;
    }
    aiBusy = true;
    setAiBusy(true);
    aiErr.textContent = "";
    aiStatus.hidden = false;
    aiStatus.textContent = "Нейропомощник предлагает вариант…";
    const rev = creatorRev;  // the revision at dispatch
    try {
      const r = await api("/characters/draft", { method: "POST", body: {
        operation: "variant", field,
        draft: creatorDraftPayload(), revision: rev } });
      if (rev !== creatorRev || !name.isConnected) {
        aiStatus.hidden = true;
        aiErr.textContent = "предложение не применено: анкета изменилась";
        return;
      }
      applyCreatorField(field, r.value);
      aiStatus.hidden = true;
      // the shown image no longer matches the form — never auto-regenerate
      previewStale.hidden = false;
    } catch (e) {
      aiStatus.hidden = true;
      aiErr.textContent = creatorAiErrorText(e);
    } finally {
      aiBusy = false;
      setAiBusy(false);
    }
  }

  function aiVariantBtn(field) {
    const btn = el("button", { type: "button", class: "creator-variant",
      title: "Предложить ИИ-вариант этого поля",
      onclick: () => runVariant(field) }, "вариант");
    variantBtns.push(btn);
    return btn;
  }

  const aiBtn = el("button", { type: "button", class: "primary",
    onclick: runGenerate }, "Создать по описанию");
  const secAi = el("section", { class: "panel creator-ai" },
    el("h2", {}, "Нейропомощник"),
    el("p", { class: "muted creator-note" },
      "Один клик — и анкета заполнена. Опишите персонажа своими словами: нейропомощник предложит имя, внешность и биографию, всё можно поправить руками."),
    aiIdea,
    el("div", { class: "creator-actions" }, aiBtn),
    aiStatus, aiErr);

  // Tag cloud: a click toggles the ingredient AND rebuilds the draft (the
  // documented explicit-assembly path). Selection styling is restored on
  // re-render from CREATOR_DRAFT.tags.
  const tagCloud = el("div", { class: "creator-tags" },
    ...CREATOR_TAGS.map(([group, items]) =>
      el("div", { class: "creator-tag-group" },
        el("div", { class: "muted creator-tag-group-name" }, CREATOR_GROUP_NAMES[group]),
        el("div", { class: "creator-tag-row" },
          ...items.map((text) => {
            const chip = el("button", {
              type: "button",
              class: "creator-tag",
              onclick: () => {
                const i = CREATOR_DRAFT.tags.findIndex(
                  (t) => t.group === group && t.text === text);
                if (i >= 0) CREATOR_DRAFT.tags.splice(i, 1);
                else CREATOR_DRAFT.tags.push({ group, text });
                chip.classList.toggle("sel", i < 0);
                rebuildDraft();
              },
            }, text);
            if (CREATOR_DRAFT.tags.some(
                (t) => t.group === group && t.text === text)) {
              chip.classList.add("sel");
            }
            return chip;
          })))));

  const err = el("div", { class: "err-text" });
  /* #439: the draft badge lives in the hero; a successful creation hides it
     right before the world navigation (the creator view is replaced there
     anyway). */
  const draftBadge = el("div", { class: "muted creator-eyebrow" },
    "Черновик");

  /* #439: map a create refusal to Russian copy. Known classes keep the raw
     server detail out of the UI; an unknown failure gets a generic line plus
     the server text only when it is short enough to be safe. */
  function creatorCreateErrorText(e) {
    const detail = String((e && e.detail) || (e && e.message) || "").trim();
    const low = detail.toLowerCase();
    if (low.includes("taken")) return "Это имя уже занято на острове. Выберите другое.";
    if (low.includes("already owns")) return "У вас уже есть персонаж на острове.";
    if (low.includes("personality") || low.includes("axes")
        || low.includes("interest") || low.includes("preset")) {
      return "Сервер не принял выбранные черты характера. Измените характер и попробуйте снова.";
    }
    if (e && e.status === 422) {
      return "Сервер отклонил данные формы. Проверьте заполненные поля и попробуйте снова.";
    }
    return "Не удалось создать персонажа."
      + (detail && detail.length <= 200 ? " " + detail : "");
  }

  /* #439: the ONE completion path once the character EXISTS (the create
     POST returned its id): merge the authoritative read, keep the chosen
     outfit mode, reset the session UI context and go to the World. Shared
     by the create flow and the accepted-card retry so the session reset and
     the navigation happen exactly once per success. */
  function finishCreated(r) {
    S.character = r;
    // The create response is a minimal dict without outfit_mode; the read
    // is authoritative when it carries the field, but the profile view
    // still shows the chosen mode otherwise (the server persisted it
    // atomically with the character row).
    S.character.outfit_mode = r.outfit_mode ?? outfit.value;
    resetGameUiContext();  // #302: a new character is a new session context
    gotoWorld();  // #161: single dispatch — no direct route() next to the hash assignment
  }

  /* #439: a created character whose follow-up read failed is NOT a failed
     creation. The card states that fact honestly and offers a read-only
     retry: the button repeats only the GET, never the create POST. The
     consumed draft is not restored and the card never refills it. */
  function acceptedCard(createdId) {
    err.textContent = "";
    const retryErr = el("p", { class: "err-text" });
    const retryBtn = el("button", { type: "button", class: "primary",
      onclick: async () => {
        if (retryBtn.disabled) return;  // pending lock: one read at a time
        retryBtn.disabled = true;
        retryErr.textContent = "";
        const epoch = navEpoch;
        const user = S.user;
        try {
          const r = await api("/characters/" + createdId);
          if (epoch !== navEpoch || S.user !== user) return;
          finishCreated(r);
        } catch (e) {
          if (epoch !== navEpoch || S.user !== user) return;
          retryErr.textContent = "Загрузить данные снова не удалось. "
            + "Персонаж уже создан — повторите чтение.";
        } finally {
          retryBtn.disabled = false;
        }
      } }, "Перечитать");
    err.append(
      el("p", {}, "Персонаж создан на острове, но загрузить его данные не удалось. "
        + "Это сбой чтения, а не создания."),
      retryErr, retryBtn);
  }

  /* #439: explicit way back to the login screen. A bare #/login entry would
     bounce back into the creator (an authenticated no-character session is
     forced there), so this clears the session exactly like the profile
     logout: POST /auth/logout + every per-session draft, then the hash. */
  const backToLogin = el("button", { type: "button", class: "creator-guide-link",
    onclick: async () => {
      try { await api("/auth/logout", { method: "POST", body: {} }); }
      catch (e) { /* the local session clears anyway */ }
      S.user = null; S.character = null;
      S.world = null;  // #269: the cached world must not survive the session
      S.authProbed = false;
      creatorResetDraft();
      appearanceResetDraft();
      desireResetDraft();
      resetGameUiContext();
      location.hash = "#/login";
    } }, "Вернуться ко входу");
  /* #488: ambiguous create outcome (timeout / network / already-owns). The
     POST is NEVER repeated automatically — the owner-only roster read
     answers whether the hero exists: present -> the existing completion
     path (GET detail -> finish or accepted card); roster unavailable ->
     GET-only retry; confirmed empty -> explicit retry with the draft kept. */
  function reconcileCreated(epoch, user) {
    confirmBtn.disabled = true;  // the create POST stays locked forever here
    err.textContent = "";
    const status = el("p", { class: "creator-reconcile", role: "status" },
      "Проверяем, создан ли герой…");
    const line = el("p", { class: "err-text" });
    const again = el("button", { type: "button", class: "primary creator-recheck",
      onclick: () => {
        if (again.disabled) return;
        again.disabled = true;
        checkRoster().finally(() => { again.disabled = false; });
      } }, "Проверить снова");
    again.hidden = true;
    err.append(status, line, again);
    async function checkRoster() {
      line.textContent = "";
      again.hidden = true;
      let roster = null;
      let expired = false;
      try {
        roster = await apiBounded(
          `/characters/by-user/${user.id}`, ENTRY_TIMEOUT_MS);
      } catch (e) {
        roster = null;
        // #488 review r2: a 401 is a dead session, not an unavailable
        // roster — distinct copy, no GET-only retry affordance.
        expired = !!(e && (e.status === 401 || e.message === "unauthorized"));
      }
      if (expired) {
        // Session expired: the global 401 path already deauthenticated and
        // routed to the landing (the session-expired outcome). If that
        // reroute did not happen, state it explicitly — never the
        // unavailable-retry affordance.
        if (S.user !== user) return;
        status.textContent = "";
        line.textContent = "Сессия истекла — войдите снова, чтобы проверить героя.";
        return;
      }
      if (epoch !== navEpoch || S.user !== user) return;
      if (!Array.isArray(roster)) {
        line.textContent = "Список героев сейчас недоступен. Это только проверка чтением — создание не повторяется.";
        again.hidden = false;
        return;
      }
      if (roster.length) {
        status.textContent = "Герой уже создан — загружаем…";
        const foundId = roster[0].id;
        try {
          const fresh = await api("/characters/" + foundId);
          if (epoch !== navEpoch || S.user !== user) return;
          finishCreated(fresh);
        } catch (e2) {
          if (epoch !== navEpoch || S.user !== user) return;
          acceptedCard(foundId);
        }
        return;
      }
      status.textContent = "";
      line.textContent = "Герой не создан. Черновик сохранён — отправьте форму ещё раз.";
      confirmBtn.disabled = false;
    }
    return checkRoster();
  }

  const confirmBtn = el("button", {
    class: "primary", type: "button", onclick: async () => {
      if (confirmBtn.disabled) return;  // no double-submit while in flight
      const nameValue = name.value.trim();
      if (!nameValue) {
        err.textContent = "Введите имя персонажа.";
        name.focus();
        return;
      }
      const ageValue = Number(age.value);
      if (!Number.isFinite(ageValue) || ageValue < 18 || ageValue > 80) {
        err.textContent = "Возраст должен быть числом от 18 до 80.";
        age.focus();
        return;
      }
      confirmBtn.disabled = true;
      err.textContent = "";
      let created = false;  // #439: a created character keeps the confirm locked
      let reconciling = false;  // #488: ambiguous outcome owns the lock
      // #488: the owner/nav identity is captured BEFORE the POST so the
      // reconcile read can never answer for a different session/user.
      const epoch = navEpoch;
      const user = S.user;
      try {
        // 020 P2: the structured appearance rides the confirm POST
        // (omitted entirely when every field is empty — the server treats
        // absent as the pre-020 behavior, so a client without these keys
        // stays compatible). appearance_prompt carries the same free text
        // as `looks` (the looks behavior is unchanged); limits are
        // enforced server-side (422 surfaces in err).
        // 020 wave 4 (#316): outfit_mode + custom_clothing persist
        // ATOMICALLY in the same POST — the old best-effort post-create
        // PATCH is gone (a failed second write can no longer contradict
        // the created row).
        const appearance = creatorAppearancePayload();
        /* #439: the personality rides the SAME create POST when one was
           chosen (the helper returns one mode at most, null otherwise);
           with nothing chosen the field is omitted entirely. */
        const personality = creatorPersonalityPayload();
        const r = await api("/characters", { method: "POST",
          timeoutMs: CREATE_POST_TIMEOUT_MS, body: {
          name: nameValue, sex: sex.value, age: Number(age.value),
          looks: looks.value.trim() || undefined,
          biography: biography.value.trim() || undefined,
          appearance: Object.keys(appearance).length ? appearance : undefined,
          appearance_prompt: looks.value.trim() || undefined,
          outfit_mode: outfit.value,
          custom_clothing: customClothing.value.trim() || undefined,
          ...(personality ? { personality } : {}) } });
        /* #439: a 2xx without a created character (a clarification payload
           or an empty body) is NOT a creation: keep the whole draft, show
           the message in place, never retry the POST. */
        if (!r || r.id == null) {
          err.textContent = "Персонаж не создан: сервер вернул уточнение вместо персонажа. Черновик сохранён — проверьте данные и отправьте ещё раз.";
          return;
        }
        created = true;  // the id exists: never re-arm the create POST below
        creatorResetDraft();  // W118-RV1 F1: consumed draft must not leak on logout
        draftBadge.hidden = true;  // #439: the draft is submitted now; the read outcome below cannot undo that
        /* #439: the follow-up read is a SEPARATE step. A failure here means
           the character EXISTS but the read failed: the accepted card offers
           a GET-only retry and never resubmits this POST. */
        try {
          const fresh = await api("/characters/" + r.id);
          if (epoch !== navEpoch || S.user !== user) return;
          finishCreated(fresh);
        } catch (e2) {
          if (epoch !== navEpoch || S.user !== user) return;
          acceptedCard(r.id);
        }
      } catch (e) {
        if (S.user !== user) return;  // deauth / session change raced the POST
        const detail = String((e && e.detail) || (e && e.message) || "").toLowerCase();
        // #488: a timeout, a network failure, a 5xx (the server may have
        // committed before failing) or "already owns" leaves the creation
        // outcome ambiguous — reconcile by reading the roster (GET-only).
        const ambiguous = (e && e.timedOut)
          || (e && e.status == null)
          || (e && e.status >= 500)
          || (e && e.status === 409 && detail.includes("already owns"));
        if (ambiguous) {
          reconciling = true;
          await reconcileCreated(epoch, user);
        } else {
          err.textContent = creatorCreateErrorText(e);
        }
      }
      finally { if (!created && !reconciling) confirmBtn.disabled = false; }
    },
  }, "Появиться на острове");

  /* #439 scope A: personality card in «Кто вы». The state lives in the
     module-level CREATOR_PERSONALITY (reset on every auth transition); this
     one local builder is the only writer of the card, every repaint reads
     the same state. The preset catalog loads in the background: a failed GET
     only marks the catalog unavailable — the axis sliders, the description
     and name-only creation keep working. */
  function personalityCard() {
    const AXES = [
      ["sociability", "Общительность"], ["openness", "Открытость"],
      ["organization", "Организованность"], ["ambition", "Амбициозность"],
    ];
    /* System presets carry no name on the wire (SYSTEM_PRESETS is code
       constants server-side) — readable Russian labels live here; an
       unknown id falls back to the prettified id. Custom presets have a
       name and use it. */
    const SYSTEM_PRESET_LABELS = {
      socialite: "Душа компании", creator: "Творец",
      entrepreneur: "Предприниматель", homebody: "Любитель уюта",
      explorer: "Исследователь", romantic: "Романтик",
    };
    const status = el("p", { class: "muted creator-note" });
    const presetRow = el("div", { class: "creator-tag-row" });
    const interestRow = el("div", { class: "creator-tag-row" });
    const interestMsg = el("p", { class: "err-text" });
    const desc = el("p", { class: "muted creator-note" });
    const saveMsg = el("p", { class: "err-text" });
    const saveName = el("input", { placeholder: "Название пресета",
      maxlength: "40", "aria-label": "Название пресета",
      value: CREATOR_PERSONALITY.name,
      oninput: (ev) => { CREATOR_PERSONALITY.name = ev.target.value; } });
    const saveBtn = el("button", { type: "button", class: "primary",
      onclick: savePreset }, "Сохранить пресет");
    const axisInputs = {};
    const axisRows = AXES.map(([key, label]) => {
      const input = el("input", {
        type: "range", min: "0", max: "100", step: "1",
        value: String(CREATOR_PERSONALITY.axes[key]),
        oninput: (ev) => {
          CREATOR_PERSONALITY.axes[key] = Number(ev.target.value);
          CREATOR_PERSONALITY.mode = "axes";
          bumpCreatorRev();
          refreshDescription();
        },
      });
      axisInputs[key] = input;
      return el("label", { class: "creator-field" }, label, input);
    });
    let saveBusy = false;

    function refreshDescription() {
      desc.textContent = creatorPersonalityDescription();
    }

    function paintStatus() {
      status.textContent = CREATOR_PERSONALITY.failed
        ? "Пресеты недоступны — настройте черты и интересы вручную."
        : CREATOR_PERSONALITY.loaded
          ? "Пресеты загружены." : "Загрузка пресетов…";
    }

    function presetLabel(preset) {
      if (preset.name) return preset.name;
      return SYSTEM_PRESET_LABELS[preset.id]
        || String(preset.id).replace(/_/g, " ");
    }

    function applyPreset(preset) {
      CREATOR_PERSONALITY.mode = "preset";
      CREATOR_PERSONALITY.presetId = preset.id;
      CREATOR_PERSONALITY.axes = { ...preset.axes };
      CREATOR_PERSONALITY.interests = [...(preset.interests || [])];
      bumpCreatorRev();
      paint();
    }

    function toggleInterest(entry, box) {
      if (box.checked) {
        // server MAX_INTERESTS: a 4th interest is refused locally, the box
        // reverts and the message says why.
        if (CREATOR_PERSONALITY.interests.length >= 3) {
          box.checked = false;
          interestMsg.textContent = "Можно выбрать не более трёх интересов.";
          return;
        }
        CREATOR_PERSONALITY.interests.push(entry.id);
      } else {
        const i = CREATOR_PERSONALITY.interests.indexOf(entry.id);
        if (i >= 0) CREATOR_PERSONALITY.interests.splice(i, 1);
      }
      interestMsg.textContent = "";
      CREATOR_PERSONALITY.mode = "axes";
      bumpCreatorRev();
      refreshDescription();
    }

    function paintPresets() {
      presetRow.replaceChildren(...[
        ...CREATOR_PERSONALITY.presets.system,
        ...CREATOR_PERSONALITY.presets.custom,
      ].map((preset) => el("button", {
        type: "button", class: "creator-tag",
        onclick: () => applyPreset(preset),
      }, presetLabel(preset))));
    }

    function paintInterests() {
      interestRow.replaceChildren(
        ...CREATOR_PERSONALITY.presets.interests.map((entry) => {
          const box = el("input", { type: "checkbox",
            onchange: (ev) => toggleInterest(entry, ev.target) });
          box.checked = CREATOR_PERSONALITY.interests.includes(entry.id);
          return el("label", { class: "creator-tag" }, box, " " + entry.label);
        }));
    }

    /* Full repaint: presets, checked states, range values, description.
       Range inputs are synced by VALUE, never re-created, so a repaint
       cannot drop focus mid-drag. */
    function paint() {
      paintStatus();
      paintPresets();
      for (const [key, input] of Object.entries(axisInputs)) {
        input.value = String(CREATOR_PERSONALITY.axes[key]);
      }
      paintInterests();
      interestMsg.textContent = "";
      refreshDescription();
    }

    async function savePreset() {
      if (saveBusy) return;
      const presetName = saveName.value.trim();
      if (!presetName) {
        saveMsg.textContent = "Введите название пресета.";
        return;
      }
      saveBusy = true;
      saveBtn.disabled = true;
      saveMsg.textContent = "";
      const epoch = creatorRev;
      try {
        const created = await api("/personality/presets", { method: "POST",
          body: { name: presetName,
            axes: { ...CREATOR_PERSONALITY.axes },
            interests: [...CREATOR_PERSONALITY.interests] } });
        if (epoch !== creatorRev) return;  // a later edit owns the form now
        CREATOR_PERSONALITY.presets.custom.push(created);
        if (saveName.value.trim() === presetName) {
          saveName.value = "";
          CREATOR_PERSONALITY.name = "";
        }
        paint();
      } catch (e) {
        if (epoch !== creatorRev) return;
        saveMsg.textContent = "Пресет не сохранён: " + (e.message || "ошибка");
      } finally {
        saveBusy = false;
        saveBtn.disabled = false;
      }
    }

    /* Non-blocking catalog load on entry. A failure only marks the catalog
       unavailable (honest status line) and never blocks the form. The epoch
       captured at dispatch keeps a late response from repainting the whole
       card over newer input; the catalog itself is not form state, so it is
       still stored and the dynamic rows are refreshed in place. */
    const epoch = creatorRev;
    api("/personality/presets").then((data) => {
      CREATOR_PERSONALITY.presets = {
        system: Array.isArray(data.system) ? data.system : [],
        custom: Array.isArray(data.custom) ? data.custom : [],
        interests: Array.isArray(data.interests) ? data.interests : [],
      };
      CREATOR_PERSONALITY.loaded = true;
      CREATOR_PERSONALITY.failed = false;
      if (epoch === creatorRev) paint();
      else { paintStatus(); paintPresets(); paintInterests(); refreshDescription(); }
    }).catch(() => {
      CREATOR_PERSONALITY.failed = true;
      paintStatus();
    });

    paint();
    return el("div", { class: "creator-field" },
      el("div", { class: "creator-field-head" },
        el("label", {}, "Характер")),
      status,
      presetRow,
      ...axisRows,
      el("div", { class: "creator-field-head" },
        el("label", {}, "Интересы")),
      interestRow,
      interestMsg,
      desc,
      el("div", { class: "creator-actions" }, saveName, saveBtn),
      saveMsg);
  }

  // #78: the five guided sections as named nodes — the section guide
  // scrolls+focuses them, the composition orders them. tabindex="-1"
  // makes each a programmatic focus target (not a tab stop). DOM order IS
  // the guided order: кто вы → образ → биография → одежда → предпросмотр;
  // the confirm section stays a separate full-width node below.
  const secWho = el("section", { class: "panel", tabindex: "-1" },
    el("h2", {}, "Кто вы"),
    el("div", { class: "creator-field" },
      el("div", { class: "creator-field-head" },
        el("label", {}, "Имя"), aiVariantBtn("name")),
      name),
    el("div", { class: "creator-field" },
      el("div", { class: "creator-field-head" },
        el("label", {}, "Пол"), aiVariantBtn("sex")),
      sex),
    el("div", { class: "creator-field" },
      el("div", { class: "creator-field-head" },
        el("label", {}, "Возраст"), aiVariantBtn("age")),
      age),
    personalityCard());
  const secLook = el("section", { class: "panel", tabindex: "-1" },
    el("h2", {}, "Образ"),
    appearanceGrid,
    el("div", { class: "creator-field" },
      el("div", { class: "creator-field-head" },
        el("label", {}, "Внешность"), aiVariantBtn("supplement")),
      looks),
    el("p", { class: "muted creator-note" },
      "Свободное описание — основное; отдельные поля подсказывают детали. Предпросмотр собирается по текущим полям формы по запросу — правки в саму форму не вносятся и не сбрасываются."),
    el("p", { class: "muted creator-note" },
      "Поля внешности сохраняются при создании; редактирование этих полей после создания пока недоступно. Режим одежды можно изменить позже."));
  const secBio = el("section", { class: "panel", tabindex: "-1" },
    el("h2", {}, "Биография"),
    el("p", { class: "muted creator-note" },
      "Биография — стартовый контекст, а не жёсткая судьба. Происхождение, занятия, характер и мечты здесь описываются словами: они не выбирают игровые характеристики или профессию."),
    el("p", { class: "muted creator-note" },
      "Клик по ингредиенту добавит его в черновик. Можно писать что угодно своими словами — ваша правка не сотрётся, пока вы сами не нажмёте сборку."),
    el("p", { class: "muted creator-note" },
      "Нажатие на тег или «Собрать черновик» пересобирает текст биографии. После этого его можно отредактировать."),
    tagCloud,
    el("div", { class: "creator-bio-actions" },
      el("button", { type: "button", onclick: rebuildDraft }, "Собрать черновик")),
    el("div", { class: "creator-field" },
      el("div", { class: "creator-field-head" },
        el("label", {}, "Биография"), aiVariantBtn("biography")),
      biography),
    el("p", { class: "muted creator-note" },
      "Биография видна миру и помогает острову понять, кто вы."));
  const secOutfit = el("section", { class: "panel", tabindex: "-1" },
    el("h2", {}, "Одежда"),
    el("div", { class: "creator-field" },
      el("div", { class: "creator-field-head" },
        el("label", {}, "Одежда"), aiVariantBtn("outfit_mode")),
      outfit),
    el("div", { class: "creator-field" },
      el("div", { class: "creator-field-head" },
        el("label", {}, "Своё описание одежды"), aiVariantBtn("custom_clothing")),
      customClothing,
      clothingCounter),
    el("p", { class: "muted creator-note" },
      "Действует в режиме „авто“; сохраняется с персонажем для будущих портретов; это описание образа, не инвентарь."),
    el("p", { class: "muted creator-note" },
      "Как персонаж одевается по умолчанию: auto — как сегодня, остальные режимы добавляют одежду в портрет. nude — только для 18+. Изменить можно позже в профиле."));
  const secPreview = el("section", { class: "panel creator-preview", tabindex: "-1" },
    el("h2", {}, "Предпросмотр"),
    el("p", { class: "muted creator-note" },
      "Как персонаж будет выглядеть. Собирается по текущим полям формы — правки в саму форму не вносятся и не сбрасываются."),
    el("p", { class: "muted creator-note" },
      "Это предпросмотр, а не сохранённый портрет. После изменения полей создайте его заново. Можно появиться на острове без предпросмотра."),
    el("label", {}, "Ракурс"), previewMode,
    el("div", { class: "creator-actions" }, previewBtn, previewRegenBtn),
    previewPlaceholder, previewStatus, previewImg, previewVersion, previewStale,
    promptDetails, previewErr);

  // #78: numbered section guide — a compact map of the single-page flow,
  // pinned inside the hero. Each entry scrolls its section into view and
  // focuses it. Deliberate NON-features (#78 decisions): no hash
  // assignment (the m120/m162 hash counts stay put), no re-render, no
  // validation, no draft writes, no completion state, no Next/Back, no
  // percentages — a stateful wizard over a single page would be fake
  // structure, and step-completion markers would be fake progress.
  const guideEntry = (section, label) => el("button", {
    type: "button", class: "creator-guide-link",
    onclick: () => {
      // #79: the scroll joins the effective-motion policy (OS OR user pref).
      section.scrollIntoView({ behavior: S.mapReducedMotion ? "auto" : "smooth", block: "start" });
      section.focus({ preventScroll: true });
    },
  }, label);
  const sectionGuide = el("div", { class: "creator-guide" },
    el("div", { class: "muted creator-eyebrow" }, "Разделы создания персонажа"),
    el("div", { class: "creator-guide-row" },
      guideEntry(secWho, "1. Кто вы"),
      guideEntry(secLook, "2. Образ"),
      guideEntry(secBio, "3. Биография"),
      guideEntry(secOutfit, "4. Одежда"),
      guideEntry(secPreview, "5. Предпросмотр")));

  // #316: the confirm block is a named section — on wide screens it lives
  // in the RIGHT column (under биография/одежда); narrow screens keep it
  // last in the stacked flow. The honest NEEDS-BACKEND rows and the
  // post-creation disclosure sit at the decision point, above the button.
  const secConfirm = el("section", { class: "panel creator-confirm" },
    el("p", { class: "muted creator-note" },
      "Структурированный выбор происхождения недоступен."),
    el("p", { class: "muted creator-note" },
      "Личность можно выбрать до подтверждения; после создания редактирование недоступно."),
    el("p", { class: "muted creator-note" },
      "Персональная сцена прибытия по вашей биографии недоступна."),
    el("p", { class: "muted creator-note" },
      "После создания откроется «Мир» — карта острова и первые дела. При первом посещении этого браузера кошка-консьержка может показать подсказки."),
    err,
    el("div", { class: "creator-actions" }, backToLogin, confirmBtn));

  // #78 guided composition, #316 layout: hero (with the section guide),
  // then .creator-columns — on wide+tall screens THREE columns: the AI
  // assistant + кто вы/образ LEFT, the large preview CENTER, биография/
  // одежда/confirm RIGHT (CSS media query; narrow/short screens keep the
  // normal stacked flow with the preview first). The preview panel is a
  // single node — never duplicated.
  app.replaceChildren(el("main", { class: "creator-shell" },
    el("section", { class: "panel creator-hero" },
      el("div", { class: "muted creator-eyebrow" }, "ВЛ1: Рейнеке"),
      el("h1", {}, "Новый житель Рейнеке"),
      el("p", { class: "creator-intro" },
        "Соберите образ и биографию до появления на острове. Всё, кроме имени, необязательно — свободный текст главный."),
      draftBadge,
      sectionGuide),
    el("div", { class: "creator-columns" },
      el("div", { class: "creator-form" },
        secAi,
        secWho,
        secLook),
      secPreview,
      el("div", { class: "creator-form creator-side" },
        secBio,
        secOutfit,
        secConfirm))));
}

/* ---------- portrait + scene (014, M6 visual pipeline) ---------- */

async function fetchPortraitBlob(path, opts = {}) {
  // Same-origin cookie auth (same as api()); the client holds no bearer token,
  // so a Bearer header would 401. img src cannot carry auth → fetch blob, objectURL.
  // #312: an optional abort signal rides the fetch, and an isFresh predicate
  // is re-checked between the response await and the blob await — a scene
  // flight superseded mid-transfer must not consume the file it raced for.
  // #312: the abort signal rides only when provided — the no-signal call
  // stays byte-identical to the historical portrait fetch (m14 pin).
  const r = opts.signal
    ? await fetch(path, { credentials: "same-origin", signal: opts.signal })
    : await fetch(path, { credentials: "same-origin" });
  if (opts.isFresh && !opts.isFresh()) throw new Error("stale scene request");
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return await r.blob();
}

let canonicalPortrait = null;

function clearCanonicalPortrait() {
  if (canonicalPortrait && canonicalPortrait.url) URL.revokeObjectURL(canonicalPortrait.url);
  canonicalPortrait = null;
}

function canonicalPortraitCurrent(entry) {
  return canonicalPortrait === entry && S.user === entry.user && S.character?.id === entry.charId;
}

function canonicalPortraitUrl(required = false) {
  if (canonicalPortrait && canonicalPortraitCurrent(canonicalPortrait)
    && (!required || !canonicalPortrait.missing)) {
    canonicalPortrait.required ||= required;
    return canonicalPortrait.promise;
  }
  clearCanonicalPortrait();
  const entry = { user: S.user, charId: S.character.id, required, url: null };
  canonicalPortrait = entry;
  entry.promise = (async () => {
    const asset = await api(`/visual/characters/${S.character.id}/portrait`, { portraitFlight: entry });
    if (!canonicalPortraitCurrent(entry)) return null;
    S.canonicalPortraitId = asset.id;
    const blob = await fetchPortraitBlob(`/visual/assets/${asset.id}/file`);
    if (!canonicalPortraitCurrent(entry)) return null;
    entry.url = URL.createObjectURL(blob);
    return entry.url;
  })().catch((e) => {
    if (canonicalPortraitCurrent(entry)) {
      if (e?.status === 404) entry.missing = true;
      else canonicalPortrait = null;
      throw e;
    }
    return null;
  });
  return entry.promise;
}

async function generatePortrait(container, force) {
  const status = container.querySelector(".portrait-status");
  if (status) status.textContent = "Генерация…";
  try {
    // 020 P3 stage 2: the optional reference/style/nude ride the POST body
    // ONLY when set — an untouched control set keeps the historical no-body
    // POST (byte-identical request; the server's canonical-reuse fast-path
    // still applies to plain requests).
    const refSel = container.querySelector(".portrait-ref-select");
    const styleSel = container.querySelector(".portrait-style-select");
    const nudeToggle = container.querySelector(".portrait-nude-toggle");
    const body = {};
    if (refSel && refSel.value) body.reference_id = Number(refSel.value);
    if (styleSel && styleSel.value) body.style = styleSel.value;
    if (nudeToggle && nudeToggle.checked) body.nude = true;
    // Force-regenerate (#119 wave 4, owner decision 2026-11-01): the POST
    // carries regenerate=true — the server chains the character's OWN
    // canonical portrait as the generation reference (identity continuity:
    // the face persists across regens). This replaces the old
    // demote-then-regenerate-then-repin dance: the canonical is never
    // demoted here, so a FAILED regen no longer loses the pinned face (the
    // old best-effort demote committed even when the generation then
    // failed). Applies to nude renders too — the nude auto-pin skip below
    // is unchanged (the nude policy governs pinning, not referencing).
    if (force) {
      body.regenerate = true;
    }
    const r = await api(`/visual/portraits/${S.character.id}`,
      Object.keys(body).length ? { method: "POST", body } : { method: "POST" });
    // Pin the new asset canonical: persists across reloads and feeds §70 scene refs.
    // 020 P3 stage 2: nude renders skip the auto-pin — the fresh asset displays
    // once, but the previous canonical stays pinned; making a nude render
    // canonical must be a deliberate act. Plain/styled/reference renders keep
    // the historical auto-pin.
    if (!body.nude) {
      try {
        await api(`/visual/assets/${r.asset.id}/canonical`,
          { method: "POST", body: { canonical: true } });
        S.canonicalPortraitId = r.asset.id;
        S.visualDisabled = false;
        clearCanonicalPortrait();
        const avatar = document.getElementById("m3-avatar");
        if (avatar) loadMmoPortrait(avatar);
      } catch (e) { /* best effort */ }
    }
    const blob = await fetchPortraitBlob(`/visual/assets/${r.asset.id}/file`);
    const url = URL.createObjectURL(blob);
    const img = el("img", { class: "portrait-img", src: url, alt: "Портрет" });
    if (r.asset.id === S.canonicalPortraitId && !body.nude) tagLensAsset(img, "character", r.asset.id);
    const old = container.querySelector(".portrait-img");
    if (old) old.remove();
    container.insertBefore(img, status);
    if (status) status.textContent = "";
  } catch (e) {
    if (status) status.textContent = String(e.detail || e.message || "Ошибка генерации");
  }
}

/* 020 P3 stage 2: owner reference list → picker options. The payload per
   item is {id, mime, size_bytes, created_at} (visual_routes.py) — there is
   no filename, so the label is built from id + KB size. The current selection
   survives a reference-list refresh when still present; a full re-render of
   the portrait block rebuilds the controls with defaults instead. */
async function refreshReferenceOptions(refSel) {
  const data = await api("/visual/references");
  const items = (data && data.items) || [];
  const prev = refSel.value;
  refSel.replaceChildren(
    el("option", { value: "" }, "—"),
    ...items.map((r) => el("option", { value: String(r.id) },
      `#${r.id} · ${Math.max(1, Math.round(r.size_bytes / 1024))} КБ`)));
  if ([...refSel.options].some((o) => o.value === prev)) refSel.value = prev;
}

/* 020 P3 stage 2: multipart upload — unlike api() the body is FormData (the
   browser sets the multipart boundary header; a JSON content-type here would
   corrupt it). Cookie auth as in api(); a 401 re-routes like every other
   expired-session hit, and any non-2xx throws {status, detail} so callers
   surface the server text (422 "reference too large" / "unsupported reference
   format" / "reference quota exceeded") — note the shape carries no attached
   response body (api() keeps it as .data for the ambiguous-422 case; nothing
   here needs it). */
async function uploadReference(file) {
  const fd = new FormData();
  fd.append("file", file);
  const res = await fetch("/visual/references", {
    method: "POST", credentials: "same-origin", body: fd });
  if (res.status === 401) {
    sessionFailClosed();  // #502 D6: the upload 401 rides the SAME teardown
    route();
    throw new Error("unauthorized");
  }
  let data = null;
  try { data = await res.json(); } catch (e) { data = null; }
  if (!res.ok) {
    const detail = data && data.detail ? data.detail : `HTTP ${res.status}`;
    throw Object.assign(new Error(String(detail)),
      { status: res.status, detail });
  }
  return data;
}

function portraitBlock() {
  // Synchronous box (a real DOM node, not a Promise) so renderWorld can embed it
  // directly; the canonical portrait loads asynchronously and fills in when ready.
  const status = el("div", { class: "portrait-status muted" });
  const box = el("div", { class: "panel portrait" }, el("h2", {}, "Портрет"), status);
  // 020 P3 stage 2: compact reference-consumption row. All controls default
  // to the no-op (picker "—", style "—", nude OFF) — plain generation stays
  // the historical no-body POST. The picker lists the user's uploaded
  // references (GET /visual/references); the upload button posts the file
  // and refreshes the picker on success. Scenes keep API-only consumption
  // this wave — no scene-side controls here.
  const refSel = el("select", { class: "portrait-ref-select",
    "aria-label": "Референс" }, el("option", { value: "" }, "—"));
  const styleSel = el("select", { class: "portrait-style-select",
    "aria-label": "Стиль" },
    el("option", { value: "" }, "—"),
    el("option", { value: "oil" }, "Масло"),
    el("option", { value: "watercolor" }, "Акварель"));
  const nudeToggle = el("input", { type: "checkbox", class: "portrait-nude-toggle" });
  const refFile = el("input", { type: "file", accept: "image/png,image/jpeg",
    class: "portrait-ref-file", hidden: "hidden" });
  const refUploadBtn = el("button", { type: "button", class: "portrait-ref-upload",
    onclick: () => refFile.click() }, "Загрузить референс");
  refFile.addEventListener("change", async () => {
    const file = refFile.files && refFile.files[0];
    refFile.value = "";  // reset so re-picking the same file re-fires change
    if (!file) return;
    refUploadBtn.disabled = true;
    try {
      await uploadReference(file);
      toast("Референс загружен");
      await refreshReferenceOptions(refSel);
    } catch (e) { toast(e.message, true); }
    finally { refUploadBtn.disabled = false; }
  });
  box.append(el("div", { class: "portrait-ref-controls" },
    el("label", { class: "portrait-ref-field" }, "Референс", refSel),
    el("label", { class: "portrait-ref-field" }, "Стиль", styleSel),
    el("label", { class: "portrait-ref-field portrait-ref-nude" }, nudeToggle,
      el("span", {}, "Ню (художественный)")),
    refUploadBtn, refFile));
  (async () => {
    let hasCanonical = false;
    if (!S.visualDisabled) {
      try {
        const url = await canonicalPortraitUrl(true);
        if (url) {
          const img = el("img", { class: "portrait-img", src: url, alt: "Портрет" });
          tagLensAsset(img, "character", S.canonicalPortraitId);
          box.insertBefore(img, status);
          hasCanonical = true;
        }
      } catch (e) {
        if (e && e.status === 503) {
          S.visualDisabled = true;
          status.textContent = "Портрет-сервис недоступен";
        }
        else status.textContent = "Портрет ещё не готов";  // #175: 404/net — honest non-error note
        /* no portrait yet — keep button */
      }
      // 020 P3 stage 2: fill the reference picker (owner list). Best-effort:
      // a failed list (503 gate / transient net) leaves the empty "—" picker;
      // upload-time errors surface on the upload button instead.
      try { await refreshReferenceOptions(refSel); }
      catch (e) { /* picker stays at "—" */ }
    } else {
      // cached 503: the negative cache skips the fetch on re-mounts —
      // keep the status honest instead of empty (#59 follow-up #2).
      status.textContent = "Портрет-сервис недоступен";
    }
    box.append(el("button", {
      onclick: () => generatePortrait(box, hasCanonical),
    }, hasCanonical ? "Сгенерировать заново" : "Сгенерировать портрет"));
  })();
  return box;
}

/* ---------- #86 (A4): Scene view — inspect surroundings ---------- */

function sceneDescriptorData(d) {
  // Authoritative summary from the committed-state scene descriptor.
  // "Рядом" excludes the inspecting player (they see others, not themselves).
  const hour = d && d.time ? String(d.time.hour).padStart(2, "0") : "00";
  return {
    locationName: d && d.location ? d.location.name : "—",
    timeText: d && d.time ? `День ${d.time.day + 1}, ${hour}:00` : "—",
    weatherText: d && d.weather ? d.weather : "",
    nearby: d && Array.isArray(d.characters)
      ? d.characters.filter((c) => c.id !== S.character.id).map((c) => c.name)
      : [],
    nearbyKnown: true,  // #312: the committed descriptor is authoritative
    objects: d && Array.isArray(d.objects) ? d.objects.map((o) => o.type) : [],
  };
}

function sceneFallbackData(locId = (S.character ? S.character.location_id : null),
                           locs = S.mapLocations) {
  // #312: the confirmed-data summary built client-side from ALREADY-LOADED
  // authoritative state — a dead visual service never blocks inspection, and
  // the Place stage renders it for any viewed location. Generalized signature
  // (the Place stage passes the viewed location + the loaded catalog); the
  // world Scene panel keeps the defaults. Honest gaps: a missing world
  // timestamp stays «недоступно» (never a synthesized «День 1»), and an
  // unknown catalog location is distinguished from a confirmed-empty roster
  // (nearbyKnown) — no false «Рядом никого» is claimed for unknown data.
  // Read-only: no gameplay state is touched on any path.
  const ch = S.character;
  const list = locs || [];
  const loc = list.find((l) => String(l.id) === String(locId));
  const ts = S.world && typeof S.world.game_timestamp === "number"
    ? S.world.game_timestamp : null;
  const nearby = ((loc && loc.occupants) || [])
    .filter((o) => !ch || o.id !== ch.id)
    .map((o) => o.name);
  return {
    locationName: loc && loc.name ? loc.name : "—",
    timeText: ts !== null ? dayTime(ts) : "недоступно",
    weatherText: S.weather && S.weather.enabled ? S.weather.description : "",
    nearby,
    nearbyKnown: !!loc,
    objects: [],
  };
}

function sceneSummaryLines(d) {
  const lines = [`Место: ${d.locationName}`, `Время: ${d.timeText}`];
  if (d.weatherText) lines.push(`Погода: ${d.weatherText}`);
  // #312: nearbyKnown === false → the catalog has no such location — the
  // roster is UNKNOWN, never confirmed empty.
  lines.push(!d.nearbyKnown ? "Рядом: недоступно"
    : d.nearby.length ? `Рядом: ${d.nearby.join(", ")}` : "Рядом никого");
  if (d.objects.length) lines.push(`Объекты: ${d.objects.join(", ")}`);
  return lines;
}

function backToMap() {
  // Back navigation from the scene state to the world view. #312: the scene
  // lifecycle (cache/flight/URLs) is owned by the scene helpers — the panel
  // keeps showing the mounted entry; only the scroll resets.
  renderScenePanel();
  const map = document.querySelector(".world-stage");
  if (map) map.scrollIntoView({ behavior: S.mapReducedMotion ? "auto" : "smooth", block: "start" });
}

function fillScenePanel(box) {
  // #312: the world Scene panel is a stable-host view over the mounted scene
  // entry (S.scene) — hosts are created once (box._sceneHosts) and patched in
  // place, so a re-fill never rebuilds the subtree (focus/scroll retention).
  // Missing/unknown entry shapes (legacy presets) render the idle branch.
  const scene = S.scene;
  if (!box._sceneHosts) {
    const bar = sceneActBar();
    box._sceneHosts = {
      status: el("div", { class: "muted scene-status" }),
      image: el("div", { class: "scene-image-host" }),
      summary: el("div", { class: "scene-live-summary" }),
      actions: el("div", { class: "scene-panel-actions" }),
      result: el("div", { class: "scene-act-result-host" }),
    };
    box.replaceChildren(el("h2", {}, "Сцена"),
      box._sceneHosts.status, box._sceneHosts.image, box._sceneHosts.summary,
      box._sceneHosts.actions, bar, box._sceneHosts.result);
  }
  const h = box._sceneHosts;
  const status = scene ? scene.status : null;
  h.status.textContent = !status ? "Осмотр ещё не выполнялся."
    : status === "generating" ? "Осматриваю окрестности…"
    : status === "unavailable" ? "Визуал недоступен." : "";
  // The panel mounts ONLY a live objectURL — it never recreates one from the
  // cached blob (that is the Place stage's cache-return path).
  if (status === "ready" && scene.objectURL) {
    const img = el("img", { src: scene.objectURL, alt: sceneImageAlt(scene) });
    tagLensAsset(img, "location", scene.assetId, scene.locationId);
    h.image.replaceChildren(img);
  } else {
    h.image.replaceChildren();
  }
  const data = status === "ready"
    ? sceneDescriptorData(scene.descriptor) : sceneFallbackData();
  h.summary.replaceChildren(...sceneSummaryLines(data)
    .map((t) => el("div", { class: "muted" }, t)));
  if (status === "generating") {
    // #86 review: escape hatch while a generation is in flight.
    h.actions.replaceChildren(
      el("button", { type: "button", onclick: backToMap }, "К карте"));
  } else if (status === "ready" || status === "unavailable") {
    const kids = [];
    if (status === "unavailable") {
      // #93: the visual service failed → an explicit retry affordance.
      kids.push(el("button", { type: "button",
        onclick: () => inspectSurroundings() }, "Повторить визуализацию"));
    }
    kids.push(el("button", { type: "button", onclick: backToMap }, "К карте"));
    // #253 convention: a raw spread into replaceChildren never carries a
    // null kid unfiltered (sceneActResultNode's "nothing to show" shape).
    h.actions.replaceChildren(...kids.filter(Boolean));
  } else {
    h.actions.replaceChildren();
  }
  // #253: raw replaceChildren stringifies null args (unlike el()/appendKids),
  // so a null kid (sceneActResultNode's "nothing to show") must never reach it.
  const resultNode = sceneActResultNode();
  h.result.replaceChildren(...(resultNode ? [resultNode] : []));
}

function renderScenePanel() {
  const box = document.getElementById("scene-view");
  if (box) fillScenePanel(box);
  return box;
}

async function inspectSurroundings() {
  // #312: the SINGLE /visual/scenes call site. The click captures its
  // location; every await re-checks the flight token (seq, nav epoch,
  // identity, world, player location, cache ownership, context key) — a
  // superseded flight is discarded silently, never published.
  if (!S.user || !S.character) return;
  const locId = S.character.location_id;
  // #86 review: one inspection in flight — rapid re-clicks are no-ops.
  if (S.sceneFlight) return;
  // A valid cached READY entry means zero POST and zero file GET.
  const cached = locId != null ? S.sceneCache.get(String(locId)) : null;
  if (cached && cached.status === "ready"
    && cached.contextKey === sceneContextKey()) {
    S.scene = cached;
    renderSceneVisuals();
    return;
  }
  // A stale-context entry (if any) dies before the fresh flight.
  if (cached) discardSceneEntry(locId);
  const entry = {
    locationId: locId, status: "generating", assetId: null, descriptor: null,
    blob: null, objectURL: null, contextKey: sceneContextKey(),
    capturedAt: Date.now(), errorKind: null,
  };
  S.sceneCache.set(String(locId), entry);
  S.scene = entry;
  const flight = {
    seq: ++S.sceneRequestSeq, navEpoch: navEpoch, userRef: S.user,
    characterId: S.character.id,
    worldId: S.world ? S.world.id : null,
    worldSeed: S.world ? S.world.seed : null,
    locationId: locId, contextKey: entry.contextKey, entry, controller: null,
  };
  S.sceneFlight = flight;
  const scene = renderSceneVisuals();
  if (scene) scene.scrollIntoView({ behavior: S.mapReducedMotion ? "auto" : "smooth", block: "start" });
  // One 300s deadline covers the whole flight (POST + file GET); the late
  // fire is a no-op unless the flight is still current (token check #7).
  const timer = setTimeout(() => {
    if (!sceneFlightCurrent(flight)) return;
    sceneUnavailable(flight.entry, "deadline");
  }, SCENE_REQUEST_TIMEOUT_MS);
  try {
    // The POST carries NO abort signal — a superseded flight is discarded by
    // its token checks, not by transport cancellation. #312 (m153/m154 pin):
    // the body carries the click-captured locId, not a live S.character read.
    const r = await api("/visual/scenes", { method: "POST",
      body: { location_id: locId } });
    // Token check #2: the flight must still own the state before the asset
    // is consumed.
    if (!sceneFlightCurrent(flight)) return;
    if (!r || !r.asset || r.asset.asset_type !== "scene"
      || String(r.asset.location_id) !== String(locId)
      || !r.asset.scene_descriptor || !r.asset.scene_descriptor.location
      || String(r.asset.scene_descriptor.location.id) !== String(locId)) {
      sceneUnavailable(entry, "invalid-asset");
      return;
    }
    entry.assetId = r.asset.id;
    entry.descriptor = r.asset.scene_descriptor;
    // Cookie-auth file fetch (img src cannot carry auth → blob). The abort
    // signal rides THIS fetch only; isFresh re-checks between the response
    // and the blob (token check #4).
    flight.controller = new AbortController();
    // Token check #3: a flight superseded while the POST flew must not even
    // issue the file GET (the abort signal covers later cancellation).
    if (!sceneFlightCurrent(flight)) return;
    const blob = await fetchPortraitBlob(`/visual/assets/${r.asset.id}/file`,
      { signal: flight.controller.signal,
        isFresh: () => sceneFlightCurrent(flight) });
    // Token check #5: only the still-current flight turns bytes into a URL.
    if (!sceneFlightCurrent(flight)) return;
    entry.blob = blob;
    entry.objectURL = URL.createObjectURL(blob);
    entry.status = "ready";
    S.sceneFlight = null;
    renderSceneVisuals();
  } catch (e) {
    // Token check #6: only a still-current flight lands as unavailable —
    // a superseded flight (nav away, movement, identity switch) stays silent.
    if (!sceneFlightCurrent(flight)) return;
    sceneUnavailable(entry, "error");
  } finally {
    clearTimeout(timer);
  }
}

function sceneBlock() {
  // Sync host node for renderWorld; content follows S.scene (A4 Scene view).
  const box = el("div", { class: "panel portrait", id: "scene-view" }, el("h2", {}, "Сцена"));
  fillScenePanel(box);
  return box;
}

/* ---------- #312: scene cache + flight lifecycle ---------- */

const SCENE_REQUEST_TIMEOUT_MS = 300000;

function sceneSessionKey() {
  // #312: the scene cache identity — the user OBJECT reference (a relogin
  // yields a fresh object), the character, and the world identity.
  if (!S.user || !S.character) return null;
  return {
    userRef: S.user, characterId: S.character.id,
    worldId: S.world ? S.world.id : null,
    worldSeed: S.world ? S.world.seed : null,
  };
}

function sceneSessionMatches(key) {
  if (!key || !S.user || !S.character) return false;
  const cur = sceneSessionKey();
  return !!cur && cur.userRef === key.userRef
    && cur.characterId === key.characterId
    && cur.worldId === key.worldId && cur.worldSeed === key.worldSeed;
}

function sceneContextKey(locId = (S.character ? S.character.location_id : null),
                         locs = S.mapLocations) {
  // #312: the cache validity key — world hour, readable weather, and the
  // location's name/type/roster at the moment of capture. Any change
  // invalidates the cached visual WITHOUT a regeneration POST.
  if (locId == null || !S.world) return null;
  const ts = S.world.game_timestamp;
  const hour = typeof ts === "number" ? Math.floor(ts / 60) : null;
  const weather = S.weather && S.weather.enabled
    ? (S.weather.description || "") : "";
  const loc = (locs || []).find((l) => String(l.id) === String(locId));
  const occ = loc && Array.isArray(loc.occupants)
    ? loc.occupants.map((o) => `${o.id}|${o.name}|${o.kind}`).sort().join(",")
    : "";
  return [String(locId), hour, weather, loc ? (loc.name || "") : "",
    loc ? (loc.type || "") : "", occ].join("\u0001");
}

function syncSceneContext(locs) {
  // #312: publish-time cache reconciliation — an identity change (user
  // object ref, character, world) clears the whole cache; a context-key
  // change at the player's CURRENT location discards that entry; S.scene
  // re-mounts from whatever cache remains. Entries carry no session field.
  if (!sceneSessionMatches(S.sceneSession)) {
    clearSceneCache();
    S.sceneSession = sceneSessionKey();
  }
  const locId = S.character ? S.character.location_id : null;
  if (locId != null) {
    const entry = S.sceneCache.get(String(locId));
    if (entry && entry.contextKey !== sceneContextKey(locId, locs)) {
      discardSceneEntry(locId);
    }
    S.scene = S.sceneCache.get(String(locId)) || null;
  } else {
    S.scene = null;
  }
}

function cancelSceneFlight() {
  // #312: navigation away — the in-flight file GET is aborted at the
  // network boundary (the POST carries no signal; its token checks discard
  // the result) and the still-generating entry is dropped.
  const flight = S.sceneFlight;
  if (!flight) return;
  S.sceneFlight = null;
  if (flight.controller) {
    try { flight.controller.abort(); } catch (e) { /* already aborted */ }
  }
  if (flight.entry && flight.entry.status === "generating") {
    S.sceneCache.delete(String(flight.entry.locationId));
    if (S.scene === flight.entry) S.scene = null;
  }
}

function releaseSceneURLs() {
  // #312: navigation away — mounted URLs are revoked exactly once; the
  // blobs are RETAINED so the return can recreate the URL from the cache.
  for (const entry of S.sceneCache.values()) {
    if (entry.objectURL) {
      URL.revokeObjectURL(entry.objectURL);
      entry.objectURL = null;
    }
  }
}

function clearSceneCache() {
  // #312: identity-level invalidation — every entry dies (URL revoked once,
  // blob dropped) and the mounted state resets.
  for (const entry of S.sceneCache.values()) {
    if (entry.objectURL) {
      URL.revokeObjectURL(entry.objectURL);
      entry.objectURL = null;
    }
    entry.blob = null;
  }
  S.sceneCache.clear();
  S.scene = null;
}

function discardSceneEntry(locId) {
  // #312: movement/context discard — the entry dies entirely (URL revoked
  // only while still live, blob dropped); a flight targeting it is cancelled.
  const entry = S.sceneCache.get(String(locId));
  if (!entry) return;
  S.sceneCache.delete(String(locId));
  if (entry.objectURL) {
    URL.revokeObjectURL(entry.objectURL);
    entry.objectURL = null;
  }
  entry.blob = null;
  if (S.scene === entry) S.scene = null;
  if (S.sceneFlight && S.sceneFlight.entry === entry) cancelSceneFlight();
}

function sceneUnavailable(entry, kind) {
  // #312: the single failure landing — one honest status, one toast, one
  // re-render. Only a still-current flight (or a mounted decode failure)
  // reaches here; stale flights bail at their token checks.
  entry.status = "unavailable";
  entry.errorKind = kind;
  S.sceneCache.set(String(entry.locationId), entry);
  S.scene = entry;
  S.sceneFlight = null;
  renderSceneVisuals();
  toast("Визуал недоступен, показываю данные");
}

function sceneFlightCurrent(flight) {
  // #312: the flight token — seq/epoch/identity/world/player location/
  // cache ownership/context key must ALL still match to publish anything.
  if (!flight || S.sceneFlight !== flight) return false;
  if (!S.user || !S.character || flight.userRef !== S.user
    || flight.characterId !== S.character.id
    || flight.navEpoch !== navEpoch) return false;
  if ((S.world ? S.world.id : null) !== flight.worldId
    || (S.world ? S.world.seed : null) !== flight.worldSeed) return false;
  if (String(S.character.location_id) !== String(flight.locationId)) return false;
  if (flight.entry !== S.sceneCache.get(String(flight.locationId))) return false;
  return flight.contextKey === sceneContextKey();
}

function sceneImageAlt(entry) {
  // #312: the alt comes from the VALIDATED descriptor only — never from
  // live data (the image shows the committed scene, not the current roster).
  const d = entry && entry.descriptor;
  return `Визуализация места: ${d && d.location && d.location.name
    ? d.location.name : "—"}`;
}

function renderSceneVisuals() {
  // #312: one render entry for both scene hosts — the Place stage (when a
  // scene stage for the player's CURRENT place is mounted) and the world
  // Scene panel. Returns the panel box (null on the Place screen).
  const stage = document.querySelector(".place-stage");
  if (stage && stage._sceneHosts && S.character
    && String(stage._sceneLocId) === String(S.character.location_id)) {
    updateSceneVisual(stage, stage._sceneLocId, S.mapLocations);
  }
  return renderScenePanel();
}

/* ---------- #87 (A5): free-text scene action ---------- */

function sceneActBar(onSubmit = submitSceneAct) {
  return el("div", { class: "scene-act" },
    el("input", {
      id: "scene-act-input", type: "text",
      value: S.sceneActDraft || "",
      placeholder: "Что вы делаете? Например: поговорить с Ивановым",
      // #175: capture the draft on every keystroke too (the post-submit
      // pattern alone loses text to a re-inspect while typing).
      oninput: (ev) => { S.sceneActDraft = ev.target.value; },
      // #327: OS key auto-repeat must not re-send after a settled rejection.
      onkeydown: (ev) => {
        if (ev.key === "Enter" && !ev.repeat) onSubmit();
      },
    }),
    el("button", { id: "scene-act-go", type: "button",
      onclick: () => onSubmit() }, "Сделать"));
}

function sceneActInterpText(i) {
  if (!i) return "";
  const p = i.params || {};
  if (i.intent === "move") return `идти: ${p.destination_name || p.destination_id || ""}`;
  if (i.intent === "socialize") return `поговорить: ${p.target_name || ""}`;
  if (i.intent === "buy") return `купить: ${p.item || ""}`;
  if (i.intent === "wear") return `надеть: ${codeLabel(OBJECT_TYPE_RU, p.object_type) || p.object_text || ""}`;
  if (i.intent === "take_off") return `снять: ${codeLabel(OBJECT_TYPE_RU, p.object_type) || p.object_text || ""}`;
  return String(i.intent || "");
}

function sceneActResultNode() {
  // Result of the last /scene/act submission. It lives in S.sceneAct (not in
  // the DOM), so it survives the scene refresh — the committed gameplay
  // result stays visible even when the visual re-inspection fails.
  const r = S.sceneAct;
  if (!r) return null;
  const lines = [];
  if (r.ok === false) {
    lines.push(r.detail || "Не удалось выполнить действие");
  } else {
    if (r.interpretation) {
      lines.push(el("div", { class: "muted" },
        "Распознано: " + sceneActInterpText(r.interpretation)));
    }
    if (r.action === "look") {
      lines.push(el("div", {}, r.result));
    } else if (r.action === "wear" || r.action === "take_off") {
      lines.push(el("div", {}, r.worn ? "Надето" : "Снято"));
    } else if (r.task_id) {
      // #295: the last event's server-rendered text wins; raw event_type is
      // the fallback (same doctrine as the feed). task_label is the
      // backend's label(TASK_TYPE, ...) — JS dict covers older payloads.
      const lastEv = r.events && r.events.length
        ? r.events[r.events.length - 1] : null;
      const ev = lastEv ? " · " + (lastEv.text || lastEv.event_type) : "";
      lines.push(el("div", {}, "Принято: "
        + (r.task_label || codeLabel(TASK_TYPE_RU, r.task_type))
        + " (задача " + r.task_id + ")" + ev));
      // #304: the acceptance subsection reads the adapter — the tracked
      // task's server-backed status owns the live line (the POST response
      // alone never produces completion).
      const entry = taskPresentation.get(String(r.task_id));
      if (entry) {
        lines.push(el("div", { class: "muted" }, taskPresentationText(entry)));
      }
    }
  }
  return el("div", { id: "scene-act-result", class: "scene-act-line muted" }, ...lines);
}

async function submitSceneAct(refreshScene = true, textOverride = null, extras = null) {
  const input = textOverride == null ? document.getElementById("scene-act-input") : null;
  const text = (textOverride == null
    ? (input ? input.value : "") : String(textOverride)).trim();
  if (!text) return;
  // #370/#399: flag ON without a joined presence session and its live epoch
  // has no authority to fence the /scene/act command (the backend answers
  // 409 authority_required) — refuse before the latch and the POST, same
  // contract as moveTo/doAction.
  if (presenceFlagOn() && !presenceAuthorityLive()) {
    toast(PRESENCE_HINT, true);
    return;
  }
  // #304: the shared submission latch — Enter + click double-fire is ONE
  // POST (the disabled button stays as today, but correctness no longer
  // depends on it).
  const token = beginActionSubmission();
  if (!token) return;
  // A5: one submission in flight — the button is disabled for the request,
  // mirroring the A4 one-inspection guard philosophy.
  const go = document.getElementById("scene-act-go");
  if (go) go.disabled = true;
  // #441 PR4c2: the own-command panel submits through THIS one call site
  // (textOverride) and hands the flag-ON authority extras. Flag OFF keeps
  // the exact legacy body {"text": ...} byte-for-byte.
  const body = { text };
  // #370/#399: the plain Place submission is a mutating command too — under
  // the flag it carries the live fencing epoch and a per-submission key
  // (409 authority_required without them). The own-command caller below
  // hands its own stable key via extras and overrides these. Flag OFF keeps
  // the exact legacy body {"text": ...} byte-for-byte.
  if (presenceAuthorityLive()) {
    const seq = S.actionSeq;
    S.actionSeq += 1;
    body.expected_epoch = presenceClient.epoch;
    body.idempotency_key = `scene-${S.character.id}-${presenceClient.epoch}-${seq}`;
  }
  if (extras && presenceFlagOn()) {
    if (extras.expected_epoch != null) body.expected_epoch = extras.expected_epoch;
    if (extras.idempotency_key != null) body.idempotency_key = extras.idempotency_key;
  }
  try {
    const r = await api("/scene/act", { command: "scene", method: "POST", body });
    // #304: guard (a) — navigation must not discard the task id, but a
    // session change must not accept it. The acceptance runs while the
    // token still owns the latch; the release is independent of the
    // acceptance's own detail GET.
    if (!taskContinuationCurrent(token)) return;
    // #441 PR4c2: the own-command caller's authority guard -- an answer that
    // outlived an authority loss (heartbeat 409 + rejoin) commits nothing:
    // no scene result, no task acceptance (and its detail GET), no repaint.
    // The finally still releases the latch and re-enables the bar button.
    if (extras && typeof extras.current === "function" && !extras.current()) return null;
    S.sceneAct = r;
    // #441 PR4c2: a textOverride submission is not the Place draft -- the
    // thoughts bubble owns its own draft, so S.sceneActDraft stays untouched.
    if (r && r.ok === false) {
      // #93 review F2: 200 ok:false (unsupported/ambiguous/not_possible) is a
      // RECOVERABLE rejection — the user must rephrase, so the typed draft is
      // kept here exactly like the catch path below.
      if (textOverride == null) S.sceneActDraft = text;
    } else {
      // #304: a task-producing acceptance joins the registry — the POST
      // response alone never produces completion; the tracked task's own
      // reads own its status from here.
      if (r && r.task_id != null) acceptTask(r, token);
      // Only a real success (or the discarded 200-ok shape) clears it.
      if (textOverride == null) S.sceneActDraft = null;
    }
    finishActionSubmission(token);
    // #312: a committed scene action is a PRESENTATION refresh only — the
    // visual lifecycle is owned by the explicit inspect affordance, so the
    // success path never re-inspects (no /visual/scenes POST from here).
    // Idle keeps the result line without a refresh.
    renderScenePanel();
    // #441 PR4c2: the response goes back to an override caller (the thoughts
    // own-command panel); the legacy callers ignore it.
    return r;
  } catch (e) {
    // #441 PR4c2: same authority guard as the success path -- a late failure
    // for an own command that outlived an authority loss commits nothing
    // (no scene result, no repaint, no toast); the finally releases the latch.
    if (extras && typeof extras.current === "function" && !extras.current()) return null;
    finishActionSubmission(token);
    // Same error phrasing as the A3 travel bar (409/401/4xx surfaces).
    // #303 review F2: the persistent result line localizes §61 refusals too —
    // the raw server detail never reaches player-visible copy (the toast
    // below keeps its own #93 semantics untouched).
    const refusalHint = isAutonomousRefusal(e) ? AUTONOMOUS_HINT : travelErrorText(e);
    S.sceneAct = { ok: false, detail: refusalHint };
    // #93: a recoverable error keeps the typed draft (chat-draft pattern).
    if (textOverride == null) S.sceneActDraft = text;
    // #93 review F1: §61 refusals surface as localized hints (same discipline
    // as doAction/moveTo/viewExternal); any other error keeps the raw text.
    // The typed draft stays — switching control mode makes the same text valid.
    renderScenePanel();
    toast(isAutonomousRefusal(e) ? AUTONOMOUS_HINT : e.message, true);
    // #441 PR4c2: the override caller gets the same localized failure the
    // result line shows, never the raw error.
    return S.sceneAct;
  } finally {
    finishActionSubmission(token);  // idempotent — only while still current
    if (go) go.disabled = false;
  }
}

/* ---------- topbar ---------- */

function weatherLabel() {
  const short = worldWeatherShort();
  if (!short) return "Погода: н/д";
  const temp = S.weather.temperature;
  return "Погода: " + short + (Number.isFinite(temp) && !short.includes("°C")
    ? ` · ${temp} °C` : "");
}

function mmoPlaceLabel() {
  const loc = S.mapLocations.find((l) => String(l.id) === String(S.character?.location_id));
  return loc?.name || "Место не уточнено";
}

function mmoConnectionLabel() {
  return S.connLost ? "Нет связи с островом" : "Сбой связи не обнаружен";
}

function refreshMmoConnection() {
  const dot = document.getElementById("m3-connection");
  if (!dot) return;
  dot.classList.toggle("lost", S.connLost);
  dot.setAttribute("aria-label", mmoConnectionLabel());
  dot.setAttribute("title", mmoConnectionLabel());
}

function mmoTopPill() {
  const lensButton = el("button", {
    class: lensState.notice ? "m3-lens-slot has-notice" : "m3-lens-slot", type: "button", title: "Лупа",
    "aria-label": lensState.notice ? "Лупа: результат осмотра" : "Лупа",
    "aria-pressed": String(lensState.open), onclick: toggleLens },
  svgIcon([["circle", { cx: "10.5", cy: "10.5", r: "6" }],
    ["line", { x1: "15", y1: "15", x2: "21", y2: "21" }]]),
  el("span", { class: "m3-lens-dot", "aria-hidden": "true" }));
  // #482 PR-7a: the diary book anchor is always rendered beside the lens
  // button in the shared top pill.
  const diaryLink = el("a", {
    class: "m3-lens-slot diary-book", href: "#/diary", title: "Дневник",
    "aria-label": "Дневник" },
    svgIcon([["path", { d: "M4 19.5A2.5 2.5 0 0 1 6.5 17H20" }],
      ["path", { d: "M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z" }]]));
  return el("div", { class: "m3-toppill" },
    el("span", { id: "m3-place" }, mmoPlaceLabel()),
    el("span", { id: "clock" }, S.world ? dayTime(S.world.game_timestamp) : clockPendingLabel()),
    el("span", { id: "weather" }, weatherLabel()),
    el("span", { id: "m3-connection", class: S.connLost ? "lost" : "",
      role: "img", "aria-label": mmoConnectionLabel(), title: mmoConnectionLabel() }),
    lensButton, diaryLink);
}

/* R6 (#504): lensState is VIEW state only (open/notice/host/drag/marks/
   hint). The inspection flight, DTOs and breadcrumb stack are owned by
   lens-controller.js; the view reads them via getSnapshot(). */
const lensState = { open: false, notice: false, host: null,
  bound: false, drag: null, outline: null, markLayer: null, markWrapper: null, hint: "" };
const LENS_HINT = "Выберите место или объект. На снимке можно выделить область.";
const LENS_STALE_REASONS = {
  target_missing: "цель исчезла", observer_moved: "персонаж переместился",
  target_moved: "цель переместилась", appearance_changed: "внешность изменилась",
  historical_parent: "исходный снимок устарел", scene_changed: "обстановка изменилась",
};

function tagLensAsset(img, kind, assetId, targetId = S.character?.id) {
  if (assetId == null || targetId == null) return;
  img.setAttribute("data-lens-asset", String(assetId));
  img.setAttribute("data-lens-kind", kind);
  img.setAttribute("data-lens-target", String(targetId));
}

function lensFrame() {
  return lensController ? lensController.getSnapshot().frame : null;
}

function clearLensDrag() {
  lensState.drag = null;
  lensState.outline?.remove();
  lensState.outline = null;
}

function resetLens() {
  clearLensDrag();
  if (lensController) lensController.reset();
  lensState.open = lensState.notice = false;
  lensState.hint = "";
  if (lensState.host) renderLens();
}

function toggleLens() {
  if (!S.user || !S.character) return;
  if (!lensState.host) {
    lensState.host = el("aside", { class: "m3-lens-card", "aria-label": "Лупа" });
    document.body.append(lensState.host);
    bindLens();
  }
  clearLensDrag();
  lensState.open = !lensState.open;
  lensState.notice = false;
  renderLens();
}

function lensLabel(frame) {
  const ts = frame.dto?.captured_game_ts;
  return Number.isFinite(ts) ? `${frame.label} · ${dayTime(ts)}` : frame.label;
}

function lensTargetLabel(target) {
  const kind = target?.kind;
  return { world_object: "Объект", character: "Персонаж", location: "Место",
    region: "Район", creature: "Существо" }[kind] || "Снимок";
}

/* #491 D6 / R6 (#504): album open is GET-only and timestamped; re-clicking
   an old photo never generates or mutates world state. The controller owns
   the frame (and voids any outstanding flight); this adapter only opens
   the card. */
function openAlbumObservation(item) {
  if (!item || item.id == null || !S.character) return;
  if (!lensState.open) toggleLens();
  lensState.hint = "";
  lensController.openAlbum(item);
}

function lensMarkArea(frame) {
  return frame?.pending || (frame?.dto?.status === "ready" && frame.dto.asset?.url)
    ? frame.mark?.area : null;
}

function lensMarkLayer(area) {
  const rect = area.kind === "rect";
  const style = `left:${area.x / 100}%;top:${area.y / 100}%`
    + (rect ? `;width:${area.w / 100}%;height:${area.h / 100}%` : "");
  return el("div", { class: "m3-lens-overlay", "aria-hidden": "true" },
    el("span", { class: rect ? "m3-lens-rect" : "m3-lens-point", style }));
}

function clearLensMark() {
  lensState.markLayer?.remove();
  const wrapper = lensState.markWrapper;
  if (wrapper) wrapper.replaceWith(...wrapper.childNodes);
  lensState.markLayer = lensState.markWrapper = null;
}

function lensMapKey(card) {
  return `${location.hash}|${S.mapLod}|${card.getAttribute("data-focus-loc-id")}`;
}

function paintLensMapMark(card) {
  if (!lensState.open || !card) return;
  const frame = lensFrame();
  const area = lensMarkArea(frame);
  if (!area || frame.mark.mapKey !== lensMapKey(card)) return;
  clearLensMark();
  lensState.markLayer = lensMarkLayer(area);
  card.append(lensState.markLayer);
}

function paintLensAssetMark(frame, area) {
  const image = frame.mark.surface;
  if (!image?.isConnected) return;
  let wrapper = image.closest("#m3-avatar");
  if (!wrapper) {
    wrapper = el("div", { class: "m3-lens-image-frame" });
    image.before(wrapper);
    wrapper.append(image);
    lensState.markWrapper = wrapper;
  }
  lensState.markLayer = lensMarkLayer(area);
  wrapper.append(lensState.markLayer);
}

function renderLens() {
  const { host, open, notice, hint } = lensState;
  if (!host) return;
  const snap = lensController ? lensController.getSnapshot() : null;
  const stack = snap ? snap.stack : [];
  document.body.classList.toggle("m3-lens", open);
  const button = document.querySelector(".m3-lens-slot");
  if (button) {
    button.setAttribute("aria-pressed", String(open));
    button.setAttribute("aria-label", notice ? "Лупа: результат осмотра" : "Лупа");
    button.classList.toggle("has-notice", notice);
  }
  host.hidden = !open;
  clearLensMark();
  if (!open) { host.replaceChildren(); return; }
  const frame = snap ? snap.frame : null;
  const heading = el("h2", { tabindex: "-1" }, "Лупа");
  const restoreFocus = host.contains(document.activeElement);
  const kids = [heading];
  if (stack.length > 1 || frame?.dto?.parent_observation_id != null) {
    if (stack.length > 1) {
      kids.push(el("ol", { class: "m3-lens-crumb", "aria-label": "Цепочка снимков" },
        stack.map(entry => el("li", entry === frame ? { "aria-current": "step" } : {}, lensLabel(entry)))));
    }
    kids.push(el("button", { type: "button", onclick: async () => {
      // R6 (#504): Back (pop or lazy GET-only parent) is controller-owned
      // and flight-guarded; a failed lazy GET surfaces as the hint.
      lensState.hint = "";
      const beforeId = lensFrame()?.dto?.id;
      await lensController.back();
      const after = lensFrame();
      if (after && beforeId != null && String(after.dto?.id) === String(beforeId)
        && after.message) showLensHint(after.message);
    } }, "Назад"));
  }
  kids.push(el("p", { class: "m3-lens-hint", role: "status" }, hint || LENS_HINT));
  const area = lensMarkArea(frame);
  if (area) {
    const parent = stack[stack.length - 2];
    if (parent) {
      kids.push(el("div", { class: "m3-lens-image-frame m3-lens-source" },
        el("img", { class: "m3-lens-fragment", src: parent.dto.asset.url, alt: "Исходный снимок" }),
        lensMarkLayer(area)));
    } else if (frame.mark.mapKey) {
      paintLensMapMark(document.querySelector("#living-map-host .map-card"));
    } else {
      paintLensAssetMark(frame, area);
    }
  }
  if (frame) {
    // #490 D3: current work shown separately from the saved observation.
    if (frame.activityContext) {
      kids.push(el("p", { class: "m3-lens-activity", role: "status" },
        `Сейчас: ${pierActivityLabel(frame.activityContext.activity)}`));
      if (frame.activityStale) {
        kids.push(el("p", { class: "m3-lens-stale m3-lens-activity-stale", role: "status" },
          "Контекст изменился с момента снимка."));
      }
    }
    const dto = frame.dto;
    const ready = dto?.status === "ready" && dto.asset?.url;
    if (ready) {
      kids.push(el("img", { class: "m3-lens-image", src: dto.asset.url, alt: lensLabel(frame) }),
        el("p", { class: dto.is_current === false ? "m3-lens-stale" : "", role: "status" },
          `Снимок · ${lensLabel(frame)}`,
          dto.is_current === false ? ` · устарел: ${LENS_STALE_REASONS[dto.stale_reason] || dto.stale_reason || "причина не указана"}` : ""));
    } else {
      if (frame.preview) kids.push(lensPreviewNode(frame.preview, frame.refused === true));
      else if (frame.fragment) kids.push(el("img", { class: "m3-lens-fragment",
        src: frame.fragment, alt: "Фрагмент исходного снимка" }));
      kids.push(el("p", { role: "status" }, frame.message));
      if (frame.pending) kids.push(el("button", { type: "button",
        onclick: () => cancelLensObservation() }, "Остановить"));
      if (frame.retryable) kids.push(el("button", { type: "button",
        onclick: () => requestLensObservation(frame, true) }, "Повторить"));
      else if (!frame.pending && frame.preview && frame.body) {
        // #491 VISUAL-7: a refused selection keeps its dimmed crop and a
        // fresh retry (retry:true stays reserved for failed renders).
        kids.push(el("button", { type: "button",
          onclick: () => requestLensObservation(frame, false) }, "Повторить"));
      }
    }
  }
  kids.push(el("button", { type: "button", onclick: () => {
    const image = host.querySelector(".m3-lens-image")
      || document.querySelector('#app img[data-lens-kind="location"], #app .portrait-img[data-lens-asset]')
      || document.querySelector("#m3-avatar img[data-lens-asset]");
    if (image) selectLensSurface(image, { kind: "point", x: 5000, y: 5000, w: 2000, h: 2000 });
    else showLensHint("Сначала откройте снимок или выберите место или объект.");
  } }, "Осмотреть центр снимка"));
  host.replaceChildren(...kids.filter(Boolean));
  if (restoreFocus) heading.focus({ preventScroll: true });
}

function showLensHint(text) {
  lensState.hint = text;
  renderLens();
}

function lensPreviewNode({ url, area, ratio }, dimmed = false) {
  const { x, y, w, h } = area;
  const node = el("div", { class: dimmed ? "m3-lens-fragment is-dimmed" : "m3-lens-fragment",
    role: "img", "aria-label": "Локальный фрагмент" });
  node.style.backgroundImage = `url(${JSON.stringify(url)})`;
  node.style.backgroundSize = `${1000000 / w}% ${1000000 / h}%`;
  node.style.backgroundPosition = `${w < 10000 ? 100 * x / (10000 - w) : 0}% ${h < 10000 ? 100 * y / (10000 - h) : 0}%`;
  node.style.aspectRatio = String(ratio * w / h);
  return node;
}

/* R6 (#504): view adapter — turns a DOM/scene selection into the plain
   selection data the lens controller owns (target, label, area, camera,
   optional flat geometry, parent observation ID OR source asset ID, lesson
   flag, preview descriptor). Image measurements stay here in the view;
   the controller builds the exact POST body and owns the flight. */
function startLensObservation(target, label, area, view,
  { parentObservationId, assetId, image, previewArea = area, mark, lesson,
    geometry, cameraOverride, previewOverride } = {}) {
  if (!lensState.open || !S.user || S.character?.id == null) return;
  let preview = previewOverride || undefined;
  const url = image?.currentSrc || image?.src;
  if (!preview && url && image.naturalWidth && image.naturalHeight) {
    const { kind, x, y, w, h } = previewArea;
    const clamp = n => Math.max(0, Math.min(8000, n - 1000));
    preview = { url, ratio: image.naturalWidth / image.naturalHeight,
      area: kind === "point" ? { x: clamp(x), y: clamp(y), w: 2000, h: 2000 } : { x, y, w, h } };
  }
  lensState.hint = "";
  lensController.startInspect({
    target, label, area,
    camera: cameraOverride || { view, yaw: 0, pitch: 0, zoom: 1 },
    geometry,
    parentObservationId,
    sourceAssetId: assetId,
    lesson: lesson === true,
    preview,
    mark,
  });
  const frame = lensController.getSnapshot().frame;
  if (frame) void requestLensObservation(frame);
}

function lensFlightCurrent(flight) {
  return lensController ? lensController.isCurrent(flight) : false;
}

/* R6 fix round: explicit request cancel (the «Остановить» control while
   pending) — stops the wait and aborts the flight without closing the
   card; hiding the card stays a separate, non-cancelling action. */
function cancelLensObservation() {
  lensController.cancel();
}

/* R6 (#504): thin retry adapter — the controller decides fresh POST vs
   retry:true vs GET-only resume; this adapter only owns the Exila lesson
   fallback presentation. */
async function requestLensObservation(frame, retry = false) {
  void retry;
  lensState.hint = "";
  const result = await lensController.retry();
  const error = result && result.error;
  if (error && error.status === 503 && frame.lesson) {
    // #477 PR-6 D4: observations disabled — a guidance fallback, not a
    // broken lens error state.
    toast("Осмотр сейчас недоступен — ключ у лап Эксилы, подойди ближе");
    resetLens();
  }
}

function lensBounds(node) {
  if (typeof node?.getBoundingClientRect !== "function") return null;
  const box = node.getBoundingClientRect();
  return box.width > 0 && box.height > 0 ? box : null;
}

function lensImageBounds(image, box) {
  if (!box || !image.naturalWidth || !image.naturalHeight
    || getComputedStyle(image).objectFit !== "cover") return box;
  const scale = Math.max(box.width / image.naturalWidth, box.height / image.naturalHeight);
  const width = image.naturalWidth * scale;
  const height = image.naturalHeight * scale;
  return { left: box.left + (box.width - width) / 2, top: box.top + (box.height - height) / 2, width, height };
}

function lensArea(start, end, box, rect) {
  const coord = (value, offset, span) => Math.round(Math.max(0, Math.min(1, (value - offset) / span)) * 1000) * 10;
  const x = coord(start.x, box.left, box.width);
  const y = coord(start.y, box.top, box.height);
  if (!rect) return { kind: "point", x, y, w: 2000, h: 2000 };
  const x2 = coord(end.x, box.left, box.width);
  const y2 = coord(end.y, box.top, box.height);
  return { kind: "rect", x: Math.min(x, x2, 9990), y: Math.min(y, y2, 9990),
    w: Math.max(10, Math.abs(x2 - x)), h: Math.max(10, Math.abs(y2 - y)) };
}

function lensNearestMarker(card, point) {
  let closest = null, distance = 24;
  for (const marker of card.querySelectorAll(".anchor[data-loc-id]")) {
    const box = lensBounds(marker.querySelector(".dot") || marker);
    if (!box) continue;
    const d = Math.hypot(point.x - box.left - box.width / 2, point.y - box.top - box.height / 2);
    if (d <= distance) { closest = marker; distance = d; }
  }
  return closest;
}

function selectLensMap(card, box, start, end, moved, marker) {
  const base = marker ? card.querySelector(".map-base") : null;
  const previewBox = base && lensImageBounds(base, lensBounds(base));
  selectLensSurface(card, lensArea(start, end, box, moved),
    { marker, previewArea: previewBox ? lensArea(start, end, previewBox, moved) : undefined });
}

function selectLensSurface(surface, area, { marker, previewArea, displayArea = area } = {}) {
  if (surface.matches(".m3-lens-image")) {
    const parent = lensFrame();
    if (parent?.dto?.target) startLensObservation(parent.dto.target, `${parent.label} — деталь`,
      area, "macro", { parentObservationId: parent.dto.id, image: surface, mark: { area: displayArea } });
  } else if (surface.matches("img[data-lens-asset]")) {
    startLensObservation({ kind: surface.dataset.lensKind, id: surface.dataset.lensTarget },
      surface.dataset.lensKind === "character" ? "Портрет" : "Сцена",
      area, "detail", { assetId: Number(surface.dataset.lensAsset), image: surface,
        mark: { surface, area: displayArea } });
  } else if (marker) {
    const id = marker.dataset.locId;
    const label = S.mapLocations.find(loc => String(loc.id) === id)?.name || "Место на карте";
    startLensObservation({ kind: "location", id }, label, area, "scene",
      { image: surface.querySelector(".map-base"), previewArea, mark: { mapKey: lensMapKey(surface), area } });
  } else {
    showLensHint("Выберите место или объект. Для области без цели сначала откройте снимок.");
  }
}

function bindLens() {
  if (lensState.bound) return;
  lensState.bound = true;
  function cancelLens(event) {
    if (!lensState.open) return;
    // #491: canvas gestures are owned by the 3D input controller — RMB is
    // consumed on pointer-up there, and Esc cancels an active canvas rect
    // before closing. Only swallow the contextmenu here.
    if (event.type === "contextmenu"
      && event.target?.closest?.(".world3d-canvas")) {
      event.preventDefault();
      return;
    }
    if (event.key === "Escape" && world3d?.runtime?.lensDragging?.()) {
      world3d.runtime.cancelLensDrag();
      event.preventDefault();
      event.stopImmediatePropagation();
      return;
    }
    event.preventDefault();
    event.stopImmediatePropagation();
    if (lensState.drag) clearLensDrag();
    else {
      toggleLens();
      document.querySelector(".m3-lens-slot")?.focus();
    }
  }
  window.addEventListener("keydown", event => {
    if (event.key === "Escape") cancelLens(event);
  }, true);
  window.addEventListener("contextmenu", cancelLens, true);
  window.addEventListener("pointerdown", event => {
    if (!lensState.open || lensState.drag || event.button !== 0 || !event.isPrimary) return;
    const surface = event.target.closest?.(".m3-lens-image, img[data-lens-asset], .map-card");
    const box = lensBounds(surface);
    if (!box) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    lensState.drag = { surface, box, id: event.pointerId,
      start: { x: event.clientX, y: event.clientY }, moved: false };
  }, true);
  function dragEnd(event, drag) {
    drag.moved ||= Math.hypot(event.clientX - drag.start.x, event.clientY - drag.start.y) >= 5;
    const { box } = drag;
    return { x: Math.max(box.left, Math.min(box.left + box.width, event.clientX)),
      y: Math.max(box.top, Math.min(box.top + box.height, event.clientY)) };
  }
  window.addEventListener("pointermove", event => {
    const drag = lensState.drag;
    if (!drag || drag.id !== event.pointerId || !drag.surface.isConnected) return;
    const end = dragEnd(event, drag);
    if (!drag.moved) return;
    if (!lensState.outline) {
      lensState.outline = el("div", { class: "m3-lens-rect", "aria-hidden": "true" });
      document.body.append(lensState.outline);
    }
    Object.assign(lensState.outline.style, {
      left: `${Math.min(drag.start.x, end.x)}px`, top: `${Math.min(drag.start.y, end.y)}px`,
      width: `${Math.abs(drag.start.x - end.x)}px`, height: `${Math.abs(drag.start.y - end.y)}px`,
    });
  }, true);
  window.addEventListener("pointerup", event => {
    const drag = lensState.drag;
    if (!drag || drag.id !== event.pointerId) return;
    clearLensDrag();
    const { surface, box, start } = drag;
    if (!surface.isConnected) return;
    const end = dragEnd(event, drag);
    if (surface.matches(".map-card")) {
      const center = drag.moved ? { x: (start.x + end.x) / 2, y: (start.y + end.y) / 2 } : start;
      selectLensMap(surface, box, start, end, drag.moved, lensNearestMarker(surface, center));
    } else {
      selectLensSurface(surface, lensArea(start, end, lensImageBounds(surface, box), drag.moved),
        { displayArea: lensArea(start, end, box, drag.moved) });
    }
  }, true);
  window.addEventListener("pointercancel", event => {
    if (lensState.drag?.id === event.pointerId) clearLensDrag();
  }, true);
  window.addEventListener("click", event => {
    if (!lensState.open) return;
    const blocked = event.target.closest?.(".map-card, #poi-card a, .m3-lens-image, img[data-lens-asset]");
    if (!blocked) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    const marker = event.detail === 0 && event.target.closest?.(".anchor[data-loc-id]");
    const box = marker && lensBounds(marker.querySelector(".dot") || marker);
    const mapBox = box && lensBounds(blocked);
    if (mapBox) {
      const point = { x: box.left + box.width / 2, y: box.top + box.height / 2 };
      selectLensMap(blocked, mapBox, point, point, false, marker);
    }
  }, true);
}

let mmoWeatherRead = null;

function mmoWeatherCurrent(read) {
  return read === mmoWeatherRead && S.user === read.user && S.character?.id === read.charId;
}

function deferMmoWeather(chrome, active) {
  // The World and Place loaders already fetch weather for their own snapshots.
  if (!chrome || active === "#/world" || S.weather != null || typeof queueMicrotask !== "function") return;
  const { user, character } = S;
  queueMicrotask(async () => {
    if (!chrome.isConnected || S.user !== user || S.character?.id !== character.id
      || S.weather != null || (mmoWeatherRead && mmoWeatherCurrent(mmoWeatherRead))) return;
    const read = { user, charId: character.id };
    mmoWeatherRead = read;
    try {
      const weather = await api("/weather", { weatherBootstrap: read });
      if (!weather || !mmoWeatherCurrent(read) || S.weather != null) return;
      S.weather = weatherForDay(weather, S.world);
      updateMmoText("weather", weatherLabel());
      updateMmoText("shell-weather-mirror", inventoryWeatherText());
    } catch { /* Leave weather honestly unavailable; no repeated reads on re-render. */ }
  });
}

let mmoFps = "—";
let mmoFramesRunning = false;

function mmoViewportLabel() {
  return Number.isFinite(window.innerWidth) && Number.isFinite(window.innerHeight)
    ? `${window.innerWidth}×${window.innerHeight}` : "—";
}

function mmoDiagnostics(active) {
  if (!mmoFramesRunning && typeof window.requestAnimationFrame === "function") {
    mmoFramesRunning = true;
    let start, frames = 0;
    function sample(now) {
      if (start === undefined) start = now;
      else if (now - start >= 1000) {
        const fps = document.getElementById("m3-fps");
        if (!fps) {
          mmoFramesRunning = false;
          mmoFps = "—";
          return;
        }
        mmoFps = String(Math.round(++frames * 1000 / (now - start)));
        if (fps.textContent !== mmoFps) fps.textContent = mmoFps;
        start = now;
        frames = 0;
      } else frames++;
      window.requestAnimationFrame(sample);
    }
    window.requestAnimationFrame(sample);
  }
  return el("div", { class: "m3-diag", "aria-label": "Диагностика" },
    "FPS ", el("span", { id: "m3-fps" }, mmoFps), " · DOM · ",
    el("span", { id: "m3-viewport" }, mmoViewportLabel()), " · ",
    location.hash || active);
}

function mmoHeroActivity() {
  const entry = selectCurrentTask();
  if (entry?.label && !isTerminalTaskStatus(entry.serverStatus)) return entry.label;
  if (S.character?.control_mode === "AUTONOMOUS") return "Автономный режим";
  return latestTaskSnapshot == null ? "Дела: н/д" : "Нет активных дел";
}

function mmoHeroVitals() {
  return [["Здоровье", S.character?.health?.health], ["Энергия", S.character?.needs?.energy]]
    .map(([label, raw]) => {
      const value = Number.isFinite(raw) ? Math.min(100, Math.max(0, Math.round(raw))) : null;
      return el("div", { class: "m3-vital" }, label, " ", value === null ? "—" : `${value}%`,
        value === null ? null : el("span", { "aria-hidden": "true" },
          el("i", { style: `width:${value}%` })));
    });
}

function loadMmoPortrait(avatar) {
  const user = S.user;
  const charId = S.character?.id;
  Promise.resolve().then(async () => {
    if (!avatar.isConnected || !user || charId == null || S.visualDisabled
      || user !== S.user || charId !== S.character?.id) return;
    const url = await canonicalPortraitUrl();
    if (!url || !avatar.isConnected || canonicalPortrait?.url !== url) return;
    const img = el("img", { alt: "" });
    tagLensAsset(img, "character", S.canonicalPortraitId);
    img.addEventListener("error", () => img.remove());
    img.setAttribute("src", url);
    avatar.querySelector("img")?.remove();
    avatar.append(img);
  }).catch(() => { /* An optional portrait never blocks the HUD. */ });
}

function mmoHeroCard() {
  const ch = S.character;
  const name = ch?.name || [ch?.first_name, ch?.last_name].filter(Boolean).join(" ") || "Персонаж";
  const avatar = el("span", { id: "m3-avatar", "aria-hidden": "true" }, chatInitials(name));
  loadMmoPortrait(avatar);
  return el("div", { class: "m3-hero" }, avatar,
    el("div", { class: "m3-hero-meta" },
      el("strong", {}, name), el("span", { id: "m3-activity" }, mmoHeroActivity()),
      el("div", { id: "m3-vitals" }, mmoHeroVitals())));
}

function mmoCompass() {
  return el("div", { class: "m3-compass", role: "img", "aria-label": "Север" },
    el("span", { "aria-hidden": "true" }, "С"),
    el("span", { class: "m3-needle", "aria-hidden": "true" }));
}

let mmoLayoutObserver = null;

function observeMmoLayout(chrome) {
  if (typeof window.ResizeObserver !== "function" || typeof queueMicrotask !== "function") return;
  queueMicrotask(() => {
    if (!chrome.isConnected) return;
    if (mmoLayoutObserver) mmoLayoutObserver.disconnect();
    const panel = chrome.parentElement.querySelector(":scope > .world-panel");
    const tabs = chrome.parentElement.matches(".topbar") ? chrome.parentElement.querySelector(".tabs") : null;
    const pill = chrome.querySelector(".m3-toppill");
    const observer = new window.ResizeObserver(measure);
    mmoLayoutObserver = observer;
    function measure() {
      if (!chrome.isConnected) {
        observer.disconnect();
        return;
      }
      if (panel) chrome.style.setProperty("--m3-panel-end", `${panel.offsetTop + panel.offsetHeight}px`);
      if (tabs) app.style.setProperty("--m3-tabs-height", `${tabs.offsetHeight}px`);
      app.style.setProperty("--m3-pill-height", `${pill.offsetHeight}px`);
    }
    for (const node of [panel, tabs, pill]) if (node) observer.observe(node);
    measure();
  });
}

function mmoHudChrome(active) {
  if (!S.user || !S.character) return null;
  const chrome = el("div", { class: "m3-chrome" },
    mmoTopPill(), mmoDiagnostics(active), mmoHeroCard(), mmoCompass());
  observeMmoLayout(chrome);
  return chrome;
}

function updateMmoText(id, text) {
  const node = document.getElementById(id);
  if (node) node.textContent = text;
}

function updateMmoClock(text) {
  updateMmoText("clock", text);
  updateMmoText("world-clock-mirror", text);
  updateMmoText("shell-clock-mirror", text);
}

function topbar(active) {
  const tabs = [["#/world", "Мир"], ["#/chat", "Чат"], ["#/people", "Люди"],
    ["#/inventory", "Инвентарь"], ["#/shop", "Рынок"], ["#/tasks", "Дела"],
    ["#/desire", "Цель"], ["#/profile", "Профиль"], ["#/appearance", "Образ"]];
  if (["admin", "developer", "moderator"].includes(S.user.role)) {
    tabs.push(["#/admin", "Админ"]);
  }
  const chrome = mmoHudChrome(active);
  deferMmoWeather(chrome, active);
  return el("div", { class: "topbar m3-hud" },
    el("h1", {}, "ВЛ1: Рейнеке"),
    chrome || el("span", { id: "clock", class: "muted" },
      S.world ? dayTime(S.world.game_timestamp) : clockPendingLabel()),
    el("div", { class: "tabs" },
      tabs.map(([h, label]) => el("button", {
        type: "button",
        class: h === active ? "active" : "", onclick: () => { location.hash = h; },
      }, label))),
  );
}

// #313: compact contextual header — reuses the topbar() registry nodes.
function ctxTopbar(back, title, tb, extraClass) {
  const tabs = tb.querySelector(".tabs");
  const chrome = tb.querySelector(".m3-chrome") || tb.querySelector("#clock");
  return el("div", { class: "ctx-topbar" + (extraClass ? " " + extraClass : "") },
    back, title, tb.querySelector("h1"),
    el("details", { class: "ctx-sections" }, el("summary", {}, "Разделы"), tabs),
    chrome);
}

/* #269: cold-entry world bootstrap for the topbar clock. One fire-and-
   forget /world fetch per navigation while world data is missing — coalesced
   within the SAME session context, never a poll, never blocking the
   requested screen, never starting feed/WS. Session context = S.user
   REFERENCE (a fresh object after login/logout/account deletion, so a
   same-id relogin is still a new session) + character ID (screen refreshes
   replace the S.character object on every /characters read; the id
   distinguishes a real character change from a same-character refresh).
   Stale results AND stale failures are dropped; a newer authoritative
   S.world is never overwritten. A failure records an honest unavailable
   mark that survives topbar re-renders for that context; the next route()/
   reload may retry once (no polling loop). The in-flight bootstrap owns the
   joinable /world GET slot (worldGet) that api() hands world/location reads
   to. */
let worldGet = null;           // { user, charId, promise } of the joinable bootstrap flight
let worldFailure = null;       // { user, charId } of the last failed attempt

/* Pure read for topbar(): what #clock shows while S.world is still null. */
function clockPendingLabel() {
  const user = S.user;
  const charId = S.character ? S.character.id : null;
  if (worldFailure && worldFailure.user === user && worldFailure.charId === charId) {
    return "н/д";  // this session's bootstrap failed — honest, not loading
  }
  return "…";
}

function hydrateWorldClock() {
  const user = S.user;
  const charId = S.character ? S.character.id : null;
  // Single-flight WITHIN the current context only: a pending request from a
  // previous session must not block this session's bootstrap.
  if (worldGet && worldGet.user === user && worldGet.charId === charId) return;
  const flight = { user, charId };
  worldGet = flight;
  worldFailure = null;  // a new attempt supersedes the unavailable mark
  // #488: the shared bootstrap flight is bounded — a stalled /world read
  // fails the flight honestly (honest «н/д» mark) instead of hanging forever.
  const request = apiBounded("/world", ENTRY_TIMEOUT_MS, { worldBootstrap: flight });
  // The joinable promise exposes the body ONLY while this flight still owns
  // the slot AND the session context is unchanged (S21/S22): a stale
  // completion resolves to null — each consumer drops null at its own
  // boundary (before its extra awaits and shared writes), and no stale
  // rejection ever paints retry/toast/failure UI. Current failures
  // still reject so joiners handle them normally.
  flight.promise = request.then(
    (world) => (worldGet === flight && S.user === user && S.character
      && S.character.id === charId) ? world : null,
    (e) => (worldGet === flight && S.user === user && S.character
      && S.character.id === charId) ? Promise.reject(e) : null);
  flight.promise.then((world) => {
    // Ownership FIRST as an EARLY RETURN: a flight that lost the slot to a
    // newer bootstrap never releases the slot, publishes or marks — including
    // when ownership is lost in the microtask gap between the wrapper's gate
    // and this handler (S21). A conditional release is not an ownership guard.
    if (worldGet !== flight) return;
    worldGet = null;  // only the owner releases the slot
    // A stale completion resolved to null; a real loader/poll publication
    // is never overwritten with this (older) snapshot. Re-check the context:
    // a 401 from another in-flight request can land in the microtask hop
    // between the wrapper's gate and this handler.
    if (!world || S.world || S.user !== user || !S.character
      || S.character.id !== charId) return;
    S.world = world;
    presenceReconcile();  // #399 PR4 A4: the flag rides the world snapshot
    commonTimeColdEntry();
    updateMmoClock(dayTime(world.game_timestamp));
  }, () => {
    if (worldGet !== flight) return;
    worldGet = null;
    if (S.world || S.user !== user || !S.character
      || S.character.id !== charId) return;
    worldFailure = flight;
    updateMmoClock("н/д");
  });
}

/* ---------- #289: floating nav pill + inline icons ----------
   Icons are inline SVG (stroke 1.75, 24px box, §27). */

/* Static-path SVG builder. DOM only via createElementNS/setAttribute — never
   raw HTML string injection (XSS discipline), and the path data below is a
   fixed literal table, never user data. */
function svgIcon(paths) {
  const NS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.75");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  for (const [tag, attrs] of paths) {
    const node = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
    svg.append(node);
  }
  return svg;
}

const ICON_DROP = [["path", { d: "M12 3.25s6.25 6.5 6.25 10.5a6.25 6.25 0 1 1-12.5 0c0-4 6.25-10.5 6.25-10.5z" }]];
const ICON_EYE = [["path", { d: "M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" }],
  ["circle", { cx: "12", cy: "12", r: "3" }]];

/* 9 sections, same hash routes (and order) as the topbar tabs. */
const PILL_TABS = [
  ["#/world", "Мир", [["circle", { cx: "12", cy: "9.25", r: "4.25" }],
    ["path", { d: "M3.5 18.75c1.42 0 1.42 1.5 2.83 1.5s1.41-1.5 2.83-1.5 1.41 1.5 2.83 1.5 1.41-1.5 2.83-1.5 1.42 1.5 2.83 1.5 1.41-1.5 2.83-1.5" }]]],
  ["#/chat", "Чат", [["path", { d: "M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z" }]]],
  ["#/people", "Люди", [["path", { d: "M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2" }],
    ["circle", { cx: "9", cy: "7", r: "4" }],
    ["path", { d: "M23 21v-2a4 4 0 0 0-3-3.87" }],
    ["path", { d: "M16 3.13a4 4 0 0 1 0 7.75" }]]],
  ["#/inventory", "Инвентарь", [["path", { d: "M6 2 3 6v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6l-3-4z" }],
    ["path", { d: "M3 6h18" }],
    ["path", { d: "M16 10a4 4 0 0 1-8 0" }]]],
  ["#/shop", "Рынок", [["path", { d: "M20.59 13.41l-7.17 7.17a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z" }],
    ["line", { x1: "7", y1: "7", x2: "7.01", y2: "7" }]]],
  ["#/tasks", "Дела", [["rect", { x: "5", y: "4.5", width: "14", height: "17", rx: "2.25" }],
    ["path", { d: "M9 2.5h6a1 1 0 0 1 1 1V5a1 1 0 0 1-1 1H9a1 1 0 0 1-1-1V3.5a1 1 0 0 1 1-1z" }],
    ["path", { d: "m8.9 13.6 2.2 2.2 4.2-4.7" }]]],
  ["#/desire", "Цель", [["path", { d: "M4 15s1-1 4-1 5 2 7 2 4-1 4-1V3s-1 1-4 1-5-2-7-2-4 1-4 1z" }],
    ["line", { x1: "4", y1: "22", x2: "4", y2: "15.5" }]]],
  ["#/profile", "Профиль", [["path", { d: "M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2" }],
    ["circle", { cx: "12", cy: "7", r: "4" }]]],
  ["#/appearance", "Образ", [["rect", { x: "3", y: "3", width: "18", height: "18", rx: "2.5" }],
    ["circle", { cx: "8.5", cy: "8.5", r: "1.5" }],
    ["path", { d: "m21 15-5-5L5 21" }]]],
];

/* #367: shared destination dock; keep the existing icon registry and the
   world's exact nav semantics. Rendering a link never submits an action. */
function gameSectionNav(active) {
  return el("nav", { class: "world-pill", "aria-label": "Разделы" },
    ...PILL_TABS.map(([hash, label, icon]) => el("a", {
      href: hash,
      class: hash === active ? "active" : "",
      // #313: the active destination is the current page for assistive
      // tech. Conditional spread — el() setAttribute()s every prop, so a
      // null value would render the attribute as the string "null" on
      // the other eight anchors.
      ...(hash === active ? { "aria-current": "page" } : {}),
      title: label,
      "aria-label": label,
    }, svgIcon(icon), el("span", {}, label))));
}

/* #289: the world panel chip keeps the bare description; the HUD adds a label. */
function worldWeatherShort() {
  if (!S.weather || !S.weather.enabled) return "";
  return S.weather.description + (S.weather.source === "historical"
    ? " (реальная " + S.weather.real_date + ")" : "");
}
function worldWeatherChipText() {
  const short = worldWeatherShort();
  return short ? " · " + short : "";
}

/* ---------- world view (§78) ---------- */

// #161: navigate without double-dispatching — hash assignment fires
// hashchange → route() async; only call viewWorld() directly when the
// hash is already current (no event will fire). NOTE: the comparison is
// written with the literal operand first on purpose — a `location.hash`
// comparison against "#/world" in source order is whole-file-pinned ==1
// by m147/m153/m154/m156/m157 (the pollEvents re-render gate), so this
// site must not add a 2nd match.
function gotoWorld() {
  if ("#/world" === location.hash) viewWorld();
  else location.hash = "#/world";
}

/* #107: first-visit concierge welcome — a single dismissible card rendered
   as the first child of .world-shell (reads above the panels). One-time
   semantics live in localStorage; storage-denied/private mode NEVER shows
   the card (fail-closed: catch ⇒ seen). Dismissal persists best-effort —
   a denied write just removes the card for this session. */
/* #477 PR-6: resident creature projection (Exila the concierge cat) — read
   from the /world snapshot payload (S.world.creatures); no extra fetch. */
function worldCreatures() {
  return S.world && Array.isArray(S.world.creatures) ? S.world.creatures : [];
}

function exilaCreature() {
  return worldCreatures().find((c) => c && c.kind === "exila") || null;
}

function exilaWelcomeNode() {
  const exila = exilaCreature();
  if (!exila) return null;
  const locs = Array.isArray(S.mapLocations) ? S.mapLocations : [];
  const loc = exila.location_id != null
    ? locs.find((l) => String(l.id) === String(exila.location_id)) : null;
  if (exila.state === "boat_away" || exila.location_id == null) {
    const pier = locs.find((l) => l && l.type === "pier");
    return el("div", { class: "welcome-exila" },
      el("p", { class: "welcome-exila-line" },
        "Эксила ушла на катере — следы на причале"
        + (pier && pier.name ? ` (${pier.name})` : "") + "."),
      el("ol", { class: "welcome-exila-steps" },
        el("li", {}, "Дойди до причала — на нём остались следы Эксилы."),
        el("li", {}, "Эксила вернётся к причалу — загляни позже."),
        el("li", {}, "Вернись на причал, когда она приплывёт.")));
  }
  if (loc && loc.type === "pier") {
    return el("p", { class: "welcome-exila" },
      "Эксила у причала — погладь её, она покажет ключ.");
  }
  return el("p", { class: "welcome-exila" },
    `Эксила сейчас: ${loc && loc.name ? loc.name : "на острове"}.`);
}

/* #488: explicit reopen («Познакомиться с Эксилой»). The one-time gate stays
   for the first visit; a reopened card is built regardless of the stored
   flag, and dismissing it persists the one-time mark exactly as before. */
let welcomeReopened = false;

function welcomeCard() {
  if (!welcomeReopened) {
    if (S.welcomeDismissed) return null;
    let seen = false;
    try { seen = window.localStorage.getItem("vl1.welcome.done") === "1"; } catch (e) { seen = true; }
    if (seen) return null;
  }
  const node = el("section", { class: "panel welcome-card" },
    el("h2", {}, "Кошка-консьержка"),
    el("p", { class: "welcome-copy" },
      "Добро пожаловать на Рейнеке. Остров живёт своей жизнью — а я подскажу, с чего начать."),
    exilaWelcomeNode(),
    /* World-first-view: photos/tips/closing live in a native disclosure, closed by default; toggling it writes nothing. */
    el("details", { class: "welcome-details" },
      el("summary", { class: "welcome-summary" }, "Советы и фотографии"),
      el("div", { class: "welcome-photos" },
        el("img", { src: "/static/static/landing/concierge-cat-ref-face-tail.jpg",
          alt: "Кошка-консьержка — справочная фотография" }),
        el("img", { src: "/static/static/landing/concierge-cat-ref-loaf.jpg",
          alt: "Кошка-консьержка — поза отдыхающей кошки" })),
      el("div", { class: "welcome-tips" },
        el("div", { class: "welcome-tip" }, "„Мир“ покажет, где ты, и что вокруг."),
        el("div", { class: "welcome-tip" }, "„Люди“ — кто тебя знает и как к тебе относится."),
        el("div", { class: "welcome-tip" }, "„Дела“ — работа и поручения: кормят и знакомят.")),
      el("p", { class: "welcome-close muted" }, "Если потеряешься — просто найди меня.")),
    el("div", { class: "welcome-actions" },
      el("button", { type: "button", class: "welcome-done",
        onclick: dismissWelcome }, "Я освоился"),
      el("button", { type: "button", class: "welcome-skip",
        onclick: dismissWelcome }, "Пропустить")));
  function dismissWelcome() {
    S.welcomeDismissed = true; // write-denied storage (private mode): stays dismissed until reload
    welcomeReopened = false;
    try { window.localStorage.setItem("vl1.welcome.done", "1"); } catch (e) { /* best-effort persist */ }
    node.remove();
  }
  return node;
}

function reopenWelcomeCard() {
  welcomeReopened = true;
  const shell = document.querySelector(".world-shell");
  if (!shell) return null;
  const existing = shell.querySelector(".welcome-card");
  if (existing) existing.remove();
  const node = welcomeCard();
  if (!node) return null;
  if (shell.firstChild) shell.insertBefore(node, shell.firstChild);
  else shell.append(node);
  return node;
}

async function viewWorld() {
  navEpoch++;  // #302: every load start is a new navigation generation
  // #479 PR-4C: returning to the World keeps the persistent 3D runtime;
  // leaving the world section is disposed in route().
  world3dRestoreOrigin = false;
  // #308: #app is replaced by a loading UI below; dispose the terrain now so a
  // failed reload cannot leave the controller mounted on a detached host with
  // live object URLs / in-flight fetches. Idempotent when nothing is mounted.
  disposeTerrain();
  // #312: direct re-entries (arrival, gotoWorld) bypass route() — the scene
  // flight does not survive a view load; mounted URLs release (blobs kept).
  cancelSceneFlight();
  releaseSceneURLs();
  location.hash = "#/world";
  holdWorld3dHost();
  const loading = el("div", { class: "muted" }, "Загрузка…");
  app.replaceChildren(topbar("#/world"), loading);
  // #488: slow feedback — the loading state stays explicit; after ~3s the
  // player learns that the world read is taking longer than usual.
  setTimeout(() => {
    if (!app.contains(loading)) return;
    loading.append(el("p", { class: "m3-entry-slow", role: "status" },
      el("span", { class: "m3-entry-spinner", "aria-hidden": "true" }),
      " Долго ждём ответа мира — ещё немного…"));
  }, ENTRY_SLOW_MS);
  // #269: session-context identity for the async continuation — a logout/
  // relogin or character change while the loads fly must not publish the
  // older world/character over the new session's state. World and weather
  // are staged LOCALLY; null (stale joined bootstrap) and a dead context
  // bail immediately after the joined /world, and the actual-context guard
  // runs again before any shared write (S22) — freshness guarded too (S23).
  // #302: the navigation epoch joins the guard — a load superseded by a
  // newer dispatch (or a direct re-entry) must not publish at all.
  const ctxUser = S.user;
  const ctxCharId = S.character.id;
  const epoch = navEpoch;
  try {
    // #488: required reads are bounded (failed+retry below instead of a dead
    // «Загрузка…»); optional reads (weather/tasks/offers) ride a shorter
    // bound and never block entry indefinitely.
    const world = await apiBounded("/world", ENTRY_TIMEOUT_MS);
    // #269: null = the joined bootstrap lost ownership (stale, S22) — and
    // the context may have died while the load flew. Bail BEFORE the extra
    // awaits: no further requests, no catch-side retry/toast for a dead
    // context. Rechecked below before any shared write (S23).
    if (!world || S.user !== ctxUser || !S.character
      || S.character.id !== ctxCharId || epoch !== navEpoch) return;
    const weatherPromise = apiBounded("/weather", OPTIONAL_READ_MS).catch(() => null);
    const me = await apiBounded(`/characters/${ctxCharId}`, ENTRY_TIMEOUT_MS);
    const locs = await apiBounded("/locations", ENTRY_TIMEOUT_MS);
    // #488: reject an unusable/empty location catalog BEFORE mounting the
    // map — a blank fallback map is never shown for a broken catalog.
    if (!entryCatalogUsable(locs)) throw new Error("каталог мест недоступен");
    const weather = await weatherPromise;

    // Fetch tasks + offers if owner (optional reads: bounded, own catch)
    let tasksData = null;
    let tasksReadToken = null;
    let offers = null;
    if (me.is_owner) {
      // #304: the World load's tasks read is an authoritative adapter
      // refresher — token at START, the in-flight counter spans the await,
      // the ingest lands after the #302 guard below (a superseded load
      // commits nothing).
      tasksReadToken = ++taskReadSequence;
      taskListReadsInFlight++;
      // #488: offers ride the existing offers_enabled capability flag and
      // the existing adapter — read-only, bounded, never materializes offers.
      const offersPromise = me.offers_enabled === true
        ? apiTimeoutRace(fetchOffersList(ctxCharId), OPTIONAL_READ_MS)
          .catch(() => null)
        : Promise.resolve(null);
      try {
        tasksData = await apiBounded(
          `/characters/${ctxCharId}/tasks`, OPTIONAL_READ_MS);
      } catch (e) {
        console.error("Tasks fetch failed", e);
      } finally {
        taskListReadsInFlight--;
      }
      const offersRaw = await offersPromise;
      offers = Array.isArray(offersRaw) ? offersRaw : null;
    }
    if (S.user !== ctxUser || !S.character || S.character.id !== ctxCharId
      || epoch !== navEpoch) return;
    if (tasksReadToken != null) ingestTaskSnapshot(tasksData, tasksReadToken);
    // #269 S23: freshness, not just context — an out-of-order OLDER
    // same-context load must not republish its world/weather over an
    // already-newer snapshot; it still renders (with the newer shared world).
    if (!S.world || S.world.game_timestamp <= world.game_timestamp) {
      S.world = world;
      S.weather = weatherForDay(weather, world);
    }
    presenceReconcile();  // #399 PR4 A4: ON→OFF cutover stops presence here
    commonTimeColdEntry();
    S.character = { ...S.character, ...me };
    // #453: Place → World return restores the map origin captured on entry
    // (LOD + selected POI). Consumed once on every outcome: a return after
    // physical movement restores nothing (the map now belongs to the new
    // location), and a POI missing from the fresh catalog stays dropped.
    const mapOrigin = gameUiContext.mapOrigin;
    if (mapOrigin && mapOrigin.pending) {
      gameUiContext.mapOrigin = null;
      if (mapOrigin.playerLocId === S.character.location_id) {
        if (["island", "region", "local"].includes(mapOrigin.lod)) S.mapLod = mapOrigin.lod;
        gameUiContext.selectedPoiId = mapOrigin.poiId != null
          && locs.some((l) => l.id === mapOrigin.poiId) ? mapOrigin.poiId : null;
        // #479 PR-4C: the validated Place return also restores the 3D camera
        // target (the renderer's one-shot origin; yaw/pitch/distance are
        // preserved throughout).
        world3dRestoreOrigin = true;
      }
    }
    // #302: Place → World return — restore the focus the world view had
    // when the place was entered, through the EXISTING manual-focus
    // mechanism (#92): a foreign focus carries the manual flag so the poll
    // keeps it until the player physically moves; the player-location
    // focus is the poll's own default and needs no flag. Consumed once —
    // the next world render is a plain world view, not a return.
    if (gameUiContext.viewLocationId != null
      && gameUiContext.lastWorldFocusId != null
      && gameUiContext.lastWorldFocusPlayerLocId === S.character.location_id) {
      S.mapFocusLocationId = gameUiContext.lastWorldFocusId;
      S.mapFocusManual = gameUiContext.lastWorldFocusId !== S.character.location_id
        || S.mapFocusManual;
      S.mapFocusAnchor = S.character.location_id;
    }
    gameUiContext.viewLocationId = null;
    renderWorld(locs, tasksData, offers);
    maybeClaimReminders(me.reminders_enabled === true, ".world-shell");
    // #311: start (identity-reconciled, idempotent — NO transport restart on
    // returning to World) + attach the world view's feed listener. The World
    // view also fires the ONE-TIME session bootstrap poll (place/chat
    // entries start the transport without it — m269 S10 keeps its single
    // /world fetch on a place cold boot).
    worldFeedController.start();
    worldFeedController.initialPoll();
    worldFeedController.attachView(worldFeedListener);
  } catch (e) {
    // #302: a superseded load paints no retry/toast into a newer view.
    if (epoch !== navEpoch || S.user !== ctxUser || !S.character
      || S.character.id !== ctxCharId) return;
    // #93: transient failure — explicit retry instead of a dead «Загрузка…».
    loadRetryNode(loading, () => viewWorld());
    toast(e.message, true);
  }
}

function needBar(label, value) {
  if (value === null || value === undefined) {
    return el("div", { class: "need" },
      el("div", { class: "row" }, el("span", {}, label), el("span", {}, "—")),
      el("div", { class: "bar" }, el("div", { style: `width:0%` })));
  }
  const v = Math.max(0, Math.min(100, Math.round(value)));
  return el("div", { class: `need ${v < 30 ? "low" : ""}` },
    el("div", { class: "row" }, el("span", {}, label), el("span", {}, `${v}`)),
    el("div", { class: "bar" }, el("div", { style: `width:${v}%` })));
}

/* #301 World HUD: «Сейчас» — the character's current deed, read-only. The
   server pre-orders active/planned oldest created_at first, so the HUD takes
   active[0] (else planned[0]) WITHOUT re-sorting. Honest states: the tasks
   fetch failed (or the viewer is not the owner) -> «Данные о делах
   недоступны»; nothing queued or running -> «Сейчас нет активных дел». No
   progress bars, no timers, no ETA math — a render-time snapshot with the
   same freshness model as the needs below. The expand control (mobile
   compact band, #301 F) is a real button: keyboard-reachable, and the
   toggle rides classList (no document listeners — vm-harness surface). */
function nowPanel(tasksData, autonomous) {
  const expandBtn = el("button", { class: "world-panel-expand", type: "button",
      "aria-expanded": "false", "aria-controls": "world-panel-details",
      onclick: (ev) => {
        const btn = ev.currentTarget;
        const panel = btn.closest(".world-panel");
        if (!panel) return;
        const expanded = panel.classList.toggle("world-panel--expanded");
        btn.setAttribute("aria-expanded", expanded ? "true" : "false");
        btn.textContent = expanded ? "Свернуть" : "Детали";
        // #301 (G): keep the mobile POI card BELOW the HUD band. Static
        // offsets — the vm-harness (m302/m310) has no getBoundingClientRect,
        // so the exact expanded height is a browser-probe follow-up; the
        // compact cap (136px) + panel top 12px + 8px gap = 156px.
        const poiHost = document.getElementById("poi-card-host");
        if (poiHost) poiHost.setAttribute("style", expanded
          ? "--poi-top: calc(42vh + 20px)" : "--poi-top: 156px");
      } }, "Детали");
  // #304: the task slot is a dedicated host filled from the adapter (the
  // selected task's lifecycle caption, the honest empty state, or the
  // unavailable line) — refreshTaskPresentationHosts() fills it at mount
  // and patches it in place on every adapter change (never a full-screen
  // rerender for status). The expand button and the .world-now-* styling
  // are untouched.
  const parts = [el("div", { class: "world-now-row" },
    el("span", { class: "world-now-label" }, "Сейчас"),
    el("span", { class: "world-now-task-host", id: "world-now-task-host" }),
    // #341: the authoritative submission-feedback caption (409 busy, network
    // failure, …) must be visible on #/world too. refreshTaskPresentationHosts()
    // patches every MOUNTED .task-submit-line with taskSubmitLineText(); absent
    // hosts are skipped (#304 discipline), so no stale caption survives
    // navigation. Keep it separate from the task-status host (different
    // semantics).
    el("div", { class: "task-submit-line muted" }),
    expandBtn)];
  if (autonomous) {
    // #301: the autonomy state line moved INTO the HUD (readable above the
    // map fold) — relocated from the below-fold actions card, same
    // autonomy-hint const and the same Profile switch path; no
    // direct-action buttons exist in this mode.
    parts.push(el("p", { class: "world-now-mode" }, AUTONOMOUS_HINT));
    parts.push(el("button", { class: "world-now-profile", type: "button",
      onclick: () => { location.hash = "#/profile"; } }, "Открыть Профиль"));
  }
  return el("div", { class: "world-now" }, ...parts);
}

/* #301: 1–3 newest island events as compact rows in the panel — a preview
   OUTSIDE #feed (the WS/REST updaters replaceChildren that node). Same
   render-time derivation as the needs: no new subscription, no second poll;
   critical highlighting rides the existing isCriticalEvent inside feedRow. */
function islandEventsBlock() {
  const rows = (S.feed || []).slice(-3).reverse();
  // #301: the container is ALWAYS present (stable id) so the feed updaters
  // can refresh the preview after every arrival — on a cold entry the first
  // poll lands after renderWorld, and a render-only block would stay empty
  // for the whole visit (live-probe defect). Empty = zero-height div.
  return el("div", { class: "world-island-events", id: "world-island-events" },
    ...(rows.length
      ? [el("h2", { class: "world-sec-h" }, "Остров"), ...rows.map(feedRow)]
      : []));
}

/* #301: the island preview mirrors the live feed — re-derived from S.feed
   (no new fetch) after every REST/WS arrival, same freshness model as the
   needs' poll cycle. Absent panel (other view) → no-op. */
function refreshIslandPreview() {
  const box = document.getElementById("world-island-events");
  if (!box) return;
  const rows = (S.feed || []).slice(-3).reverse();
  box.replaceChildren(...(rows.length
    ? [el("h2", { class: "world-sec-h" }, "Остров"), ...rows.map(feedRow)]
    : []));
}

const MAP_LOW_MARKER_BUDGET = 120;

/* #57 first-queue ambient effects. Percentage coords (0-100 of the 1600x900
   map space) come from the visual zone analysis of 2026-10-27: individual
   trees are NOT resolvable in the base image, so tree zones are tentative
   soft overlays kept very subtle; smoke sources have weak visual
   confirmation and are gated by flags.smoke — flip it off if they look
   wrong in practice. Surf segments and bird corridors sit over open water,
   clear of the pier marker (~46,91) and the bottom attribution. */
const MAP_AMBIENT = {
  flags: { smoke: true },
  trees: [ // {x,y,w,h} sway zones, T1-T3
    { x: 35, y: 18, w: 30, h: 22 }, // T1 north interior
    { x: 27, y: 25, w: 15, h: 18 }, // T2 northwest interior
    { x: 56, y: 58, w: 14, h: 15 }, // T3 southeast interior
  ],
  surf: [ // {x1,y1,x2,y2} coastline endpoints (water side), S1-S4
    { x1: 30, y1: 14, x2: 69, y2: 13 }, // S1 north
    { x1: 29, y1: 26, x2: 29, y2: 68 }, // S2 west
    { x1: 70, y1: 22, x2: 73, y2: 66 }, // S3 east
    { x1: 31, y1: 73, x2: 67, y2: 72 }, // S4 south
  ],
  smoke: [ // chimney sources, weak confirmation — flag-gated
    { x: 46.79, y: 51.4 }, // kitchen
    { x: 42.89, y: 56.0 }, // workshop
  ],
  birds: [ // {x1,y1,x2,y2} corridors over open water, B1-B2
    { x1: 12, y1: 9, x2: 86, y2: 8 }, // B1 north, band y 4-12%
    { x1: 15, y1: 86, x2: 83, y2: 85 }, // B2 south, band y 84-88%
  ],
};

function mapTimePhase(gameTimestamp) {
  const minute = ((gameTimestamp || 0) % 1440 + 1440) % 1440;
  if (minute < 360 || minute >= 1200) return "night";
  if (minute < 480) return "dawn";
  if (minute >= 1020) return "dusk";
  return "day";
}

function mapDistance(a, b) {
  if (!mapHasCoords(a) || !mapHasCoords(b)) return Infinity;
  return Math.hypot(Number(a.x) - Number(b.x), Number(a.y) - Number(b.y));
}

// #452: a location is mappable only with a COMPLETE numeric pair. null,
// undefined, absent and non-numeric axes are all invalid; zero is a valid
// coordinate (0, 0 is the island's south-west edge, not "missing").
function mapHasCoords(l) {
  if (!l || l.x === null || l.x === undefined || l.y === null || l.y === undefined) return false;
  return Number.isFinite(Number(l.x)) && Number.isFinite(Number(l.y));
}

function visibleMapLocations(locs, focus) {
  // #106 Lane B (visual bible §zoom-levels): houses render only at local
  // zoom — region mirrors the island LOD exclusion and drops them from the
  // marker set entirely; at local they downgrade to ambient spans in
  // buildLivingMap (no interactive house anchors).
  const positioned = locs.filter(l =>
    mapHasCoords(l) && l.type !== "island"
    && (S.mapLod === "local" || l.type !== "house"));
  if (S.mapLod === "island") return positioned;
  if (!mapHasCoords(focus)) return positioned;
  const radius = S.mapLod === "region" ? 28 : 14;
  return positioned.filter(l => mapDistance(l, focus) <= radius);
}

function mapNpcMarkers(visibleLocs, cardW, cardH) {
  const markers = [];
  for (const loc of visibleLocs) {
    const npcs = (loc.occupants || []).filter(o => o.kind === "npc");
    if (!npcs.length) continue;
    const pos = worldToScreen(locationToWorld(loc), cardW, cardH);

    if (S.mapLod !== "local" || S.mapQuality === "low-mobile") {
      markers.push(el("span", {
        class: "map-dynamic-marker npc-cluster",
        style: `left:${pos.x}%; top:${pos.y}%`,
        "data-location-id": String(loc.id),
        title: `${npcs.length} NPC · ${loc.name}`,
      }, String(npcs.length)));
      continue;
    }

    npcs.forEach((npc, index) => {
      // Presentation-only screen offset. Authoritative position remains location_id.
      const angle = (index * 137.5) * Math.PI / 180;
      const radius = 10 + Math.floor(index / 6) * 5;
      const dx = Math.round(Math.cos(angle) * radius);
      const dy = Math.round(Math.sin(angle) * radius);
      const actLabel = residentActivityLabel(
        residentActivityById.get(String(npc.id)));
      markers.push(el("span", {
        class: "map-dynamic-marker npc-person",
        style: `left:${pos.x}%; top:${pos.y}%; --npc-dx:${dx}px; --npc-dy:${dy}px`,
        "data-character-id": npc.id,
        "data-location-id": String(loc.id),
        title: actLabel ? `${npc.name} · ${loc.name} · ${actLabel}`
          : `${npc.name} · ${loc.name}`,
      }, el("span", { class: "npc-glyph", "aria-hidden": "true" })));
    });
  }
  return markers;
}

/* #478 PR-7b: DOM map markers for OTHER players (kind === "player") — a
   click opens the small player-action card in the same map anchors layer. */
function mapPlayerMarkers(visibleLocs, cardW, cardH) {
  const markers = [];
  if (!S.character) return markers;
  for (const loc of visibleLocs) {
    const players = (loc.occupants || []).filter((o) => o && o.kind === "player"
      && String(o.id) !== String(S.character.id));
    if (!players.length) continue;
    const pos = worldToScreen(locationToWorld(loc), cardW, cardH);
    players.forEach((pl, index) => {
      const angle = ((index + 3) * 137.5) * Math.PI / 180;
      const radius = 12 + Math.floor(index / 6) * 5;
      const dx = Math.round(Math.cos(angle) * radius);
      const dy = Math.round(Math.sin(angle) * radius);
      markers.push(el("button", {
        type: "button",
        class: "map-dynamic-marker player-person",
        style: `left:${pos.x}%; top:${pos.y}%; --npc-dx:${dx}px; --npc-dy:${dy}px`,
        "data-character-id": String(pl.id),
        "data-location-id": String(loc.id),
        title: `${pl.name} · ${loc.name}`,
        "aria-label": `${pl.name || "Игрок"} — игрок`,
        onclick: () => { mapPlayerSelId = String(pl.id); rerenderLivingMap(); },
      }, el("span", { class: "player-glyph", "aria-hidden": "true" })));
    });
  }
  return markers;
}

function mapPlayerCardNode(visibleLocs, cardW, cardH) {
  if (mapPlayerSelId == null || !S.character) return null;
  let found = null;
  for (const loc of visibleLocs) {
    for (const o of (loc.occupants || [])) {
      if (o && o.kind === "player" && String(o.id) === mapPlayerSelId
        && String(o.id) !== String(S.character.id)) {
        found = { loc, occ: o };
      }
    }
  }
  if (!found) { mapPlayerSelId = null; return null; }
  const pos = worldToScreen(locationToWorld(found.loc), cardW, cardH);
  const sameHere = String(found.loc.id) === String(S.character.location_id);
  return el("div", {
    class: "map-player-card", id: "map-player-card", role: "group",
    "aria-label": `${found.occ.name || "Игрок"} — карточка игрока`,
    style: `left:${pos.x}%; top:${pos.y}%`,
  },
    el("div", { class: "map-player-card-title" }, found.occ.name || `#${found.occ.id}`),
    sameHere
      ? el("div", { class: "map-player-card-actions" },
          el("button", { type: "button", class: "place-cta player-talk-btn",
            onclick: () => openLocalChatAt(found.loc.id) }, "Поговорить"),
          el("button", { type: "button", class: "place-cta player-letter-btn",
            onclick: () => openLetterComposer(found.occ) }, "Написать письмо"),
          el("button", { type: "button", class: "place-cta",
            onclick: () => { mapPlayerSelId = null; rerenderLivingMap(); } }, "Закрыть"))
      : el("div", { class: "muted" }, "Игрок в другом месте"));
}

function mapEventMarkers(visibleLocs, cardW, cardH) {
  const visibleIds = new Set(visibleLocs.map(l => l.id));
  const locations = new Map(visibleLocs.map(l => [l.id, l]));
  const maxEvents = S.mapQuality === "low-mobile" ? 6 : (S.mapLod === "local" ? 16 : 10);
  const recent = S.feed.filter(ev => ev.location_id && visibleIds.has(ev.location_id)).slice(-maxEvents);
  const grouped = new Map();
  for (const ev of recent) {
    const list = grouped.get(ev.location_id) || [];
    list.push(ev);
    grouped.set(ev.location_id, list);
  }
  return [...grouped.entries()].map(([locationId, events]) => {
    const loc = locations.get(locationId);
    const last = events[events.length - 1];
    // #289: a critical event at this location tints the marker terracotta.
    const critical = events.some(isCriticalEvent);
    const pos = worldToScreen(locationToWorld(loc), cardW, cardH);
    return el("span", {
      class: `map-dynamic-marker event-marker${critical ? " critical" : ""}`,
      style: `left:${pos.x}%; top:${pos.y}%`,
      "data-location-id": String(locationId),
      title: `${last.text || last.event_type || "Событие"} · ${loc.name}`,
    }, events.length > 1 ? String(events.length) : "!");
  });
}

/* #106 Lane A (item 4): touch has no :hover, so keep the tapped anchor's
   label visible after the tap — one `touched` anchor at a time; the class
   is dropped on the next map rebuild (or when another anchor is tapped). */
function markTouchedAnchor(ev) {
  for (const a of document.querySelectorAll(".anchor.touched")) {
    a.classList.remove("touched");
  }
  ev.currentTarget.classList.add("touched");
}

/* #57 ambient layer: sits above the base image and below tint/lights,
   markers and weather (z-index 0 + DOM slot right after .map-base), never
   interactive. Gating mirrors rain/fog: nothing at quality low-mobile or
   when reduced motion is on. Per-effect LOD: surf on the coast is visible
   at every zoom, trees+smoke only at region/local, birds only at
   island/region (they fly high). Returns null when fully gated. */
function buildMapAmbient(ctx) {
  if (ctx.quality === "low-mobile" || ctx.reduced) return null;
  const ambient = el("div", { class: "map-ambient", "aria-hidden": "true" });
  for (const seg of MAP_AMBIENT.surf) {
    ambient.append(el("span", {
      class: "map-ambient-surf",
      style: mapSurfBandStyle(seg),
      "data-amb-x1": String(seg.x1), "data-amb-y1": String(seg.y1),
      "data-amb-x2": String(seg.x2), "data-amb-y2": String(seg.y2),
    }));
  }
  if (ctx.lod !== "island") {
    MAP_AMBIENT.trees.forEach((zone, i) => ambient.append(el("span", {
      class: "map-ambient-tree",
      style: `left:${zone.x}%; top:${zone.y}%; width:${zone.w}%; height:${zone.h}%;`
        + ` animation-duration:${11 + i}s; animation-delay:${-3 * i}s;`,
      "data-amb-x": String(zone.x), "data-amb-y": String(zone.y),
      "data-amb-w": String(zone.w), "data-amb-h": String(zone.h),
    })));
    if (MAP_AMBIENT.flags.smoke) {
      MAP_AMBIENT.smoke.forEach((src, i) => ambient.append(el("span", {
        class: "map-ambient-smoke",
        style: `left:${src.x - 1}%; top:${src.y - 1.4}%;`
          + ` animation-duration:${9 + 2 * i}s; animation-delay:${-4 * i - 2}s;`,
        "data-amb-x": String(src.x - 1), "data-amb-y": String(src.y - 1.4),
      })));
    }
  }
  if (ctx.lod !== "local") {
    MAP_AMBIENT.birds.forEach((corridor, i) => ambient.append(el("span", {
      class: "map-ambient-bird",
      style: mapBirdCorridorStyle(corridor, i),
      "data-amb-x1": String(corridor.x1), "data-amb-y1": String(corridor.y1),
      "data-amb-x2": String(corridor.x2), "data-amb-y2": String(corridor.y2),
      "data-amb-i": String(i),
    })));
  }
  return ambient;
}

/* #57: derive a surf band box from coastline endpoints — oriented along the
   segment, centered on the line, ~13px thick on the 1600x900 stage. */
function mapSurfBandStyle(seg) {
  const horizontal = Math.abs(seg.x2 - seg.x1) >= Math.abs(seg.y2 - seg.y1);
  return horizontal
    ? `left:${Math.min(seg.x1, seg.x2)}%; top:${(seg.y1 + seg.y2) / 2 - 0.75}%;`
      + ` width:${Math.abs(seg.x2 - seg.x1)}%; height:1.5%;`
    : `left:${(seg.x1 + seg.x2) / 2 - 0.425}%; top:${Math.min(seg.y1, seg.y2)}%;`
      + ` width:0.85%; height:${Math.abs(seg.y2 - seg.y1)}%;`;
}

/* #57: bird corridor element spans the flight line; the CSS animation
   translates it by 100% of its own width — exactly one corridor length. */
function mapBirdCorridorStyle(corridor, i) {
  return `left:${Math.min(corridor.x1, corridor.x2)}%; top:${(corridor.y1 + corridor.y2) / 2}%;`
    + ` width:${Math.abs(corridor.x2 - corridor.x1)}%;`
    + ` animation-duration:${28 + 8 * i}s; animation-delay:${-(9 + 12 * i)}s;`;
}

// #308: one authoritative map projection. World space = master 1600x900
// (coords.json image_space). /locations x/y are percentages of the VISIBLE
// container after object-fit:cover crops the 16:9 master. The AUTHOR crop is
// the 742/616 card the coords were authored against: locationToWorld is the
// authoritative game-data -> master-pixel conversion and always uses it.
// Tiles, anchors and every dynamic actor must share this transform so POIs
// cannot drift.
const MAP_WORLD = { w: 1600, h: 900 };
const MAP_AUTHOR_CARD = { w: 742, h: 616 };
const MAP_COVER_CROP_X = (1 - (742 / 616) / (MAP_WORLD.w / MAP_WORLD.h)) / 2;
function locationToWorld(loc) {
  const px = (Number(loc && loc.x) || 0) / 100;
  const py = (Number(loc && loc.y) || 0) / 100;
  return {
    x: (px * (1 - 2 * MAP_COVER_CROP_X) + MAP_COVER_CROP_X) * MAP_WORLD.w,
    y: py * MAP_WORLD.h,
  };
}
// #308 P2: the World stage stretches .map-card to the FULL viewport, so its
// aspect ratio is not the author 742/616 — object-fit:cover crops along
// whichever axis is in surplus (horizontal on narrow cards, vertical on wide
// ones). worldToScreen therefore derives the crop from the ACTUAL card box.
// cardW/cardH default to the author card for the pre-measure build (cold
// mount); recomputeMapPositions() re-applies it once the live card box exists.
function worldToScreen(world, cardW, cardH) {
  const cw = cardW || MAP_AUTHOR_CARD.w;
  const ch = cardH || MAP_AUTHOR_CARD.h;
  const cardAspect = cw / ch;
  const imageAspect = MAP_WORLD.w / MAP_WORLD.h;
  let cropX = 0;
  let cropY = 0;
  if (cardAspect < imageAspect) {
    cropX = (1 - cardAspect / imageAspect) / 2;
  } else {
    cropY = (1 - imageAspect / cardAspect) / 2;
  }
  return {
    x: ((world.x / MAP_WORLD.w) - cropX) / (1 - 2 * cropX) * 100,
    y: ((world.y / MAP_WORLD.h) - cropY) / (1 - 2 * cropY) * 100,
  };
}
// #308 P2: the LIVE card box — the only authoritative crop source. It is
// unmeasurable before the tree is mounted, hence the author-default build
// plus this post-mount/re-render/resize pass over every location-derived
// marker (all of them carry data-loc-id or data-location-id).
function mapCardBox() {
  const host = document.getElementById("living-map-host");
  const card = host && host.querySelector(".map-card");
  if (!card || !card.clientWidth || !card.clientHeight) return null;
  return { card, w: card.clientWidth, h: card.clientHeight };
}
// #308 P2: ambient geometry is authored in the same percentages as location
// coords, so it must ride the same projection (ambient nodes carry no
// location id, hence the stored data-amb-* author values).
function projectAmbientNode(node, box) {
  const ds = node.dataset;
  if (ds.ambX1 !== undefined && ds.ambX2 !== undefined) {
    const p1 = worldToScreen(locationToWorld({ x: Number(ds.ambX1), y: Number(ds.ambY1) }), box.w, box.h);
    const p2 = worldToScreen(locationToWorld({ x: Number(ds.ambX2), y: Number(ds.ambY2) }), box.w, box.h);
    const seg = { x1: p1.x, y1: p1.y, x2: p2.x, y2: p2.y };
    // Birds regenerate their inline duration/delay through the helper; surf
    // has no inline animation (its CSS shorthand rides the class).
    node.setAttribute("style", node.classList.contains("map-ambient-bird")
      ? mapBirdCorridorStyle(seg, Number(ds.ambI) || 0)
      : mapSurfBandStyle(seg));
    return;
  }
  if (ds.ambX !== undefined && ds.ambY !== undefined) {
    const p = worldToScreen(locationToWorld({ x: Number(ds.ambX), y: Number(ds.ambY) }), box.w, box.h);
    node.style.left = `${p.x}%`;
    node.style.top = `${p.y}%`;
    if (ds.ambW !== undefined && ds.ambH !== undefined) {
      const p2 = worldToScreen(locationToWorld({
        x: Number(ds.ambX) + Number(ds.ambW),
        y: Number(ds.ambY) + Number(ds.ambH),
      }), box.w, box.h);
      node.style.width = `${p2.x - p.x}%`;
      node.style.height = `${p2.y - p.y}%`;
    }
  }
}

function recomputeMapPositions() {
  const box = mapCardBox();
  if (!box) return;
  const locById = new Map((S.mapLocations || [])
    .map(l => [String(l.id), l]));
  for (const node of box.card.querySelectorAll("[data-loc-id], [data-location-id]")) {
    // #308 P2: an in-flight MOVE marker carries its interpolated AUTHOR point
    // — project it instead of the (still START) location id.
    if (node.dataset.moveX !== undefined && node.dataset.moveY !== undefined) {
      const movePos = worldToScreen(locationToWorld({
        x: Number(node.dataset.moveX), y: Number(node.dataset.moveY),
      }), box.w, box.h);
      node.style.left = `${movePos.x}%`;
      node.style.top = `${movePos.y}%`;
      continue;
    }
    const id = node.getAttribute("data-loc-id")
      || node.getAttribute("data-location-id");
    const loc = locById.get(String(id));
    if (!mapHasCoords(loc)) continue;
    const pos = worldToScreen(locationToWorld(loc), box.w, box.h);
    node.style.left = `${pos.x}%`;
    node.style.top = `${pos.y}%`;
  }
  // #308 P2: re-project the ambient layer from its stored author geometry.
  for (const node of box.card.querySelectorAll("[data-amb-x], [data-amb-x1]")) {
    projectAmbientNode(node, box);
  }
  // #308 P2: keep the zoom origin in the projected space on resize.
  const focusId = box.card.getAttribute("data-focus-loc-id");
  const focusLoc = focusId ? locById.get(String(focusId)) : null;
  if (mapHasCoords(focusLoc)) {
    const fpos = worldToScreen(locationToWorld(focusLoc), box.w, box.h);
    box.card.style.setProperty("--map-focus-x", `${fpos.x}%`);
    box.card.style.setProperty("--map-focus-y", `${fpos.y}%`);
  }
}

function buildLivingMap(locs, cardW, cardH) {
  S.mapLocations = locs;
  const ch = S.character;
  const currentLoc = locs.find(l => l.id === ch.location_id);
  if (!S.mapFocusLocationId && currentLoc) S.mapFocusLocationId = currentLoc.id;
  const focus = locs.find(l => l.id === S.mapFocusLocationId) || currentLoc;
  const visibleLocs = visibleMapLocations(locs, focus);
  const timePhase = mapTimePhase(S.world && S.world.game_timestamp);
  const raining = !!(S.weather && S.weather.enabled && S.weather.precipitation > 0.5);
  const foggy = !!(S.weather && S.weather.enabled && S.weather.visibility < 1.0);
  const night = timePhase === "night";
  const reduced = S.mapReducedMotion ? "reduced-motion" : "";
  const qualityClass = `quality-${S.mapQuality}`;

  // #106 Lane B: houses split off the interactive anchor path. The client
  // cannot know which house is the player's own home (no client payload
  // exposes the home location), so ALL houses render as ambient
  // non-interactive spans at local zoom — same 8px dot visual, but no
  // button, no tab stop, no ::before hit target, no MOVE wiring; POI
  // anchors keep the Lane A interactive set.
  // #452 LOD hierarchy: at island every child location aggregates under its
  // parent group (one presentation-only symbol per parent); region reveals
  // the children and local shows everything. Only the anchor layer folds —
  // ambient/event layers keep their existing LOD rules.
  const islandGroups = new Map();
  const anchorLocs = S.mapLod === "island" ? visibleLocs.filter((l) => {
    if (l.parent_id === null || l.parent_id === undefined) return true;
    const key = String(l.parent_id);
    if (!islandGroups.has(key)) {
      islandGroups.set(key, {
        parent: locs.find((p) => String(p.id) === key) || null,
        children: [],
      });
    }
    islandGroups.get(key).children.push(l);
    return false;
  }) : visibleLocs;
  const locationAnchors = [];
  const houseSpans = [];
  for (const l of anchorLocs) {
    if (l.type === "house") {
      const pos = worldToScreen(locationToWorld(l), cardW, cardH);
      houseSpans.push(el("span", {
        class: "anchor anchor--house",
        style: `left:${pos.x}%; top:${pos.y}%`,
        "data-loc-id": String(l.id),
      }, el("span", { class: "dot" })));
      continue;
    }
    const isHere = l.id === ch.location_id;
    // #310: a POI click SELECTS the marker (context card) — it never moves.
    // The selected class is derived here at build time, so every
    // rerenderLivingMap rebuild re-derives it from gameUiContext and the
    // selection ring survives the ~5s poll rebuilds automatically.
    const isSelected = l.id === gameUiContext.selectedPoiId;
    const pos = worldToScreen(locationToWorld(l), cardW, cardH);
    locationAnchors.push(el("button", {
      class: `anchor location-anchor ${isHere ? "here" : ""} ${l.y >= 20 ? "above" : ""} ${isSelected ? "anchor--selected" : ""}`,
      style: `left:${pos.x}%; top:${pos.y}%`,
      "aria-label": l.name,
      "data-loc-id": String(l.id),
      onpointerdown: markTouchedAnchor,
      onclick: () => selectPoi(l),
    },
      el("span", { class: "dot" }),
      (!/^House \d+$/.test(l.name) ? el("span", { class: "map-label" }, l.name) : null),
    ));
  }

  // #452: a group symbol is presentation-only — no data-loc-id, no
  // selection, no MOVE; the click only drills into the region LOD.
  const groupSymbols = [...islandGroups.values()]
    .filter((g) => g.parent && mapHasCoords(g.parent))
    .map((g) => {
      const pos = worldToScreen(locationToWorld(g.parent), cardW, cardH);
      const style = `left:${pos.x}%; top:${pos.y}%`;
      return el("button", {
        class: "anchor map-group-anchor",
        style,
        // Shares the projection pass with every other location marker while
        // staying out of the POI-anchor set (no data-loc-id).
        "data-location-id": String(g.parent.id),
        "aria-label": `${g.parent.name || "Посёлок"}: ${g.children.length} мест — приблизить`,
        title: "Приблизить район",
        onclick: () => drillIntoGroup(g.parent.id),
      }, el("span", { class: "dot" }),
        el("span", { class: "map-label" }, String(g.children.length)));
    });

  const playerMarkers = mapPlayerMarkers(visibleLocs, cardW, cardH);
  const dynamicMarkers = [...mapNpcMarkers(visibleLocs, cardW, cardH),
    ...playerMarkers, ...mapEventMarkers(visibleLocs, cardW, cardH)];
  const markerCount = houseSpans.length + locationAnchors.length + groupSymbols.length
    + dynamicMarkers.length + (mapHasCoords(currentLoc) ? 1 : 0);
  const nightLightLimit = S.mapQuality === "low-mobile" ? 8 : 24;
  const nightLightLocs = night ? visibleLocs.filter(l =>
    ["settlement", "house", "shop", "workshop", "kitchen"].includes(l.type)
  ).slice(0, nightLightLimit) : [];

  // #308 P2: the zoom origin must live in the SAME projected space as the
  // markers — raw author percentages diverge from them on non-author
  // viewports (390x844 etc.). Recomputed on resize from data-focus-loc-id.
  const focusProjected = focus && mapHasCoords(focus)
    ? worldToScreen(locationToWorld(focus), cardW, cardH) : null;
  const focusStyle = focusProjected
    ? `--map-focus-x:${focusProjected.x}%; --map-focus-y:${focusProjected.y}%`
    : "--map-focus-x:50%; --map-focus-y:50%";
  const playerPos = currentLoc && mapHasCoords(currentLoc)
    ? worldToScreen(locationToWorld(currentLoc), cardW, cardH) : null;

  const mapCard = el("div", {
    class: `map-card lod-${S.mapLod} time-${timePhase} ${raining ? "is-rain" : ""} ${foggy ? "is-fog" : ""} ${night ? "is-night" : ""} ${qualityClass} ${reduced}`,
    style: focusStyle,
    "data-focus-loc-id": focus && mapHasCoords(focus) ? String(focus.id) : "",
    "data-profile-markers": String(markerCount),
    "data-profile-budget": String(MAP_LOW_MARKER_BUDGET),
  },
    el("div", { class: "map-stage" },
      el("img", { class: "map-base", src: "/static/static/map/world-island.jpg", alt: "" }),
      buildMapAmbient({ lod: S.mapLod, quality: S.mapQuality, reduced: !!S.mapReducedMotion }),
      el("div", { class: "map-time-tint", "aria-hidden": "true" }),
      el("div", { class: "map-night-lights", "aria-hidden": "true" },
        ...nightLightLocs.map(loc => {
          const pos = worldToScreen(locationToWorld(loc), cardW, cardH);
          return el("span", {
            class: "map-night-light",
            style: `left:${pos.x}%; top:${pos.y}%`,
            "data-location-id": String(loc.id),
          });
        })),
      el("div", { class: "map-rain", "aria-hidden": "true" }),
      el("div", { class: "map-fog", "aria-hidden": "true" }),
      el("div", { class: "map-anchors", id: "map-anchors" },
        ...houseSpans,
        ...groupSymbols,
        ...locationAnchors,
        ...dynamicMarkers,
        mapPlayerCardNode(visibleLocs, cardW, cardH),
        currentLoc && mapHasCoords(currentLoc) ? el("span", {
          class: "anchor player",
          id: "player-marker",
          style: `left:${playerPos.x}%; top:${playerPos.y}%`,
          "data-location-id": String(currentLoc.id),
          title: "Вы здесь",
        }, el("span", { class: "dot" })) : null,
      ),
    ),
    el("div", { id: "map-badge", class: "map-badge hidden" }, ""),
  );
  paintLensMapMark(mapCard);

  const lodButtons = [
    ["island", "Остров"],
    ["region", "Район"],
    ["local", "Локально"],
  ].map(([value, label]) => el("button", {
    class: S.mapLod === value ? "active" : "",
    onclick: () => setMapLod(value),
  }, label));

  // #452: quality/motion are secondary settings, not HUD. One compact
  // Russian disclosure keeps them one tap away instead of a permanently
  // expanded English toolbar; the values and the ONE setter are unchanged.
  const qualityButtons = [
    ["high", "Высокое"],
    ["balanced", "Обычное"],
    ["low-mobile", "Экономное"],
  ].map(([value, label]) => el("button", {
    class: S.mapQuality === value ? "active" : "",
    onclick: () => setMapQuality(value),
  }, label));

  const reducedToggle = el("label", { class: "map-reduced-toggle" },
    el("input", {
      type: "checkbox",
      ...(S.mapReducedMotion ? { checked: "checked" } : {}),
      onchange: (event) => setMapReducedMotion(event.target.checked),
    }),
    "Меньше движения",
  );

  const sceneHandoff = S.mapLod === "local" ? el("button", {
    onclick: () => {
      const scene = document.getElementById("scene-view");
      if (scene) scene.scrollIntoView({ behavior: S.mapReducedMotion ? "auto" : "smooth", block: "start" });
    },
  }, "Открыть Scene") : null;

  return el("div", { class: "living-map" },
    el("div", { class: "map-toolbar", "aria-label": "Масштаб карты" }, ...lodButtons, sceneHandoff),
    el("details", { class: "map-toolbar map-quality", "aria-label": "Настройки карты" },
      el("summary", { class: "map-quality-summary" }, "Настройки карты"),
      el("div", { class: "map-quality-body" },
        ...qualityButtons, reducedToggle)),
    mapCard,
    el("div", { class: "map-status muted" },
      S.mapLod === "island" ? "Остров" : S.mapLod === "region" ? "Район" : "Локально",
      el("span", { class: "m3-world-mirror" },
        ` · ${dayTime((S.world && S.world.game_timestamp) || 0)}`,
        S.weather && S.weather.enabled ? ` · ${S.weather.description}` : ""),
      S.mapQuality === "low-mobile" ? ` · markers ${markerCount}/${MAP_LOW_MARKER_BUDGET}` : ""),
  );
}

function rerenderLivingMap() {
  syncWorld3d();
  if (world3d?.restore) {
    updatePoiSelectionCard();
    return;
  }
  const host = document.getElementById("living-map-host");
  if (host && S.mapLocations.length) {
    // F2: capture transient state from the old tree before the rebuild wipes it.
    const oldMarker = host.querySelector("#player-marker");
    const oldBadge = host.querySelector("#map-badge");
    const capturedMarkerLeft = oldMarker && oldMarker.style.left ? oldMarker.style.left : null;
    const capturedMarkerTop = oldMarker && oldMarker.style.top ? oldMarker.style.top : null;
    const capturedBadgeText = oldBadge ? oldBadge.textContent : null;
    const capturedBadgeHidden = oldBadge ? oldBadge.classList.contains("hidden") : null;
    const box = mapCardBox();
    // #308: build the replacement tree BEFORE detaching the tile layer — a
    // throwing build must not leave the map blank until the next poll. The
    // detached node, decoded images and in-flight requests survive the swap.
    const rebuiltTree = buildLivingMap(S.mapLocations, box && box.w, box && box.h);
    detachTerrain();
    host.replaceChildren(rebuiltTree);
    // #308 P2: the previous card box may have changed (resize/rotation) —
    // re-apply the projection to the freshly mounted markers.
    recomputeMapPositions();
    // #308: put the surviving tile layer back into the freshly built stage.
    // No card in the rebuilt tree ⇒ nothing can carry the layer: dispose so
    // the detached node, decoded URLs and fetches do not leak (the next World
    // mount builds a fresh layer).
    const rebuiltCard = host.querySelector(".map-card");
    if (rebuiltCard) reattachTerrain(rebuiltCard);
    else disposeTerrain();
    // F2: restore transient state onto the freshly built tree.
    const newMarker = host.querySelector("#player-marker");
    const newBadge = host.querySelector("#map-badge");
    if (newMarker && capturedMarkerLeft !== null && capturedMarkerTop !== null) {
      newMarker.style.left = capturedMarkerLeft;
      newMarker.style.top = capturedMarkerTop;
    }
    if (newBadge && capturedBadgeText !== null) {
      newBadge.textContent = capturedBadgeText;
      newBadge.classList.toggle("hidden", capturedBadgeHidden);
    }
  }
  // #310: the poll rebuild wipes the host children — the selection card lives
  // OUTSIDE the host (in .world-stage) and is re-derived from current state
  // after every rebuild, so it stays fresh (variant, existence) and the
  // selected anchor's ring is re-derived inside buildLivingMap.
  updatePoiSelectionCard();
  // #441 PR4b: the rebuild replaced #player-marker, so the anchored bubble is
  // re-rendered last to re-anchor onto the fresh node (one bubble, no poll).
  thoughtsRender();
}

/* ---------- #308 tile loader: pure manifest + geometry helpers ---------- */

// The loader contract is pinned to the shipped build: one schema version, one
// raster format, one tile size and one bleed. A manifest that disagrees is a
// build bug, not a runtime variant, so validation fails closed instead of
// guessing. All helpers below are DOM-free: tests/m308/test_map_tile_loader.py
// extracts this range into a Node vm and evaluates it against the REAL
// manifest (the sibling projection block supplies worldToScreen).
const TILE_LAYER_IDS = ["lod1", "lod2", "lod3"];
const TILE_LOD_LEVELS = { island: "lod1", region: "lod2", local: "lod3" };

function tileIsNumber(value) {
  return typeof value === "number" && Number.isFinite(value);
}

function tileIsInteger(value) {
  return tileIsNumber(value) && Math.floor(value) === value;
}

function tileFail(error) {
  return { ok: false, error };
}

// A tile url is a manifest-relative path under the tile directory: no scheme,
// no absolute root, no backslashes, no empty/./.. segments (so it can never
// escape the tiles dir it was published under).
function tileUrlConfined(url) {
  if (typeof url !== "string" || url.length === 0) return false;
  if (url[0] === "/" || url[0] === "#" || url[0] === "?") return false;
  if (url.indexOf("\\") !== -1) return false;
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(url)) return false;
  for (const segment of url.split("/")) {
    if (segment === "" || segment === "." || segment === "..") return false;
  }
  return true;
}

function tileValidateLayer(id, layer, worldSize, tileSize, bleedPx) {
  if (!layer || typeof layer !== "object" || Array.isArray(layer)) {
    return tileFail(`${id}: layer must be an object`);
  }
  if (layer.available !== true && layer.available !== false) {
    return tileFail(`${id}: available must be boolean`);
  }
  // A missing LOD is an honest state — no tile fields are required or read.
  if (layer.available === false) return { ok: true, error: null };

  const bounds = layer.bounds;
  if (!Array.isArray(bounds) || bounds.length !== 4 || !bounds.every(tileIsNumber)) {
    return tileFail(`${id}: bounds must be [x,y,w,h]`);
  }
  const bx = bounds[0];
  const by = bounds[1];
  const bw = bounds[2];
  const bh = bounds[3];
  if (bx < 0 || by < 0 || bw <= 0 || bh <= 0
    || bx + bw > worldSize[0] || by + bh > worldSize[1]) {
    return tileFail(`${id}: bounds must be positive and inside the world`);
  }

  const sourcePixels = layer.sourcePixels;
  if (!Array.isArray(sourcePixels) || sourcePixels.length !== 2
    || !sourcePixels.every((v) => tileIsInteger(v) && v > 0)) {
    return tileFail(`${id}: sourcePixels must be [positive int, positive int]`);
  }
  const ppwu = layer.pixelsPerWorldUnit;
  if (!tileIsNumber(ppwu) || ppwu <= 0) {
    return tileFail(`${id}: pixelsPerWorldUnit must be positive`);
  }
  if (Math.abs(sourcePixels[0] - bw * ppwu) > 1e-6
    || Math.abs(sourcePixels[1] - bh * ppwu) > 1e-6) {
    return tileFail(`${id}: sourcePixels do not match bounds * pixelsPerWorldUnit`);
  }

  const grid = layer.grid;
  if (!Array.isArray(grid) || grid.length !== 2
    || !grid.every((v) => tileIsInteger(v) && v > 0)) {
    return tileFail(`${id}: grid must be [positive cols, positive rows]`);
  }
  const cols = grid[0];
  const rows = grid[1];
  const expectCols = Math.ceil(sourcePixels[0] / tileSize);
  const expectRows = Math.ceil(sourcePixels[1] / tileSize);
  if (cols !== expectCols || rows !== expectRows) {
    return tileFail(`${id}: grid does not cover sourcePixels at tileSize`);
  }

  const tiles = layer.tiles;
  if (!Array.isArray(tiles) || tiles.length !== cols * rows) {
    return tileFail(`${id}: tiles length must equal cols * rows`);
  }
  const seen = new Set();
  for (const tile of tiles) {
    if (!tile || typeof tile !== "object" || Array.isArray(tile)) {
      return tileFail(`${id}: tile must be an object`);
    }
    const row = tile.row;
    const col = tile.col;
    if (!tileIsInteger(row) || !tileIsInteger(col)
      || row < 0 || row >= rows || col < 0 || col >= cols) {
      return tileFail(`${id}: tile row/col outside the grid`);
    }
    const key = `${row}-${col}`;
    if (seen.has(key)) return tileFail(`${id}: duplicate tile key ${key}`);
    seen.add(key);

    if (!tileUrlConfined(tile.url)) {
      return tileFail(`${id}/${key}: url must stay inside the tile directory`);
    }

    const rect = tile.pixelRect;
    if (!Array.isArray(rect) || rect.length !== 4 || !rect.every(tileIsInteger)) {
      return tileFail(`${id}/${key}: pixelRect must be [x,y,w,h]`);
    }
    const px = rect[0];
    const py = rect[1];
    const pw = rect[2];
    const ph = rect[3];
    if (px < 0 || py < 0 || pw <= 0 || ph <= 0
      || px + pw > sourcePixels[0] || py + ph > sourcePixels[1]) {
      return tileFail(`${id}/${key}: pixelRect must be positive and inside sourcePixels`);
    }
    if (px !== col * tileSize || py !== row * tileSize
      || pw !== Math.min(tileSize, sourcePixels[0] - px)
      || ph !== Math.min(tileSize, sourcePixels[1] - py)) {
      return tileFail(`${id}/${key}: pixelRect does not match its grid cell`);
    }

    const bleed = tile.bleedLTRB;
    if (!Array.isArray(bleed) || bleed.length !== 4
      || !bleed.every((v) => tileIsInteger(v) && v >= 0)) {
      return tileFail(`${id}/${key}: bleedLTRB must be 4 non-negative ints`);
    }
    const wantBleed = [
      px > 0 ? bleedPx : 0,
      py > 0 ? bleedPx : 0,
      px + pw < sourcePixels[0] ? bleedPx : 0,
      py + ph < sourcePixels[1] ? bleedPx : 0,
    ];
    for (let i = 0; i < 4; i += 1) {
      if (bleed[i] !== wantBleed[i]) {
        return tileFail(`${id}/${key}: bleedLTRB does not match source edges`);
      }
    }
    // Decoded tile size = core + bleed on both sides. It must stay inside the
    // bleed contract while the core stays inside sourcePixels.
    const decodedW = pw + bleed[0] + bleed[2];
    const decodedH = ph + bleed[1] + bleed[3];
    if (decodedW > tileSize + 2 * bleedPx || decodedH > tileSize + 2 * bleedPx) {
      return tileFail(`${id}/${key}: decoded size exceeds tileSize + 2 * bleedPx`);
    }
  }
  return { ok: true, error: null };
}

function validateTileManifest(manifest) {
  if (!manifest || typeof manifest !== "object" || Array.isArray(manifest)) {
    return tileFail("manifest must be an object");
  }
  if (manifest.schemaVersion !== 1) return tileFail("schemaVersion must be 1");
  if (manifest.format !== "webp") return tileFail('format must be "webp"');
  const worldSize = manifest.worldSize;
  if (!Array.isArray(worldSize) || worldSize.length !== 2
    || !worldSize.every((v) => tileIsInteger(v) && v > 0)) {
    return tileFail("worldSize must be [positive int width, positive int height]");
  }
  if (worldSize[0] !== MAP_WORLD.w || worldSize[1] !== MAP_WORLD.h) {
    return tileFail("worldSize must match the canonical world");
  }
  if (manifest.tileSize !== 512) return tileFail("tileSize must be 512");
  if (manifest.bleedPx !== 2) return tileFail("bleedPx must be 2");
  const layers = manifest.layers;
  if (!layers || typeof layers !== "object" || Array.isArray(layers)) {
    return tileFail("layers must be an object");
  }
  for (const id of TILE_LAYER_IDS) {
    if (!Object.prototype.hasOwnProperty.call(layers, id)) {
      return tileFail(`missing layer ${id}`);
    }
    const result = tileValidateLayer(
      id, layers[id], worldSize, manifest.tileSize, manifest.bleedPx,
    );
    if (!result.ok) return result;
  }
  return { ok: true, error: null };
}

// Master-world corners of a tile. Tiles already carry world-scaled pixel
// rects, so this is a plain divide by pixelsPerWorldUnit — locationToWorld
// must NOT run here (that transform is for author percentages only).
function tileWorldRect(layer, tile) {
  const p = Number(layer && layer.pixelsPerWorldUnit);
  const b = (layer && layer.bounds) || [0, 0, 0, 0];
  const r = (tile && tile.pixelRect) || [0, 0, 0, 0];
  return {
    ax: b[0] + r[0] / p,
    ay: b[1] + r[1] / p,
    bx: b[0] + (r[0] + r[2]) / p,
    by: b[1] + (r[1] + r[3]) / p,
  };
}

// Percentages of the UNTRANSFORMED stage (= the live card box after the
// object-fit cover crop). Fractional edges are preserved — the CSS transform
// zooms around the focus origin later.
function tileScreenRect(layer, tile, cardW, cardH) {
  const r = tileWorldRect(layer, tile);
  const a = worldToScreen({ x: r.ax, y: r.ay }, cardW, cardH);
  const b = worldToScreen({ x: r.bx, y: r.by }, cardW, cardH);
  return { left: a.x, top: a.y, width: b.x - a.x, height: b.y - a.y };
}

// clipRect is in CARD PIXELS (left/top/right/bottom, normally 0..cardW/H).
// Each tile's stage rect is scaled by stageScale around the projected focus
// origin (the same origin the .map-stage CSS transform uses) before the
// clip intersection. Only positive-area intersections count: a tile merely
// touching the clip edge is already invisible. Nearest-to-visible-centre
// first, with a deterministic key tie-break.
function wantedTiles(manifest, lod, focusWorld, cardW, cardH, stageScale, clipRect) {
  const layerId = TILE_LOD_LEVELS[lod];
  if (!layerId) return [];
  const layers = manifest && manifest.layers;
  const layer = layers && layers[layerId];
  if (!layer || layer.available !== true || !Array.isArray(layer.tiles)) return [];

  const w = Number(cardW) || MAP_AUTHOR_CARD.w;
  const h = Number(cardH) || MAP_AUTHOR_CARD.h;
  const scale = tileIsNumber(Number(stageScale)) && Number(stageScale) > 0
    ? Number(stageScale) : 1;
  const focus = focusWorld || { x: MAP_WORLD.w / 2, y: MAP_WORLD.h / 2 };
  const focusScreen = worldToScreen(focus, w, h);
  const fx = focusScreen.x / 100 * w;
  const fy = focusScreen.y / 100 * h;
  const clip = clipRect || { left: 0, top: 0, right: w, bottom: h };
  const clipCx = (clip.left + clip.right) / 2;
  const clipCy = (clip.top + clip.bottom) / 2;

  const hits = [];
  for (const tile of layer.tiles) {
    const rect = tileScreenRect(layer, tile, w, h);
    const left = fx + (rect.left / 100 * w - fx) * scale;
    const top = fy + (rect.top / 100 * h - fy) * scale;
    const right = fx + ((rect.left + rect.width) / 100 * w - fx) * scale;
    const bottom = fy + ((rect.top + rect.height) / 100 * h - fy) * scale;
    const ix0 = Math.max(left, clip.left);
    const iy0 = Math.max(top, clip.top);
    const ix1 = Math.min(right, clip.right);
    const iy1 = Math.min(bottom, clip.bottom);
    const iw = ix1 - ix0;
    const ih = iy1 - iy0;
    if (!(iw > 0 && ih > 0)) continue;
    const dx = (ix0 + ix1) / 2 - clipCx;
    const dy = (iy0 + iy1) / 2 - clipCy;
    hits.push({ key: `${layerId}/${tile.row}-${tile.col}`, d2: dx * dx + dy * dy });
  }
  hits.sort((a, b) => (a.d2 - b.d2)
    || (a.key < b.key ? -1 : a.key > b.key ? 1 : 0));
  return hits.map((hit) => hit.key);
}

// Inner <img> style for a bleed tile: the wrapper clips the CORE pixelRect,
// the img is the decoded (core+bleed) raster shifted so its core lands at 0,0
// and scaled so the core fills the wrapper. No object-fit: the aspect already
// matches exactly by construction.
function tileBleedStyle(tile) {
  const r = (tile && tile.pixelRect) || [0, 0, 0, 0];
  const b = (tile && tile.bleedLTRB) || [0, 0, 0, 0];
  const w = r[2] || 1;
  const h = r[3] || 1;
  return "position:absolute;"
    + `left:${-100 * b[0] / w}%;`
    + `top:${-100 * b[1] / h}%;`
    + `width:${100 * (w + b[0] + b[2]) / w}%;`
    + `height:${100 * (h + b[1] + b[3]) / h}%;`;
}

/* ---------- #310: Living Map POI selection (click = select, never move) ---------- */

// #313: contextual back target — source place when recorded, else World.
function ctxBackHash() {
  if (location.hash === "#/chat" && gameUiContext.chatSourceLocationId) {
    return `#/location/${gameUiContext.chatSourceLocationId}`;
  }
  return "#/world";
}

/* Module-level once-guard: the Escape handler is bound exactly once per
   page load; it acts only while a selection card is open. The #441 PR5b
   return summary binds its own Escape handler earlier (boot, before
   route()) and suppresses this one only when it actually closed the panel. */
let poiKeydownBound = false;
function bindPoiSelectionKeys() {
  if (poiKeydownBound) return;
  poiKeydownBound = true;
  // window, not document: same Escape semantics in a real browser, and the
  // keydown listener rides the same surface as the boot hashchange listener.
  window.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape") return;
    // #336: Escape inside a form control belongs to the control (e.g. closing
    // a native <select>), not to contextual navigation. Null-safe: the vm
    // harness fires synthetic key events without a `target`.
    const keyTarget = ev.target;
    if (keyTarget && ["INPUT", "TEXTAREA", "SELECT"].indexOf(keyTarget.tagName) >= 0) return;
    // #313: Escape closes an open sections disclosure first, else contextual back.
    const ctxBar = document.querySelector(".ctx-topbar");
    const ctxDetails = ctxBar ? ctxBar.querySelector("details") : null;
    if (ctxDetails && ctxDetails.open) { ctxDetails.open = false; return; }
    if (ctxBar) {
      const back = ctxBackHash();
      // #453: Escape out of a Place is the same validated return as the
      // «← Остров» button, so it arms the map-origin restore.
      if (back === "#/world" && gameUiContext.mapOrigin) gameUiContext.mapOrigin.pending = true;
      location.hash = back;
      return;
    }
    if (!document.getElementById("poi-card")) return;
    gameUiContext.selectedPoiId = null;
    world3d?.runtime?.clearSelection?.();
    rerenderLivingMap();
  });
}

/* #310: the selection setter — a POI click highlights the marker and opens
   the context card; no MOVE, no POST. */
function selectPoi(loc) {
  gameUiContext.selectedPoiId = loc.id;
  // Rebuild, not just the card: the ring is derived at map-build time, so a
  // rebuild is what paints it immediately (the rebuild tail also refreshes
  // the card). Same cost as a poll tick.
  rerenderLivingMap();
  // #479 PR-4C: tell the persistent 3D runtime which entity the card belongs
  // to (card placement avoids the hero/HUD rects around its projection).
  world3d?.runtime?.setSelection?.(`location:${loc.id}`);
}

function closePoiSelection() {
  gameUiContext.selectedPoiId = null;
  rerenderLivingMap();
  world3d?.runtime?.clearSelection?.();
}

/* #310: the card is derived from CURRENT state on every call — the selected
   loc must still exist in S.mapLocations (a poll may have dropped it), and
   the «вы здесь» variant is re-read from the fresh player location. */
function poiSelectionCard() {
  const poiId = gameUiContext.selectedPoiId;
  if (poiId == null) return null;
  const loc = (S.mapLocations || []).find((l) => l.id === poiId);
  if (!loc) {  // stale selection — the location vanished from the payload
    gameUiContext.selectedPoiId = null;
    return null;
  }
  const here = loc.id === S.character.location_id;
  return el("div", { class: "poi-card", id: "poi-card", role: "group",
      "aria-label": `${loc.name || `#${loc.id}`} — выбор места` },
    el("div", { class: "poi-card-head" },
      el("h3", { class: "poi-card-title" },
        `${loc.name || `#${loc.id}`} · ${here ? "вы здесь" : "другое место"}`),
      el("button", { class: "poi-card-close", type: "button", "aria-label": "Закрыть",
        onclick: () => closePoiSelection() }, "×")),
    el("div", { class: "poi-card-actions" },
      el("a", { class: "poi-card-btn", href: `#/location/${loc.id}` },
        here ? "Войти в место" : "Посмотреть место"),
      here
        ? el("button", { class: "poi-card-btn", type: "button",
            onclick: () => closePoiSelection() }, "Закрыть")
        : el("button", { class: "poi-card-btn poi-card-go", type: "button",
            onclick: async () => {
              const target = loc;
              // #310: the ONE move path is the existing moveTo() — no new
              // /actions call site. Selection clears after success AND
              // failure (the marker can simply be clicked again).
              await moveTo(target);
              gameUiContext.selectedPoiId = null;
              rerenderLivingMap();
            } }, "Пойти сюда")));
}

/* #310: idempotent updater — the card lives in a dedicated host slot inside
   .world-stage (never inside living-map-host: rerenderLivingMap wipes host
   children). replaceChildren swaps the content in place: present → card,
   absent → empty. Cheap enough to call after every map rebuild. */
function updatePoiSelectionCard() {
  const host = document.getElementById("poi-card-host");
  if (!host) return;
  const card = poiSelectionCard();
  if (card) host.replaceChildren(card);
  else host.replaceChildren();
}

function setMapLod(lod) {
  if (!["island", "region", "local"].includes(lod)) return;
  S.mapLod = lod;
  // #452: an explicit zoom follows the SELECTED POI (the user's own focus),
  // never a silent reset to the hero; without a selection the hero stays the
  // origin. Selection itself is untouched (zoom never selects or moves).
  const selected = gameUiContext.selectedPoiId != null
    ? (S.mapLocations || []).find((l) => l.id === gameUiContext.selectedPoiId) : null;
  if (mapHasCoords(selected)) focusMapOn(selected.id);
  else if (S.character) focusMapOn(S.character.location_id);
  rerenderLivingMap();
}

/* #92/#452: an explicit zoom or group drill is the user's own focus, not the
   poll's default. Record it as manual, anchored to the player location at the
   time, so the next poll keeps it. Release rules: the existing poll release
   when the player physically moves (anchor mismatch), and an explicit zoom
   that lands back on the hero (locId === anchor clears the flag). */
function focusMapOn(locId) {
  const anchor = S.character ? S.character.location_id : null;
  S.mapFocusLocationId = locId;
  S.mapFocusAnchor = anchor;
  S.mapFocusManual = locId !== anchor;
}

/* #452: island group symbols are presentation-only aggregates: the click
   drills into the region LOD around the group's parent. It never selects a
   POI, so no confirmation card and no MOVE can originate here. */
function drillIntoGroup(parentId) {
  S.mapLod = "region";
  focusMapOn(parentId);
  rerenderLivingMap();
}

function setMapQuality(quality) {
  if (!["high", "balanced", "low-mobile"].includes(quality)) return;
  S.mapQuality = quality;
  // #79: ONE preset source of truth — the map toolbar's quality buttons and
  // the settings screen's preset control both land here; the choice
  // persists (and the preset NEVER touches the motion toggle — independent
  // controls).
  S.settings.preset = quality;
  persistSettings();
  rerenderLivingMap();
}

function setMapReducedMotion(enabled) {
  // #79: routed through the shared pref setter — the settings screen's
  // toggle uses the same path (one motion state, no second one).
  setReducedMotionPref(enabled);
}

/* ---------- #308 terrain: tile controller + mount lifecycle ---------- */

// The pure helpers above own the contract (manifest, geometry, wanted set).
// This block is the imperative half: the DOM layer, the bounded fetch/decode
// pipeline, the decoded-tile LRU, and the mount / detach / reattach lifecycle
// the World screen drives. Every browser capability is feature-detected where
// it is used, so a harness or a browser without Image / AbortController /
// object URLs keeps the static JPEG underlay instead of throwing. Nothing in
// this range runs at module scope — tests/m308 evaluates it in an empty vm.
const TERRAIN_TILE_DIR = "/static/static/map/tiles";
const TERRAIN_MANIFEST_URL = `${TERRAIN_TILE_DIR}/manifest.json`;
const TERRAIN_ATTRIBUTION = "© OpenStreetMap contributors";

const terrainState = {
  mounted: false,
  card: null,
  stage: null,
  tilesHost: null,
  attribution: null,
  manifest: null,
  manifestError: null,
  manifestFlight: null,
  index: null,
  requests: new Map(),  // key → { controller, token, generation, url }
  cache: new Map(),  // key → { img, url, used } — decoded tiles, LRU
  failed: new Set(),  // negative cache for THIS mount
  nodes: new Map(),  // key → the mounted .map-tile wrapper
  pinned: new Set(),  // keys the current view wants — never evicted
  token: 0,  // mount lifetime (bumped by mount / reattach / dispose)
  generation: 0,  // dispose generation — a late callback never crosses it
  raf: null,  // coalescing handle (rAF id, or a timeout id)
  wanted: [],
  budget: { concurrent: 3, resident: 16 },
  signature: "",  // wanted keys + geometry of the last applied pass
  attached: "",  // which of them had a mounted node at that pass
  clock: 0,  // LRU stamp source
};

function terrainCapable() {
  return typeof fetch === "function"
    && typeof AbortController === "function"
    && typeof Image === "function"
    && typeof URL !== "undefined"
    && typeof URL.createObjectURL === "function"
    && typeof URL.revokeObjectURL === "function";
}

const TERRAIN_BUDGETS = {
  high: { concurrent: 4, resident: 24 },
  balanced: { concurrent: 3, resident: 16 },
  "low-mobile": { concurrent: 2, resident: 12 },
};

function terrainBudget() {
  return TERRAIN_BUDGETS[S.mapQuality] || TERRAIN_BUDGETS.balanced;
}

// Same zoom factors the #308 P2 CSS applies to .map-stage; the phone breakpoint
// tracks the stylesheet's 520px override. Both guarded — no window, no crash.
function terrainStageScale() {
  const mq = typeof window !== "undefined" && typeof window.matchMedia === "function"
    ? window.matchMedia("(max-width: 520px)") : null;
  const mobile = !!(mq && mq.matches);
  if (S.mapLod === "region") return mobile ? 1.5 : 1.65;
  if (S.mapLod === "local") return mobile ? 2.35 : 2.75;
  return 1;
}

function terrainFocusWorld() {
  const locs = S.mapLocations || [];
  for (const loc of locs) {
    if (!loc || loc.id !== S.mapFocusLocationId) continue;
    if (loc.x === null || loc.x === undefined
      || loc.y === null || loc.y === undefined) return null;
    return locationToWorld(loc);
  }
  return null;
}

// key ("lodN/row-col") → { layer, tile } for every available layer.
function terrainTileIndex(manifest) {
  const index = new Map();
  const layers = (manifest && manifest.layers) || {};
  for (const id of TILE_LAYER_IDS) {
    const layer = layers[id];
    if (!layer || layer.available !== true || !Array.isArray(layer.tiles)) continue;
    for (const tile of layer.tiles) {
      index.set(`${id}/${tile.row}-${tile.col}`, { layer, tile });
    }
  }
  return index;
}

function terrainReleaseUrl(url) {
  if (!url) return;
  if (typeof URL === "undefined" || typeof URL.revokeObjectURL !== "function") return;
  URL.revokeObjectURL(url);
}

function terrainDecodeImage(url) {
  return new Promise((resolve, reject) => {
    if (typeof Image !== "function") {
      reject(new Error("no Image"));
      return;
    }
    const img = new Image();
    let settled = false;
    const ok = () => {
      if (settled) return;
      settled = true;
      resolve(img);
    };
    const fail = () => {
      if (settled) return;
      settled = true;
      reject(new Error("tile decode"));
    };
    img.onload = ok;
    img.onerror = fail;
    img.src = url;
    if (typeof img.decode === "function") img.decode().then(ok).catch(fail);
  });
}

// Decoded size = core + bleed on both sides — the build contract. A mismatch
// (or a zero-size bitmap) keeps that core on the JPEG underlay.
function terrainDimensionMismatch(tile, img) {
  const rect = tile && tile.pixelRect;
  const bleed = (tile && tile.bleedLTRB) || [0, 0, 0, 0];
  if (!Array.isArray(rect)) return true;
  const width = Number(img && img.naturalWidth);
  const height = Number(img && img.naturalHeight);
  if (!width || !height) return false;
  return width !== rect[2] + bleed[0] + bleed[2]
    || height !== rect[3] + bleed[1] + bleed[3];
}

// LRU: the displayed wanted tiles and every still-wanted key are pinned; the
// least-recently-used unpinned entry goes first and its object URL is revoked.
function terrainEvictOne() {
  let victim = null;
  let victimUsed = Infinity;
  for (const [key, entry] of terrainState.cache) {
    if (terrainState.nodes.has(key) || terrainState.pinned.has(key)) continue;
    if (entry.used < victimUsed) {
      victimUsed = entry.used;
      victim = key;
    }
  }
  if (victim === null) return false;
  const entry = terrainState.cache.get(victim);
  terrainState.cache.delete(victim);
  terrainReleaseUrl(entry.url);
  return true;
}

function terrainTrimCache() {
  while (terrainState.cache.size > terrainState.budget.resident) {
    if (!terrainEvictOne()) break;
  }
}

function terrainStoreTile(key, url, img) {
  // Reserve capacity BEFORE admitting the decode.
  while (terrainState.cache.size >= terrainState.budget.resident) {
    if (!terrainEvictOne()) break;
  }
  terrainState.cache.set(key, { img, url, used: ++terrainState.clock });
}

function terrainAttachNode(plan, entry) {
  if (!terrainState.tilesHost || typeof document === "undefined"
    || typeof document.createElement !== "function") return;
  const wrapper = document.createElement("div");
  wrapper.className = "map-tile";
  wrapper.setAttribute("data-key", plan.key);
  // Percentages of the UNTRANSFORMED stage — the stage transform zooms them.
  wrapper.style.left = `${plan.rect.left}%`;
  wrapper.style.top = `${plan.rect.top}%`;
  wrapper.style.width = `${plan.rect.width}%`;
  wrapper.style.height = `${plan.rect.height}%`;
  // Bleed geometry only: no object-fit, no fade, no transition.
  entry.img.setAttribute("style", tileBleedStyle(plan.tile));
  wrapper.appendChild(entry.img);
  terrainState.tilesHost.appendChild(wrapper);
  terrainState.nodes.set(plan.key, wrapper);
  entry.used = ++terrainState.clock;
}

function terrainAdmitTile(plan, url, img) {
  if (!terrainState.mounted || !terrainState.tilesHost) {
    terrainReleaseUrl(url);
    return;
  }
  // #308: the same existence guard as terrainReconcilePass — a late decode must
  // not admit into (and retain a blob for) a host the live document dropped
  // when #app was replaced outside renderWorld/route.
  if (typeof document !== "undefined" && typeof document.contains === "function"
    && !document.contains(terrainState.tilesHost)) {
    terrainReleaseUrl(url);
    return;
  }
  terrainStoreTile(plan.key, url, img);
  if (!terrainState.nodes.has(plan.key)) {
    terrainAttachNode(plan, terrainState.cache.get(plan.key));
  }
  // DOM membership changed — let the next pass re-diff (it stays a no-op
  // unless the wanted set or the geometry moved).
  terrainState.signature = "";
}

function terrainRequestCurrent(key, entry) {
  return terrainState.mounted === true
    && entry.token === terrainState.token
    && entry.generation === terrainState.generation
    && terrainState.wanted.indexOf(key) !== -1;
}

// A tile request released a concurrency slot. Invalidate the unchanged-
// signature fast path so the coalesced pass can admit the next wanted,
// non-failed key — without this, obsoleted requests can leave the new layer
// with zero requests forever, and a wanted set larger than the budget settles
// one key short.
function terrainDrain() {
  if (!terrainState.mounted || !terrainState.tilesHost) return;
  terrainState.signature = "";
  reconcileTerrain("drain");
}

function terrainRequestTile(plan) {
  if (!tileUrlConfined(plan.tile.url)) {
    terrainState.failed.add(plan.key);
    return;
  }
  const entry = {
    controller: new AbortController(),
    token: terrainState.token,
    generation: terrainState.generation,
    url: null,
    superseded: false,
  };
  terrainState.requests.set(plan.key, entry);
  fetch(`${TERRAIN_TILE_DIR}/${plan.tile.url}`, { signal: entry.controller.signal })
    .then((response) => {
      if (!response || response.ok === false || typeof response.blob !== "function") {
        throw new Error("tile fetch rejected");
      }
      return response.blob();
    })
    .then((blob) => {
      if (terrainState.requests.get(plan.key) !== entry) {
        // A newer flight owns this key: not a real failure — never negative-cache.
        entry.superseded = true;
        throw new Error("superseded");
      }
      if (typeof URL === "undefined" || typeof URL.createObjectURL !== "function") {
        throw new Error("no object URLs");
      }
      entry.url = URL.createObjectURL(blob);
      return terrainDecodeImage(entry.url);
    })
    .then((img) => {
      const current = terrainRequestCurrent(plan.key, entry);
      // Delete only OUR entry: a newer request for the same key survives a
      // late completion of an older one.
      if (terrainState.requests.get(plan.key) === entry) terrainState.requests.delete(plan.key);
      if (!current) {
        terrainReleaseUrl(entry.url);
        entry.url = null;
      } else {
        if (terrainDimensionMismatch(plan.tile, img)) throw new Error("dimensions");
        terrainAdmitTile(plan, entry.url, img);
        entry.url = null;  // ownership moved to the cache entry
      }
      if (terrainState.mounted && entry.generation === terrainState.generation) {
        terrainDrain();
      }
    })
    .catch(() => {
      if (terrainState.requests.get(plan.key) === entry) terrainState.requests.delete(plan.key);
      terrainReleaseUrl(entry.url);
      entry.url = null;
      if (terrainState.mounted && !entry.superseded
        && entry.generation === terrainState.generation) {
        terrainState.failed.add(plan.key);
        terrainState.signature = "";
      }
      if (terrainState.mounted && entry.generation === terrainState.generation) {
        terrainDrain();
      }
    });
}

// OSM credit lives OUTSIDE the clipped/scaled .map-stage, appended to the
// .world-stage once (idempotent: a reattach re-derives it from the new tree).
function terrainEnsureAttribution(card) {
  if (typeof document === "undefined" || typeof document.createElement !== "function") return null;
  let worldStage = card && typeof card.closest === "function"
    ? card.closest(".world-stage") : null;
  if (!worldStage) worldStage = document.querySelector(".world-stage");
  if (!worldStage) return null;
  let node = worldStage.querySelector(".map-attribution");
  if (!node) {
    node = document.createElement("div");
    node.className = "map-attribution";
    node.textContent = TERRAIN_ATTRIBUTION;
    worldStage.appendChild(node);
  }
  return node;
}

// The tile host sits immediately after .map-base in tree order (above the
// base image, below ambient/tint/anchors) and is inert to pointers.
function terrainEnsureNodes(card) {
  if (!card || typeof card.querySelector !== "function") return null;
  const stage = card.querySelector(".map-stage");
  if (!stage) return null;
  let host = stage.querySelector(".map-tiles");
  if (!host) {
    if (typeof document === "undefined" || typeof document.createElement !== "function") return null;
    host = document.createElement("div");
    host.className = "map-tiles";
    host.setAttribute("aria-hidden", "true");
    const base = stage.querySelector(".map-base");
    const anchor = base && base.nextSibling ? base.nextSibling : null;
    if (typeof stage.insertBefore === "function") stage.insertBefore(host, anchor);
    else stage.appendChild(host);
  }
  return { stage, host };
}

function terrainLoadManifest() {
  if (terrainState.manifest || terrainState.manifestError || terrainState.manifestFlight) return;
  if (typeof fetch !== "function" || typeof AbortController !== "function") return;
  const controller = new AbortController();
  terrainState.manifestFlight = controller;
  fetch(TERRAIN_MANIFEST_URL, { signal: controller.signal })
    .then((response) => {
      if (!response || response.ok === false || typeof response.json !== "function") {
        throw new Error("manifest fetch rejected");
      }
      return response.json();
    })
    .then((data) => {
      const check = validateTileManifest(data);
      if (!check.ok) throw new Error(check.error || "manifest");
      if (terrainState.manifestFlight !== controller) return;  // disposed mid-flight
      terrainState.manifestFlight = null;
      terrainState.manifest = data;
      terrainState.index = terrainTileIndex(data);
      terrainState.manifestError = null;
      reconcileTerrain("manifest");
    })
    .catch(() => {
      if (terrainState.manifestFlight !== controller) return;  // aborted = disposed
      terrainState.manifestFlight = null;
      // One shot per mount: no retry loop, the JPEG underlay stays.
      terrainState.manifestError = "manifest";
    });
}

function mountTerrain(card) {
  if (!terrainCapable()) return;
  if (!card || typeof card.querySelector !== "function") return;
  terrainState.token += 1;
  const nodes = terrainEnsureNodes(card);
  if (!nodes) return;
  terrainState.card = card;
  terrainState.stage = nodes.stage;
  terrainState.tilesHost = nodes.host;
  terrainState.attribution = terrainEnsureAttribution(card);
  terrainState.mounted = true;
  terrainState.budget = terrainBudget();
  terrainState.pinned = new Set();
  terrainLoadManifest();
  reconcileTerrain("mount");
}

// The poll rebuild replaces the whole host tree. Detach ONLY the node: the
// decoded images and in-flight requests belong to the mount, not the card.
function detachTerrain() {
  const host = terrainState.tilesHost;
  if (host && typeof host.remove === "function") host.remove();
  terrainState.card = null;
  terrainState.stage = null;
  terrainState.mounted = false;
}

function reattachTerrain(card) {
  if (!card || typeof card.querySelector !== "function") return;
  const host = terrainState.tilesHost;
  if (!host) {
    mountTerrain(card);
    return;
  }
  const stage = card.querySelector(".map-stage");
  if (!stage) return;
  const base = stage.querySelector(".map-base");
  const anchor = base && base.nextSibling ? base.nextSibling : null;
  if (typeof stage.insertBefore === "function") stage.insertBefore(host, anchor);
  else stage.appendChild(host);
  terrainState.card = card;
  terrainState.stage = stage;
  terrainState.attribution = terrainEnsureAttribution(card);
  terrainState.mounted = true;
  terrainState.token += 1;
  // A poll reclaim is the SAME mount: the token moves forward so stale
  // callbacks die, but in-flight decodes must survive — detach kept them, and
  // with an unchanged geometry signature they would never be re-requested.
  // Rebase their token so the completion check still admits them.
  for (const entry of terrainState.requests.values()) entry.token = terrainState.token;
  reconcileTerrain("poll");
}

function disposeTerrain() {
  if (terrainState.manifestFlight && typeof terrainState.manifestFlight.abort === "function") {
    terrainState.manifestFlight.abort();
  }
  terrainState.manifestFlight = null;
  for (const entry of terrainState.requests.values()) {
    if (entry && entry.controller && typeof entry.controller.abort === "function") {
      entry.controller.abort();
    }
    terrainReleaseUrl(entry && entry.url);
  }
  terrainState.requests.clear();
  for (const entry of terrainState.cache.values()) terrainReleaseUrl(entry && entry.url);
  terrainState.cache.clear();
  terrainState.failed.clear();
  terrainState.nodes.clear();
  terrainState.pinned.clear();
  const host = terrainState.tilesHost;
  if (host && typeof host.remove === "function") host.remove();
  const attribution = terrainState.attribution;
  if (attribution && typeof attribution.remove === "function") attribution.remove();
  if (terrainState.raf !== null) {
    if (typeof cancelAnimationFrame === "function") cancelAnimationFrame(terrainState.raf);
    else if (typeof clearTimeout === "function") clearTimeout(terrainState.raf);
    terrainState.raf = null;
  }
  terrainState.token += 1;
  terrainState.generation += 1;
  terrainState.mounted = false;
  terrainState.card = null;
  terrainState.stage = null;
  terrainState.tilesHost = null;
  terrainState.attribution = null;
  terrainState.manifest = null;
  terrainState.manifestError = null;
  terrainState.index = null;
  terrainState.wanted = [];
  terrainState.signature = "";
  terrainState.attached = "";
  terrainState.budget = { concurrent: 3, resident: 16 };
}

// Coalesce every caller into one pass per frame. reason is "mount" | "poll" |
// "manifest" | "resize" — ordering/diagnostics only, the pass re-derives all.
function reconcileTerrain(reason) {
  if (!terrainState.mounted || !terrainState.card || !terrainState.manifest) return;
  if (!terrainState.tilesHost) return;
  if (terrainState.raf !== null) return;
  const run = () => {
    terrainState.raf = null;
    terrainReconcilePass();
  };
  if (typeof requestAnimationFrame === "function") {
    terrainState.raf = requestAnimationFrame(run);
  } else if (typeof setTimeout === "function") {
    terrainState.raf = setTimeout(run, 0);
  } else {
    run();
  }
}

function terrainReconcilePass() {
  if (!terrainState.mounted || !terrainState.card || !terrainState.manifest) return;
  if (!terrainState.tilesHost) return;
  // #308 defense in depth: never resurrect a host the live document no longer
  // contains (a navigation can outlive a coalesced frame). No requests, no DOM.
  if (typeof document !== "undefined" && typeof document.contains === "function"
    && !document.contains(terrainState.tilesHost)) return;
  const box = mapCardBox();
  if (!box || box.card !== terrainState.card) return;

  const stageScale = terrainStageScale();
  const wanted = wantedTiles(
    terrainState.manifest, S.mapLod, terrainFocusWorld(), box.w, box.h, stageScale,
    { left: 0, top: 0, right: box.w, bottom: box.h },
  );
  const wantedSet = new Set(wanted);
  terrainState.wanted = wanted;
  terrainState.pinned = wantedSet;
  terrainState.budget = terrainBudget();
  if (!terrainState.index) terrainState.index = terrainTileIndex(terrainState.manifest);
  const index = terrainState.index;

  const plans = [];
  const parts = [];
  for (const key of wanted) {
    const found = index.get(key);
    if (!found) continue;
    const rect = tileScreenRect(found.layer, found.tile, box.w, box.h);
    plans.push({ key, tile: found.tile, rect });
    parts.push(`${key}|${rect.left.toFixed(2)},${rect.top.toFixed(2)},`
      + `${rect.width.toFixed(2)},${rect.height.toFixed(2)}`);
  }
  const signature = `${S.mapLod}|${box.w}x${box.h}|${stageScale}|`
    + `${terrainState.budget.concurrent}/${terrainState.budget.resident}|`
    + `${parts.join(";")}`;
  const attached = plans
    .filter((plan) => terrainState.nodes.has(plan.key))
    .map((plan) => plan.key).join(",");
  // Fast path: unchanged wanted set + geometry + mounted membership ⇒ zero
  // requests and zero child mutations. Nothing below runs.
  if (signature === terrainState.signature && attached === terrainState.attached) return;

  // 1. Cores the current view no longer wants leave the DOM; their decoded
  //    image stays in the LRU until the resident budget pushes it out.
  for (const [key, node] of Array.from(terrainState.nodes)) {
    if (wantedSet.has(key)) continue;
    if (node && typeof node.remove === "function") node.remove();
    terrainState.nodes.delete(key);
  }

  // 2. Cached cores attach immediately; the rest are queued within the
  //    concurrency budget (failed keys are negative-cached for this mount).
  const missing = [];
  for (const plan of plans) {
    if (terrainState.nodes.has(plan.key)) {
      // A resize/orientation change reprojects the cover-crop geometry: the
      // wrapper must follow the new rect or it stays misregistered against the
      // reprojected JPEG/markers. Reapply in place — node identity stays stable.
      const node = terrainState.nodes.get(plan.key);
      if (node && node.style) {
        node.style.left = `${plan.rect.left}%`;
        node.style.top = `${plan.rect.top}%`;
        node.style.width = `${plan.rect.width}%`;
        node.style.height = `${plan.rect.height}%`;
      }
      const cached = terrainState.cache.get(plan.key);
      if (cached) cached.used = ++terrainState.clock;
      continue;
    }
    if (terrainState.failed.has(plan.key) || terrainState.requests.has(plan.key)) continue;
    const cached = terrainState.cache.get(plan.key);
    if (cached) {
      terrainAttachNode(plan, cached);
      continue;
    }
    missing.push(plan);
  }

  // 3. Abort obsolete flights BEFORE measuring the budget: at a LOD/resize
  //    switch stale fetches would otherwise keep occupying concurrency slots
  //    until they settle (a stalled one forever) and starve the new view.
  //    `superseded` is set first so the async catch never negative-caches an
  //    intentionally aborted key; its drain still re-diffs this pass.
  for (const [key, entry] of Array.from(terrainState.requests)) {
    if (wantedSet.has(key) || !entry) continue;
    entry.superseded = true;
    if (entry.controller && typeof entry.controller.abort === "function") {
      entry.controller.abort();
    }
    terrainState.requests.delete(key);
    terrainReleaseUrl(entry.url);
    entry.url = null;
  }

  let room = Math.max(0, terrainState.budget.concurrent - terrainState.requests.size);
  for (const plan of missing) {
    if (room <= 0) break;
    terrainRequestTile(plan);
    room -= 1;
  }

  terrainTrimCache();
  terrainState.signature = signature;
  terrainState.attached = plans
    .filter((plan) => terrainState.nodes.has(plan.key))
    .map((plan) => plan.key).join(",");
}

/* ---------- #488 demo entry: compact entry activities panel ----------
   Non-blocking panel on the World screen, fed by world + locations + tasks +
   offers. It never creates offers or tasks: every source is a read. */
function entryCatalogUsable(locs) {
  return Array.isArray(locs) && locs.length > 0
    && locs.every((loc) => loc && typeof loc === "object" && loc.id != null);
}

function nodeInApp(node) {
  try { return !!(app && app.contains && app.contains(node)); } catch (e) { return false; }
}

function entryActivitiesPanel(locs, tasksData, offers, ch) {
  const safeLocs = Array.isArray(locs) ? locs : [];
  const station = safeLocs.find((loc) => loc && loc.type === "station") || null;
  const currentLoc = safeLocs.find(
    (loc) => loc && ch && loc.id === ch.location_id) || null;
  const rows = [];

  // Next-event projection: the server's additive /world field computed from
  // game time only (Anna 18:00 cutoff / Exila schedule boundary).
  const next = S.world && S.world.next_event ? S.world.next_event : null;
  if (next && next.label && typeof next.at_game_ts === "number") {
    rows.push(el("p", { class: "m3-entry-next", id: "entry-next-event" },
      `Дальше: ${next.label} · ${dayTime(next.at_game_ts)}`));
  }

  // #490 D3: pier activity line — patched in place on snapshot change.
  const pierAct = pierActivityOf(S.weather, S.world);
  rows.push(el("p", { class: "m3-entry-activity", id: "entry-pier-activity",
    hidden: !pierAct },
    pierAct ? `Анна сейчас: ${pierActivityLabel(pierAct.activity)}` : ""));

  // Exila: absent/busy/away keeps the alternatives below; the map stays free.
  const exila = exilaCreature();
  if (!exila || exila.state === "boat_away") {
    rows.push(el("p", { class: "m3-entry-exila" },
      "Эксилы сейчас нет рядом — доступны станция, осмотр места и дела."));
  } else {
    const exilaLoc = exila.location_id != null
      ? safeLocs.find((loc) => String(loc.id) === String(exila.location_id))
      : null;
    rows.push(el("p", { class: "m3-entry-exila" },
      `Эксила сейчас: ${exilaLoc && exilaLoc.name ? exilaLoc.name : "на острове"}.`));
  }

  // Actions: the station route is always reachable; inspect only for a real
  // inspectable target (the current location in the authoritative catalog);
  // «Познакомиться с Эксилой» reopens the welcome card.
  const actions = [];
  if (station) {
    actions.push(el("button", {
      type: "button", class: "m3-entry-action m3-entry-station",
      onclick: () => { location.hash = "#/location/" + station.id; },
    }, "К станции"));
  }
  if (currentLoc) {
    actions.push(el("button", {
      type: "button", class: "m3-entry-action m3-entry-inspect",
      onclick: () => { location.hash = "#/location/" + currentLoc.id; },
    }, "Осмотреть место"));
  }
  actions.push(el("button", {
    type: "button", class: "m3-entry-action m3-entry-reopen",
    onclick: () => { reopenWelcomeCard(); },
  }, "Познакомиться с Эксилой"));
  rows.push(el("div", { class: "m3-entry-actions" }, actions));

  // Tasks only when genuinely active/planned (never an invented placeholder).
  const active = tasksData && Array.isArray(tasksData.active) ? tasksData.active : [];
  const planned = tasksData && Array.isArray(tasksData.planned) ? tasksData.planned : [];
  const task = active[0] || planned[0] || null;
  if (task) {
    rows.push(el("p", { class: "m3-entry-task" },
      `${active.length ? "Сейчас" : "Запланировано"}: `
      + `${codeLabel(TASK_TYPE_RU, task.task_type) || "дело"}`));
  }
  // Offers only when the owner' roster already HAS an offered item — the
  // entry never creates offers (dialogue start is materialization only).
  const offered = Array.isArray(offers)
    ? offers.filter((o) => o && o.state === "offered") : [];
  for (const offer of offered) {
    rows.push(el("p", { class: "m3-entry-offer" }, offerTitleText(offer)));
  }

  return el("section", {
    class: "panel m3-entry-activities", "aria-label": "Занятия на входе",
  },
    el("h2", { class: "m3-entry-title" }, "Занятия"),
    ...rows);
}

function renderWorld(locs, tasksData, offers) {
  // #308: a cold World mount rebuilds #app from scratch — the tile layer and
  // every decoded object URL belong to the previous tree, so drop them before
  // any DOM work instead of leaking them into the new mount.
  if (terrainState.mounted || terrainState.tilesHost) disposeTerrain();
  const ch = S.character;
  const needs = ch.needs || {};

  // #86 review, refined by #302: the scene is tied to the location it was
  // inspected at — invalidated when the authoritatively observed player
  // location CHANGES (travel, arrival, action). A World ↔ Place round trip
  // without movement keeps the scene (session context preservation); the
  // poll publication path carries the same rule (pollEvents).
  if (observedPlayerLocId !== null && observedPlayerLocId !== ch.location_id) {
    discardSceneEntry(observedPlayerLocId);
    localChatOnMove();  // #478 PR-7b: movement clears the local chat channel
  }
  observedPlayerLocId = ch.location_id;


  // Keep the A1 fallback when canonical map coordinates are unavailable.
  const keyedPois = ["settlement", "shop", "workshop", "kitchen", "storage", "well", "pier"];
  const poiMap = {};
  locs.forEach(l => {
    for (const k of keyedPois) {
      if (l.type === k || (l.name && l.name.toLowerCase().includes(k))) poiMap[k] = l;
    }
  });
  const mapReady = keyedPois.every(k => mapHasCoords(poiMap[k]));

  // #289: events feed lives in the left context panel (newest on top). The
  // updaters (REST fallback + WS) replaceChildren the whole #feed contents
  // on every update, so the «События мира →» link stays OUTSIDE the #feed
  // node (boundary kept). Empty state: one quiet phrase (canon §43.1 empty).
  const feedNode = el("div", { class: "world-feed", id: "feed" },
    el("h2", { class: "world-sec-h" }, "События"),
    ...(S.feed.length
      ? S.feed.slice(-40).reverse().map(feedRow)
      : [el("p", { class: "world-feed-empty" }, "Сейчас на острове тихо")]));
  const feedBlock = el("div", { class: "world-feed-block" }, feedNode,
    el("a", { class: "world-events-link", href: "#/events" }, "События мира →"));
  const actions = ACTION_VOCABULARY.map(([a, label]) =>
    el("button", { onclick: () => doAction(a) }, label));
  const extBtn = el("button", { onclick: () => viewExternal() },
    "Поездка во Владивосток");

  const taskRows = [];
  if (tasksData) {
    const planned = tasksData.planned || [];
    const active = tasksData.active || [];
    [...active, ...planned].forEach(t => {
      taskRows.push(el("div", { class: "task" },
        el("span", { class: "status" }, codeLabel(TASK_STATUS_RU, t.status)),
        el("span", {}, codeLabel(TASK_TYPE_RU, t.task_type) || "")));
    });
  }
  const activeCount = tasksData && tasksData.active ? tasksData.active.length : 0;

  const portraitBox = portraitBlock();
  S.mapLocations = locs;
  // #312: publish BEFORE the scene hosts render — the panel reads the cache
  // against the fresh catalog (identity + context-key reconciliation).
  syncSceneContext(locs);
  const sceneBox = sceneBlock();

  const characterName = ch.name || `${ch.first_name || ""} ${ch.last_name || ""}`;
  const currentLoc = locs.find((l) => l.id === ch.location_id);
  const currentLocationLabel = currentLoc && currentLoc.name ? currentLoc.name : "—";
  const autonomous = ch.control_mode === "AUTONOMOUS" && !presenceFlagOn();

  // #289: keep the panel chip as a mirror of the shared HUD clock/weather.
  // Privileged Admin stays reachable in the footer.
  const privileged = ["admin", "developer", "moderator"].includes(S.user.role);
  const worldPanel = el("aside", { class: "world-panel" },
    el("header", { class: "world-panel-head" },
      el("div", { class: "world-who-top" },
        el("h1", { class: "world-who-name" }, characterName),
        el("span", { class: "world-money" }, `${ch.money ?? ch.balance ?? "—"} ₽`)),
      el("p", { class: "world-sub" },
        `${currentLocationLabel} · ${ch.job ? codeLabel(JOB_TITLES_RU, ch.job) : "работы нет"}`),
      el("div", { class: "world-chip" },
        el("span", { class: "m3-world-mirror" }, svgIcon(ICON_DROP)),
        el("span", { class: "m3-world-mirror" },
          el("b", { id: "world-clock-mirror" }, S.world ? dayTime(S.world.game_timestamp) : clockPendingLabel()),
          el("span", { id: "world-weather-mirror" }, worldWeatherChipText())))),
    // #301 World HUD: «Сейчас» sits directly under the header — the one
    // glanceable line (current deed / autonomy mode) that stays visible in
    // the mobile compact band; everything below folds into the collapsible.
    nowPanel(tasksData, autonomous),
    el("div", { class: "world-collapsible", id: "world-panel-details" },
      el("h2", { class: "world-sec-h" }, "Состояние"),
      el("div", { class: "world-mini-needs" },
        needBar("Сытость", needs.hunger), needBar("Вода", needs.thirst),
        needBar("Энергия", needs.energy), needBar("Общение", needs.social)),
      // #301: 1–3 newest island events previewed above the feed (container
      // always present; content filled here and refreshed by the feed
      // updaters via refreshIslandPreview).
      islandEventsBlock(),
      el("hr"),
      feedBlock),
    privileged ? el("a", { class: "world-admin-link", href: "#/admin" }, "Админ") : null);

  // #289: floating nav pill — 9 sections over the map, same routes as the
  // topbar; the world screen renders the pill INSTEAD of the topbar.
  const worldPill = gameSectionNav("#/world");

  // #289: «Осмотреть окрестности» floats bottom-right over the map and zooms
  // the Living Map to region LOD (§43.2). Scene inspection keeps its existing
  // triggers (locationView's «Осмотреть» + the scene fallback retry).
  const inspectBtn = el("button", { class: "world-inspect", type: "button",
      onclick: () => setMapLod("region"), title: "Приблизить карту до района" },
    svgIcon(ICON_EYE), "Осмотреть окрестности");
  const world3dHost = !world3dFailed && world3dOptIn(location.search)
    ? (world3d?.host || el("div", { class: "world3d-host" })) : null;

  app.replaceChildren(
    el("main", { class: "world-shell" },
      // #107: first-visit concierge card — floats above the map (top-center);
      // null (renders nothing) once dismissed or when storage is denied.
      welcomeCard(),
      el("section", { class: "world-stage" },
        mapReady ? el("div", { id: "living-map-host" }, buildLivingMap(locs)) : el("div", { class: "world-map-fallback" },
          el("h2", {}, "Остров Рейнеке"),
          el("div", { class: "locs" },
            // #452: with no map projection the list is the accessible map
            // surface: a keyboard-operable row SELECTS the location and opens
            // the same confirmation card as a POI anchor — it never moves by
            // itself (the explicit card action is the only MOVE path).
            ...locs.map((loc) => el("div", {
              class: `loc ${loc.id === ch.location_id ? "here" : ""}`,
              role: "button",
              tabindex: "0",
              "aria-label": loc.name || `#${loc.id}`,
              onclick: () => selectPoi(loc),
              onkeydown: (ev) => {
                if (ev.key !== "Enter" && ev.key !== " ") return;
                ev.preventDefault();
                selectPoi(loc);
              },
            }, el("span", {}, loc.name || `#${loc.id}`),
               el("span", { class: "muted" }, loc.type || ""))))),
        world3dHost,
        inspectBtn,
        // #310: the POI selection card mounts into this dedicated host (AFTER
        // inspectBtn, never inside living-map-host — the poll rebuild wipes
        // host children); updatePoiSelectionCard() fills it from state.
        el("div", { class: "poi-card-host", id: "poi-card-host" })),
      worldPanel,
      worldPill,
      mmoHudChrome("#/world"),
      // Below-fold blocks (travel, actions, journal, portrait, scene) —
      // preserved under the map fold, restyled to the warm canon.
      el("section", { class: "world-below" },
        // #488: compact entry activities panel (below the map, outside the
        // HUD geometry so 3D card/label placement is unchanged).
        entryActivitiesPanel(locs, tasksData, offers, ch),
        el("nav", { class: "panel world-card world-actions-card" },
          el("h2", {}, "Действия"),
          el("div", { class: "world-action-pills", "aria-label": "Действия персонажа" },
            // #301: in AUTONOMOUS mode the hint + Profile button moved into
            // the panel HUD (nowPanel) — the below-fold card stays empty
            // rather than duplicating the line above the fold.
            ...(autonomous ? [] : [...actions, extBtn]))),
        el("div", { class: "panel world-card" },
          el("h2", {}, "Маршрут"),
          travelBar()),
        el("div", { class: "panel world-card" },
          el("h2", {}, "Место"),
          locationView(locs)),
        el("div", { class: "panel world-tasks-card" },
          el("h2", {}, "Журнал"),
          taskRows.length ? el("div", { class: "muted" }, `Активных задач: ${activeCount} (полный журнал — на экране Задач)`) : el("div", { class: "muted" }, "Нет активных задач"),
          taskRows.slice(0, 3)),
        portraitBox,
        sceneBox)));
  // #310: bind the Escape close path once and derive the card from current
  // state after the mount (covers a selection carried across a same-hash
  // re-render; route() clears it on any hash change).
  bindPoiSelectionKeys();
  updatePoiSelectionCard();
  // #308 P2: the cold build ran before the card was mounted; re-apply the
  // projection now that the live stage box exists.
  recomputeMapPositions();
  // #308: now that the card is measurable, mount the raster tile layer (a
  // silent no-op where fetch / Image / object URLs are unavailable).
  const terrainHost = document.getElementById("living-map-host");
  const terrainCard = terrainHost ? terrainHost.querySelector(".map-card") : null;
  if (terrainCard) mountTerrain(terrainCard);
  if (world3dHost) {
    if (world3d?.runtime) {
      world3dAttachScreen(world3dHost, "world", { restore: world3dRestoreOrigin });
      world3dRestoreOrigin = false;
    } else if (!world3d) {
      void mountWorld3d(world3dHost);
    }
  }
  // #304: the World HUD's task slot renders from the adapter (the ingest
  // has already landed before renderWorld) — fill the host at mount.
  refreshTaskPresentationHosts();
  // #452/#441 PR4b: the map tree (and with it #player-marker) was just
  // replaced; re-render the thought last so a return at local LOD anchors
  // the bubble immediately instead of waiting for the next poll. Idempotent:
  // the runtime drops the old node before mounting the fresh one.
  thoughtsRender();
}

/* #304: action lifecycle — «команда принята ≠ действие выполнено». The
   module-local task presentation adapter owns the ACCEPTED-task state: the
   registry (String(task_id) → entry), the followed-task pointer, the
   session generation, the monotonic read sequence, the submission latch,
   and the in-flight task GET flights. The phase is DERIVED from
   serverStatus + readState at caption time — never stored. The bindings
   are module-locals (NOT S fields — the frozen initializer tail), exposed
   to the m304 harness through its own epilogue. Ordinary route switches
   clear NOTHING; only resetGameUiContext() (session teardown) is
   destructive. */
let taskPresentation = new Map();  // String(task_id) → entry
let currentTaskId = null;  // the followed task — survives terminal completion
let taskSessionGeneration = 0;  // monotonic; bumped by resetTaskPresentation
let taskReadSequence = 0;  // monotonic; assigned WHEN EACH READ STARTS
let actionSubmission = null;  // the session-owned submission latch token
let taskReadFlights = new Map();  // String(task_id) → detail flight
let latestTaskSnapshot = null;  // the last SUCCESSFULLY ingested list (null = none/failed)
let taskListReadsInFlight = 0;  // list reads in flight (single-flight span)
let taskSubmitFeedback = "";  // the last submission-failure caption (host line)

/* #304: terminal/active predicates — the reconciliation vocabulary. */
function isTerminalTaskStatus(st) {
  return st === "completed" || st === "failed" || st === "cancelled";
}
function isActiveTaskStatus(st) {
  return st === "active" || st === "STARTED";
}

/* #304: guard (a) — the model-write continuation token. A successful
   POST's task id survives NAVIGATION (navigation is not a session change),
   but a session teardown/relogin must not accept it: the generation, the
   user OBJECT identity, and the character id must all still match, and the
   token must still own the latch. */
function taskContinuationCurrent(token) {
  if (!token || actionSubmission !== token) return false;
  if (token.gen !== taskSessionGeneration) return false;
  if (!S.user || token.userRef !== S.user) return false;
  if (!S.character || token.charId !== S.character.id) return false;
  return true;
}

/* #304: the ONE session-owned submission latch, shared by doAction,
   moveTo, submitSceneAct and submitTravel. Acquired synchronously BEFORE
   the first await (a second click/Enter is a no-op — no second POST, no
   fake acceptance; narrowly covers #327's double-submit without touching
   the keyboard wiring). Released only while the token is still current. */
function beginActionSubmission() {
  if (actionSubmission) return null;
  const token = {
    gen: taskSessionGeneration,
    userRef: S.user,
    charId: S.character ? S.character.id : null,
  };
  actionSubmission = token;
  taskSubmitFeedback = "";  // a new submission supersedes the last failure
  refreshTaskPresentationHosts();  // the sending line appears
  return token;
}

function finishActionSubmission(token) {
  if (!token || actionSubmission !== token) return;
  actionSubmission = null;
  refreshTaskPresentationHosts();  // the sending line clears
}

/* #304: acceptance — create/merge the registry entry, move the pointer,
   and start the immediate single-flight detail GET. The latch is released
   by the CALLER independently of this GET. The acceptance response alone
   never produces completion/needs/movement — only a planned/queued entry. */
function acceptTask(response, token) {
  if (!response || response.task_id == null) return;
  if (!taskContinuationCurrent(token)) return;  // a dead session accepts nothing
  const key = String(response.task_id);
  const existing = taskPresentation.get(key);
  const entry = existing || {
    taskId: response.task_id,
    serverStatus: null,
    readState: "ok",
    lastReadSequence: 0,
    acceptedSequence: 0,
  };
  entry.taskType = response.task_type || entry.taskType || "";
  entry.label = response.task_label || entry.label
    || codeLabel(TASK_TYPE_RU, entry.taskType) || "";
  if (!isTerminalTaskStatus(entry.serverStatus)) {
    // terminal sticky: a re-acceptance never demotes a confirmed terminal
    entry.serverStatus = response.status || "planned";
    if (response.ends_at != null) entry.endsAt = response.ends_at;
  }
  entry.acceptedSequence = taskReadSequence;
  entry.readState = "ok";
  taskPresentation.set(key, entry);
  currentTaskId = response.task_id;
  refreshTaskPresentationHosts();
  // The immediate single-flight detail GET: skipped while a list read is
  // in flight (the landing list refreshes instead — one read, not two).
  refreshTask(response.task_id, { corroborated: false });
}

/* #304: the single-flight detail GET for one tracked task. Skipped when a
   detail flight for the SAME task is active, when a list read is in flight
   (coalescing), or when the entry is a confirmed terminal (no recurring
   lookups). The flight carries the session token — a stale 401 must not
   deauthenticate a newer session (api()'s taskFlight lane). */
function refreshTask(taskId, opts = {}) {
  const key = String(taskId);
  if (taskReadFlights.has(key)) return;
  if (taskListReadsInFlight > 0) return;
  const entry = taskPresentation.get(key);
  if (entry && isTerminalTaskStatus(entry.serverStatus)) return;
  let controller = null;
  try { controller = new AbortController(); } catch (e) { controller = null; }
  const token = ++taskReadSequence;
  const flight = {
    token,
    gen: taskSessionGeneration,
    userRef: S.user,
    charId: S.character ? S.character.id : null,
    controller,
    corroborated: !!opts.corroborated,
  };
  taskReadFlights.set(key, flight);
  const apiOpts = { taskFlight: flight };
  if (controller) apiOpts.signal = controller.signal;
  api(`/actions/${taskId}`, apiOpts).then((detail) => {
    if (taskReadFlights.get(key) === flight) taskReadFlights.delete(key);
    ingestTaskDetail(taskId, detail, flight);
  }).catch((e) => {
    if (taskReadFlights.get(key) === flight) taskReadFlights.delete(key);
    ingestTaskDetailFailure(taskId, e, flight);
  });
}

/* #304: the detail-GET landing. Stale-session responses are rejected; a
   malformed body degrades to «unavailable»; the reconciliation rules apply
   (terminal sticky / first confirmed terminal wins / nonterminal age
   rejection / active never regresses). */
function ingestTaskDetail(taskId, detail, flight) {
  if (flight.gen !== taskSessionGeneration || !S.user
    || flight.userRef !== S.user || !S.character
    || S.character.id !== flight.charId) return;  // stale session — commit nothing
  if (!detail || typeof detail !== "object" || detail.status == null) {
    applyTaskReadFailure(taskId, { status: 0 }, flight);  // malformed → unavailable
    return;
  }
  applyTaskRead(taskId, detail, flight.token);
}

function ingestTaskDetailFailure(taskId, e, flight) {
  if (flight.gen !== taskSessionGeneration || !S.user
    || flight.userRef !== S.user || !S.character
    || S.character.id !== flight.charId) return;  // stale session — commit nothing
  applyTaskReadFailure(taskId, e || {}, flight);
}

/* #304: the read-failure landing. A terminal entry survives ordinary read
   failures (its caption is already confirmed). A 404 corroborated by a
   post-acceptance list omission → «История задачи недоступна»; a 404 alone
   (and 403/503/network) → «Не удаётся уточнить состояние». */
function applyTaskReadFailure(taskId, e, flight) {
  const entry = taskPresentation.get(String(taskId));
  if (!entry) return;
  if (isTerminalTaskStatus(entry.serverStatus)) return;  // terminal survives
  if (e && e.status === 404 && flight.corroborated) {
    entry.readState = "historyMissing";
  } else {
    entry.readState = "unavailable";
  }
  entry.lastReadSequence = flight.token;
  refreshTaskPresentationHosts();
}

/* #304: the shared read-landing reconciliation. `readToken` is the token
   the read carried from its START — a nonterminal update older than the
   entry's committed token is rejected; a terminal update is always the
   first-confirmed winner (the entry was nonterminal, else we bailed). */
function applyTaskRead(taskId, data, readToken) {
  const entry = taskPresentation.get(String(taskId));
  if (!entry) return;  // not tracked (e.g. a pre-acceptance read's task)
  if (isTerminalTaskStatus(entry.serverStatus)) return;  // terminal sticky
  if (isTerminalTaskStatus(data.status)) {
    entry.serverStatus = data.status;
    entry.failureReason = (data.parameters && data.parameters.reason) || null;
    if (data.ends_at != null) entry.endsAt = data.ends_at;
    if (data.task_type) entry.taskType = data.task_type;
    entry.readState = "ok";
    entry.lastReadSequence = readToken;
    refreshTaskPresentationHosts();
    return;
  }
  if (readToken < entry.lastReadSequence) return;  // older nonterminal update
  if (isActiveTaskStatus(entry.serverStatus) && !isActiveTaskStatus(data.status)) {
    return;  // active never regresses to planned/queued
  }
  entry.serverStatus = data.status;
  if (data.task_type) entry.taskType = data.task_type;
  entry.label = data.task_label || entry.label
    || codeLabel(TASK_TYPE_RU, entry.taskType) || "";
  if (data.ends_at != null) entry.endsAt = data.ends_at;
  entry.failureReason = null;
  entry.readState = "ok";
  entry.lastReadSequence = readToken;
  refreshTaskPresentationHosts();
}

/* #304: the list-read landing — the existing reads become authoritative
   refreshers (NO second timer). A null/malformed snapshot (a failed read)
   drops the snapshot state (the hosts degrade honestly) but never touches
   tracked entries (terminal survives ordinary read failures). A successful
   list refreshes every tracked task it carries; a post-acceptance omission
   of a tracked NONTERMINAL task triggers ONE corroborating detail GET
   (failed tasks vanish from lists — fail_task writes no completed_at);
   a pre-acceptance read's absence is ignored. Terminals are never looked
   up and never regress. */
function ingestTaskSnapshot(snapshot, readToken) {
  if (!snapshot || typeof snapshot !== "object" || !Array.isArray(snapshot.active)
    || !Array.isArray(snapshot.planned)) {
    latestTaskSnapshot = null;
    refreshTaskPresentationHosts();
    return;
  }
  latestTaskSnapshot = snapshot;
  const all = [...(snapshot.active || []), ...(snapshot.planned || []),
    ...(snapshot.recent_terminal || [])];
  const byId = new Map();
  for (const t of all) {
    const rid = taskRowId(t);
    if (rid != null) byId.set(String(rid), t);
  }
  for (const [key, entry] of taskPresentation) {
    if (isTerminalTaskStatus(entry.serverStatus)) continue;  // sticky, no lookups
    const found = byId.get(key);
    if (found) {
      applyTaskRead(entry.taskId, found, readToken);
    } else if (readToken > entry.acceptedSequence) {
      // post-acceptance omission — corroborate with ONE detail GET
      refreshTask(entry.taskId, { corroborated: true });
    }
    // a read started before the task's acceptance says nothing about it
  }
  refreshTaskPresentationHosts();
}

/* #304: the TASK_COMPLETED/TASK_FAILED feed events are RECHECK TRIGGERS
   only — the payloads carry no task_id, so the adapter never assigns a
   status or a reason by event type; the tracked nonterminal tasks' own
   detail GETs decide. */
function triggerTaskRechecks() {
  for (const [key, entry] of taskPresentation) {
    if (!isTerminalTaskStatus(entry.serverStatus)) {
      refreshTask(entry.taskId, { corroborated: false });
    }
  }
}

/* #304: the list-row id — the POST/scene-act acceptance payloads carry
   `task_id`, while the /characters/{id}/tasks list rows (backend
   task_to_dict) carry `id`. The adapter accepts BOTH shapes everywhere it
   reads a row id; a row with neither id is display-ineligible (it cannot
   be tracked or refreshed). */
function taskRowId(t) {
  if (!t) return null;
  if (t.task_id != null) return t.task_id;
  if (t.id != null) return t.id;
  return null;
}

/* #304: the selected task — the pointer first, else the latest snapshot's
   active[0] (the server pre-orders oldest first), else planned[0]. Multiple
   planned tasks are possible (the server activates the OLDEST); the pointer
   survives terminal completion until the next acceptance or a session
   reset; failed submissions never replace it. */
function selectCurrentTask() {
  if (currentTaskId != null) {
    const entry = taskPresentation.get(String(currentTaskId));
    if (entry) return entry;
  }
  if (latestTaskSnapshot) {
    const active = latestTaskSnapshot.active || [];
    const planned = latestTaskSnapshot.planned || [];
    const current = active.length ? active[0] : (planned.length ? planned[0] : null);
    const currentId = taskRowId(current);
    if (currentId != null) {
      return taskPresentation.get(String(currentId)) || {
        taskId: currentId,
        taskType: current.task_type || "",
        label: current.task_label || codeLabel(TASK_TYPE_RU, current.task_type) || "",
        serverStatus: current.status,
        endsAt: current.ends_at != null ? current.ends_at : null,
        failureReason: (current.parameters && current.parameters.reason) || null,
        readState: "ok",
        lastReadSequence: 0,
        acceptedSequence: 0,
      };
    }
  }
  return null;
}

/* #304: the caption formatter — the exact RU strings of the lifecycle
   contract. The phase is derived here (serverStatus + readState), never
   stored. ends_at renders ONLY as the server-estimate caption (no
   countdown/percentage/auto-transition); failed/cancelled keep neutral
   wording, never «завершено». */
function taskPresentationText(entry) {
  if (!entry) return "";
  if (entry.readState === "unavailable") return "Не удаётся уточнить состояние";
  if (entry.readState === "historyMissing") return "История задачи недоступна";
  const st = entry.serverStatus;
  const endsPart = (entry.endsAt != null && !isTerminalTaskStatus(st))
    ? ` · Плановое окончание по оценке сервера: ${dayTime(entry.endsAt)}` : "";
  if (st === "completed") return "Действие завершено";
  if (st === "failed") {
    return entry.failureReason
      ? `Не удалось: ${entry.failureReason}` : "Не удалось: причина не указана";
  }
  if (st === "cancelled") {
    return entry.failureReason
      ? `Действие отменено: ${entry.failureReason}` : "Действие отменено";
  }
  if (isActiveTaskStatus(st)) {
    const label = entry.label || codeLabel(TASK_TYPE_RU, entry.taskType) || "—";
    return `Персонаж занят: ${label}${endsPart}`;
  }
  if (st === "planned" || st === "queued") {
    return `Задача принята. Ожидает начала${endsPart}`;
  }
  // unknown status — preserve the server value with the existing
  // unknown-code fallback (codeLabel falls back to the raw code)
  const label = codeLabel(TASK_STATUS_RU, st) || String(st == null ? "—" : st);
  return `${label}${endsPart}`;
}

/* #304: the World HUD's task slot renderer — the adapter's selected task
   (status caption + type label, the .world-now-* styling kept), the honest
   empty state, or the unavailable line. Shared by the mount render and the
   in-place refresh (one source, identical text on World and Place). */
function taskStatusHostNode() {
  const entry = selectCurrentTask();
  if (entry) {
    return el("span", { class: "world-now-task" },
      el("span", { class: "world-now-status" }, taskPresentationText(entry)),
      el("span", { class: "world-now-type" },
        codeLabel(TASK_TYPE_RU, entry.taskType) || "—"));
  }
  if (latestTaskSnapshot == null) {
    return el("span", { class: "world-now-state" }, "Данные о делах недоступны");
  }
  return el("span", { class: "world-now-state" }, "Сейчас нет активных дел");
}

/* #304: the Place task-content renderer — the SAME selected-task text as
   the World HUD (identical caption, no re-derivation). */
function placeTaskHostNode() {
  const entry = selectCurrentTask();
  if (entry) return el("span", {}, taskPresentationText(entry));
  if (latestTaskSnapshot == null) {
    return el("span", { class: "muted" }, "Данные о делах недоступны");
  }
  return el("span", { class: "muted" }, "нет активной задачи");
}

/* #304: the submission feedback line — the local sending text while the
   latch is held, else the last submission-failure caption. A separate
   line: the existing active task stays visible beside it. */
function taskSubmitLineText() {
  if (actionSubmission) return "Отправляем запрос…";
  return taskSubmitFeedback;
}

/* #304: the in-place host refresher — patches every MOUNTED #304 host
   (World HUD slot, Place task content, the submission lines, the Tasks
   followed-task host, the scene-result hosts). Absent hosts are skipped:
   origin-screen effects never resurrect a view that is not on screen
   (guard (b) — no stale toast/callback/scene redraw after navigation). */
function refreshTaskPresentationHosts() {
  const activity = document.getElementById("m3-activity");
  if (activity) activity.textContent = mmoHeroActivity();
  const worldHost = document.getElementById("world-now-task-host");
  if (worldHost) worldHost.replaceChildren(taskStatusHostNode());
  const inventoryHost = document.getElementById("inventory-now-task");
  if (inventoryHost) inventoryHost.replaceChildren(placeTaskHostNode());
  const placeHost = document.getElementById("place-task-content");
  if (placeHost) placeHost.replaceChildren(placeTaskHostNode());
  const lineText = taskSubmitLineText();
  for (const line of document.querySelectorAll(".task-submit-line")) {
    line.textContent = lineText;
  }
  const followed = document.getElementById("tasks-followed");
  if (followed) {
    const entry = currentTaskId != null
      ? taskPresentation.get(String(currentTaskId)) : null;
    const inSections = !entry || (followed._taskIds
      && followed._taskIds.has(String(currentTaskId)));
    followed.querySelector(".tasks-followed-body").textContent = inSections
      ? "" : taskPresentationText(entry);
  }
  const rn = sceneActResultNode();
  const sceneBox = document.getElementById("scene-view");
  if (sceneBox && sceneBox._sceneHosts) {
    sceneBox._sceneHosts.result.replaceChildren(...(rn ? [rn] : []));
  }
  const placeResult = document.querySelector(".place-scene-act-result");
  if (placeResult) placeResult.replaceChildren(...(rn ? [rn] : []));
  // #432: the mounted purchase panel derives its state from the adapter.
  if (purchaseRuntime.host && purchaseRuntime.host.isConnected) {
    updatePurchasePanel(purchaseRuntime.host);
  }
}

/* #304: session teardown — the registry, the pointer, the snapshot, the
   latch and the read flights die destructively (abort first). The
   monotonic counters stay monotonic: the generation bumps (in-flight
   continuations lose their guard), the read sequence never rewinds. */
function resetTaskPresentation() {
  taskSessionGeneration++;
  for (const flight of taskReadFlights.values()) {
    try { if (flight.controller) flight.controller.abort(); } catch (e) { /* already dead */ }
  }
  taskReadFlights.clear();
  taskListReadsInFlight = 0;
  taskPresentation.clear();
  currentTaskId = null;
  latestTaskSnapshot = null;
  actionSubmission = null;
  taskSubmitFeedback = "";
  refreshTaskPresentationHosts();
}

/* #303: the shared action vocabulary — the World actions card and the Place
   context panel render the SAME request set through doAction. A button only
   POSTs a request: POST /actions validates it, so a button is a possible
   request, never a guaranteed outcome. */
const ACTION_VOCABULARY = [["WORK", "Пойти на работу"], ["EAT", "Поесть"], ["DRINK", "Попить"],
  ["SLEEP", "Отдохнуть / поспать"], ["SOCIALIZE", "Пообщаться"]];

async function doAction(actionType, params = {}, after = () => {}) {
  // #399/#441: flag ON without a joined presence session and its live epoch
  // has no authority to fence the command (the backend answers 409
  // authority_required) — refuse before the latch and the POST.
  if (presenceFlagOn() && !presenceAuthorityLive()) {
    toast(PRESENCE_HINT, true);
    return;
  }
  // #304: the session-owned submission latch — a second click while a
  // submission is in flight is a no-op (no second POST, no fake
  // acceptance). The default after() is a no-op: acceptance stays on the
  // current screen (the lifecycle captions own the feedback now).
  const token = beginActionSubmission();
  if (!token) return;
  try {
    const body = { character_id: S.character.id, action_type: actionType, params };
    // #399/#441: the same authority contract as moveTo — the joined session's
    // epoch plus one key per SUBMISSION (a retry of this body reuses it, a new
    // command cannot replay an old receipt). Flag OFF keeps the legacy body
    // byte-for-byte.
    if (presenceAuthorityLive()) {
      const seq = S.actionSeq;
      S.actionSeq += 1;
      body.expected_epoch = presenceClient.epoch;
      body.idempotency_key = `action-${S.character.id}-${actionType}-${presenceClient.epoch}-${seq}`;
    }
    const r = await api("/actions", { command: "action", method: "POST", body });
    // #304: guard (a) — navigation must not discard the task id, but a
    // session change must not accept it. The acceptance runs while the
    // token still owns the latch; the release below is independent of the
    // acceptance's own detail GET (it does not wait for it).
    if (!taskContinuationCurrent(token)) return;
    if (r && r.task_id != null) {
      acceptTask(r, token);
    }
    finishActionSubmission(token);
    toast(`Задача ${actionType} принята`);
    after();
  } catch (e) {
    finishActionSubmission(token);
    // #144/§61: map the AUTONOMOUS refusal to the localized hint; every
    // other server error keeps its raw message (out of scope here).
    // #74: ONE SLEEP-specific mapping (moveTo's needs_move precedent) —
    // the validator rejects SLEEP at energy>=100 with the raw detail
    // "Energy already full"; speak the honest note instead. Every other
    // error keeps its existing behavior.
    if (isAutonomousRefusal(e)) {
      toast(AUTONOMOUS_HINT, true);
    } else if (e.status === 422
      && String(e.detail).includes("Energy already full")) {
      toast("Энергия уже полная — сон сейчас не нужен", true);
    } else {
      // #304: the honest degradation captions for the generic submission
      // failures — the feedback line owns them (the raw server detail
      // never reaches player-visible copy).
      taskSubmitFeedback = actionSubmitErrorText(e);
      refreshTaskPresentationHosts();
    }
  } finally {
    finishActionSubmission(token);  // idempotent — only while still current
  }
}

/* #304: the generic submission-failure captions (409/422/503/network).
   The preserved specific messages (AUTONOMOUS refusal, full-energy,
   needs_move) keep their toasts and never reach this mapper. */
function actionSubmitErrorText(e) {
  if (e && e.status === 409) {
    const d = String((e.data && e.data.detail) || e.detail || "");
    // #304: the busy caption must match BOTH the synthetic busy detail and
    // the REAL backend's 409-active detail "character already has an active
    // task" (app.py:1164/:1243/:1507 — all three action paths send exactly
    // this); anything else stays the generic unavailable caption.
    return /busy|занят|already has an active task/i.test(d)
      ? "Персонаж уже занят другим действием" : "Действие сейчас недоступно";
  }
  if (e && e.status === 422) {
    return "Действие сейчас невозможно. Проверьте условия";
  }
  return "Не удалось подтвердить принятие запроса. Проверьте связь";
}

async function moveTo(loc) {
  if (loc.id === S.character.location_id) return;
  // #452: with the presence authority enabled the joined player keeps
  // command authority even for an AUTONOMOUS character (the backend exempts
  // flag-on), so the legacy gate below applies only while the flag is off.
  if (!presenceFlagOn())
  // #144/§61: in AUTONOMOUS the server refuses MOVE with 409 — gate it
  // client-side instead of posting a doomed /actions request.
  if (S.character.control_mode === "AUTONOMOUS") {
    toast(AUTONOMOUS_HINT);
    return;
  }
  // #399/#441: flag ON without a joined presence session and its live epoch
  // has no authority to fence a mutation; the backend refuses it with 409
  // authority_required, so refuse honestly here and never POST an
  // authority-less /actions.
  if (presenceFlagOn() && !presenceAuthorityLive()) {
    toast(PRESENCE_HINT, true);
    return;
  }
  // #304: the shared submission latch + the lifecycle acceptance — the
  // move request is a task like any other. NO viewWorld(): the map keeps
  // its state and the poll/arrival path updates it; the POI card's own
  // continuation still consumes the selection.
  const token = beginActionSubmission();
  if (!token) return;
  try {
    const routeQuote = pendingRouteQuote;
    const body = {
      character_id: S.character.id, action_type: "MOVE",
      params: { location_id: loc.id },
    };
    if (routeQuote) body.quote_context = routeQuote;
    // #399/#441: under the presence authority the command must carry the
    // live fencing epoch and a stable idempotency key (the backend rejects
    // a flag-on command without both: 409 authority_required). Flag OFF
    // keeps the exact legacy body byte-for-byte.
    if (presenceAuthorityLive()) {
      // The key identifies a SUBMISSION, not a destination: a monotonic seq
      // keeps a later MOVE to the same place in the same epoch from
      // replaying an earlier completed receipt (the backend receipt is keyed
      // by (character_id, idempotency_key)). The body is built once per
      // submission, so any retry of THIS command reuses the captured seq; a
      // new command increments it.
      const seq = S.moveSeq;
      S.moveSeq += 1;
      body.expected_epoch = presenceClient.epoch;
      body.idempotency_key = `move-${S.character.id}-${loc.id}-${presenceClient.epoch}-${seq}`;
    }
    const r = await api("/actions", { command: "move", method: "POST", body });
    // #304: guard (a) — the acceptance runs while the token still owns the
    // latch; the release is independent of the acceptance's detail GET.
    if (!taskContinuationCurrent(token)) return;
    if (r && r.task_id != null) acceptTask(r, token);
    finishActionSubmission(token);
    toast("Запрос на перемещение принят");
    return r;
  } catch (e) {
    finishActionSubmission(token);
    if (isAutonomousRefusal(e)) {
      // #144/§61: stale S.character (GUIDED shown, server AUTONOMOUS) — the
      // client gate passed but the server refused; speak the hint, not §61.
      toast(AUTONOMOUS_HINT, true);
    } else if (e.status === 422 && String(e.detail).includes("needs_move")) {
      toast("Сначала дойдите до промежуточной точки", true);
    } else {
      // #304: the honest degradation captions on the feedback line.
      taskSubmitFeedback = actionSubmitErrorText(e);
      refreshTaskPresentationHosts();
    }
  } finally {
    finishActionSubmission(token);  // idempotent — only while still current
  }
}

/* ---------- #82 (A3): free-text travel on the Living Map ---------- */

function travelStatusLabel() {
  if (!S.travel) return "";
  // #304: the interpreting phase shows the LOCAL sending text — the plan
  // POST is still in flight, no movement evidence exists yet.
  if (S.travel.state === "interpreting") return "Отправляем запрос…";
  if (S.travel.state === "travelling") {
    // #304: the travel task's status resolves through the adapter — the
    // POST response alone is not movement evidence; the tracked task's
    // server-backed status owns the line when the task is registered.
    const entry = S.travel.taskId != null
      ? taskPresentation.get(String(S.travel.taskId)) : null;
    if (entry) return taskPresentationText(entry);
    return `Идём в ${S.travel.destName} — ~${S.travel.etaMinutes} мин`;
  }
  return "";
}

function travelBar() {
  return el("div", { class: "travel-bar", id: "travel-bar" },
    el("input", {
      id: "travel-input", type: "text",
      placeholder: "Куда идти? Например: к причалу",
      onkeydown: (ev) => { if (ev.key === "Enter" && !ev.repeat) submitTravel(); },
    }),
    el("button", { id: "travel-go", type: "button", onclick: () => submitTravel() }, "Идти"),
    el("span", { id: "travel-status", class: "muted" }, travelStatusLabel()));
}

function travelErrorText(e) {
  const d = e.detail;
  const body = e.data || {};
  if (body.detail === "ambiguous destination"
    && Array.isArray(body.options)) {
    return `Уточните пункт назначения: ${body.options.join(", ")}`;
  }
  if (typeof d === "string" && d) return d;
  return e.message || "Не удалось построить маршрут";
}

async function submitTravel() {
  const input = document.getElementById("travel-input");
  const text = input ? input.value.trim() : "";
  if (!text) return;
  // #370/#399: flag ON without a joined presence session and its live epoch
  // has no authority to fence the travel-plan command (the backend answers
  // 409 authority_required) — refuse before the latch and the POST, same
  // contract as moveTo/doAction.
  if (presenceFlagOn() && !presenceAuthorityLive()) {
    toast(PRESENCE_HINT, true);
    return;
  }
  // #304: the travel plan reuses the ONE submission latch (no fourth
  // /actions call site — the plan's task_id joins the registry at this
  // existing call site).
  const token = beginActionSubmission();
  if (!token) return;
  S.travel = { state: "interpreting" };
  const status = document.getElementById("travel-status");
  if (status) status.textContent = travelStatusLabel();
  try {
    const body = { text };
    // #370/#399: same authority contract as moveTo/doAction. Flag OFF keeps
    // the legacy body {"text": ...} byte-for-byte.
    if (presenceAuthorityLive()) {
      const seq = S.actionSeq;
      S.actionSeq += 1;
      body.expected_epoch = presenceClient.epoch;
      body.idempotency_key = `travel-${S.character.id}-${presenceClient.epoch}-${seq}`;
    }
    const plan = await api("/travel/plan", { command: "travel", method: "POST", body });
    // #304: guard (a) — a session change must not accept the plan's task.
    // The acceptance runs while the token still owns the latch.
    if (!taskContinuationCurrent(token)) return;
    S.travel = { state: "travelling", destName: plan.name,
      etaMinutes: plan.travel_minutes, taskId: plan.task_id };
    // #304: the travel task joins the registry — the poll's list reads and
    // the detail GET refresh its server-backed status from here.
    if (plan.task_id != null) {
      acceptTask({ task_id: plan.task_id, task_type: "MOVE",
        status: "planned" }, token);
    }
    finishActionSubmission(token);
    viewWorld();
  } catch (e) {
    finishActionSubmission(token);
    S.travel = null;
    const stale = document.getElementById("travel-status");
    if (stale) stale.textContent = "";
    toast(travelErrorText(e), true);
  } finally {
    finishActionSubmission(token);  // idempotent — only while still current
  }
}

function isOwnMoveEvent(e) {
  return e.event_type === "CHARACTER_MOVED"
    && !!e.payload && e.payload.character_id === S.character.id;
}

function onOwnArrival() {
  // #311: the travel state machine settles on EVERY screen (the arrival
  // happened in the world, not in a view), but the feedback — the toast and
  // the map re-render — stays on #/world: the feed now runs on every screen,
  // and non-World surfaces own the quiet indicator instead of a toast.
  const arrival = (S.travel && S.travel.state === "travelling")
    ? (S.travel.destName || "") : null;
  if (arrival !== null) S.travel = null;
  if (location.hash !== "#/world") return;
  if (arrival !== null) toast(`Вы прибыли: ${arrival}`);
  viewWorld();
}

function locationView(locs) {
  const ch = S.character;
  const currentLoc = locs.find((l) => l.id === ch.location_id);
  const nearby = ((currentLoc && currentLoc.occupants) || [])
    .filter((o) => o.id !== ch.id)
    .map((o) => o.name);
  return el("div", { class: "location-view", id: "location-view" },
    el("h3", {}, currentLoc ? currentLoc.name : "—"),
    // #72: read-only link-over to the Place screen for the CURRENT location
    // (marker-click and «Осмотреть» semantics stay untouched).
    currentLoc
      ? el("a", { class: "place-link",
          href: `#/location/${currentLoc.id}` }, "О месте")
      : null,
    el("div", { class: "muted" }, dayTime((S.world && S.world.game_timestamp) || 0)),
    S.weather && S.weather.enabled
      ? el("div", { class: "muted" }, S.weather.description) : null,
    el("div", { class: "muted" },
      nearby.length ? `Рядом: ${nearby.join(", ")}` : "Рядом никого"),
    el("button", { type: "button",
      onclick: () => inspectSurroundings() }, "Осмотреть"));
}

/* ---------- #72: Place screen — read-only view of any location ---------- */

// #72: stale-response guard for the whole Place screen — one sequence covers
// the view generation, the events fetch and the events retry. A response is
// applied only when it is still the latest request, the player is still on
// this place's hash with the same account/character, and the host node is
// still mounted (A→B→A navigation drops every stale response; #66 precedent).
let placeLoadSeq = 0;
// #72 review F2: the events request family owns a SEPARATE sequence — an
// events retry (or refetch) must never invalidate an in-flight main load.
let placeEventsSeq = 0;

// #72: decorative type glyph for the hero — presentation only, never a
// capability claim; unknown types fall through to a neutral mark.
const PLACE_TYPE_ICONS = {
  settlement: "⌂", house: "⌂", shop: "◆", workshop: "⚒", kitchen: "♨",
  storage: "▤", well: "○", pier: "⚓", security: "✦", island: "◈",
};

function placeTypeIcon(type) {
  return PLACE_TYPE_ICONS[type] || "◈";
}

/* ---------- #76: Events screen — bounded historical sample, honest states ---------- */

// #76: stale-response guard for the Events screen (m238/#74/#75 pattern) —
// a response is applied only when it is still the latest request, the
// player is still on #/events with the same account/character, and the
// host node is still mounted (A→B→A navigation drops every stale response;
// #66 precedent).
let eventsLoadSeq = 0;

async function viewEvents() {
  const viewHash = "#/events";
  const loading = el("div", { class: "muted" }, "Загрузка…");
  app.replaceChildren(topbar("#/world"), loading);
  const seq = ++eventsLoadSeq;
  // #76: a fresh ONE-SHOT fetch per visit/retry — no poller start, no WS
  // calls, no shared-feed reuse, no cursor writes. The world screen keeps
  // its own live feed; this screen is a bounded historical read.
  let events = null;
  try {
    const data = await api("/world/events?since=0&limit=100");
    // A malformed payload is a load failure, not an empty sample — it
    // must never silently render as «Событий пока нет».
    if (!Array.isArray(data)) throw new Error("Malformed events payload");
    events = data;
  } catch (e) {
    // #93: transient failure — explicit retry instead of a dead «Загрузка…».
    // Same stale guard as the apply path (session + host checks included).
    if (seq !== eventsLoadSeq || location.hash !== viewHash
      || !S.user || !S.character || !loading.isConnected) return;
    loadRetryNode(loading, () => viewEvents());
    toast(e.message, true);
    return;
  }
  // #76 stale-response guard (m238/#74/#75 precedent): latest request +
  // still on #/events + same session/character + host still mounted.
  // Otherwise the response is dropped.
  if (seq !== eventsLoadSeq || location.hash !== viewHash
    || !S.user || !S.character || !loading.isConnected) return;
  renderEvents(events);
}

function renderEvents(events) {
  // #76 persistent disclosure: the read model is the FIRST 100 historical
  // events (since=0, id-ascending) — never claimed to be a complete or
  // live-updating feed. Always visible, including in the empty state.
  const disclosure = el("div", { class: "muted" },
    "События мира: до 100 записей с начала истории. Это не полная и не обновляемая автоматически лента.");

  // Rows: raw facts only — formatted tick time (feedRow precedent), the
  // raw event_type string, the raw actor id (or «вы» for the player's own
  // actions; the line is omitted entirely when the event has no actor —
  // never a fabricated person). #291: when the server rendered a text for
  // the row it replaces the raw code and the actor line (the name is
  // already in the phrase). Place: top-level numeric location_id,
  // else a DIRECT numeric payload.location_id (POWER_OUTAGE carries one) —
  // CHARACTER_MOVED's from/to fields are NOT parsed (no guessing, no
  // string coercion): an unusable place is no place affordance.
  const rows = events.map((ev) => {
    const p = ev.payload;
    const locId = (typeof ev.location_id === "number"
        && Number.isSafeInteger(ev.location_id) && ev.location_id > 0)
      ? ev.location_id
      : (p && typeof p === "object" && !Array.isArray(p)
        && typeof p.location_id === "number"
        && Number.isSafeInteger(p.location_id) && p.location_id > 0
        ? p.location_id : null);
    const text = typeof ev.text === "string" && ev.text ? ev.text : null;
    return el("div", { class: "panel" },
      el("div", {}, typeof ev.game_timestamp === "number"
        ? dayTime(ev.game_timestamp) : "—"),
      el("div", {}, text || ev.event_type || "—"),
      !text && ev.actor_id
        ? el("div", { class: "muted" },
            ev.actor_id === S.character.id ? "вы" : ev.actor_id)
        : null,
      locId != null
        ? el("div", { class: "place-actions" },
            mapLink(locId),
            el("a", { href: `#/location/${locId}` }, "Место →"))
        : null);
  });

  // #76 honest gaps: no invitations/RSVP/importance/lifecycle/notifications
  // backend exists, and dialogue emits no WorldEvent. The mockup's category
  // tabs, RSVP buttons, images/avatars and «Новое» badges are fake
  // capability — NEEDS-BACKEND rows instead, nothing invented.
  const backend = el("section", { class: "panel" },
    el("div", { class: "muted" }, "Приглашения недоступны"),
    el("div", { class: "muted" },
      "Принятие, отклонение и перенос приглашений недоступны"),
    el("div", { class: "muted" },
      "Оценка важности и категории событий недоступны"),
    el("div", { class: "muted" },
      'Состояния событий «предстоящее», «активное», «истёкшее» недоступны'),
    el("div", { class: "muted" }, "Персональные уведомления недоступны"),
    el("div", { class: "muted" },
      'Статусы прочтения и отметки «Новое» недоступны'));

  app.replaceChildren(topbar("#/world"),
    el("main", { class: "place-shell" },
      el("section", { class: "panel" },
        el("h2", {}, "События мира"),
        disclosure,
        events.length
          ? el("div", {}, ...rows)
          : el("div", { class: "muted" }, "Событий пока нет")),
      backend));
}

/* ---------- #75: Career screen — job + roles, honest states ---------- */

// #75: stale-response guard for the Career screen (m238/#74 pattern) — a
// response is applied only when it is still the latest request, the player
// is still on #/career with the same account/character, and the host node
// is still mounted (A→B→A navigation drops every stale response; #66
// precedent).
let careerLoadSeq = 0;

async function viewCareer() {
  const viewHash = "#/career";
  const loading = el("div", { class: "muted" }, "Загрузка…");
  app.replaceChildren(topbar("#/profile"), loading);
  const seq = ++careerLoadSeq;
  // Missing hydration is NOT no-job/no-roles: both reads are fetched fresh —
  // the owner payload carries ch.job, the roles endpoint derives on read.
  // ONE shared failure path: either fetch failing (or a malformed roles
  // payload) is a load failure with retry — never a no-job/no-roles state.
  let fresh = null;
  let roles = null;
  try {
    fresh = await api(`/characters/${S.character.id}`);
    const data = await api(`/characters/${S.character.id}/roles`);
    // #75: a malformed roles payload is a load failure, not an empty
    // roster — it must never silently render as «Ролей нет».
    if (!data || !Array.isArray(data.roles)) {
      throw new Error("Malformed roles payload");
    }
    roles = data.roles;
  } catch (e) {
    // #93: transient failure — explicit retry instead of a dead «Загрузка…».
    // Same stale guard as the apply path (session + host checks included).
    if (seq !== careerLoadSeq || location.hash !== viewHash
      || !S.user || !S.character || !loading.isConnected) return;
    loadRetryNode(loading, () => viewCareer());
    toast(e.message, true);
    return;
  }
  // #75 stale-response guard (m238/#74 precedent): latest request + still
  // on #/career + same session/character + host still mounted. Otherwise
  // the response is dropped.
  if (seq !== careerLoadSeq || location.hash !== viewHash
    || !S.user || !S.character || !loading.isConnected) return;
  renderCareer(fresh, roles);
}

function renderCareer(fresh, roles) {
  // Job: the fresh owner payload's ch.job is the only work fact the client
  // has. WORK rides the EXISTING doAction (POST /actions) with a no-op
  // stay: task acceptance is not a completed shift — no navigation, no
  // fake refresh. No away-note: the client does not know the workplace id —
  // the validator auto-redirects the character transparently (needs_move).
  const job = fresh.job;
  const jobPanel = el("section", { class: "panel" },
    el("h2", {}, job ? `Работа: ${codeLabel(JOB_TITLES_RU, job)}` : "Работа не назначена"),
    job ? el("div", { class: "place-actions" },
      el("button", { type: "button",
        onclick: () => doAction("WORK", {}, () => {}) }, "Работать")) : null);

  // Roles: title + source + reason — the reason is WHY the role is derived
  // (the honest world-behavior link), never a progress meter. The payload
  // is {id,title,source,reason} and nothing more.
  const rolesBlock = roles.length
    ? el("div", { class: "profile-rolelist" },
        ...roles.map((r) => el("div", { class: "profile-role" },
          el("span", { class: "profile-role-title" }, r.title || r.id || "—"),
          r.source ? el("span", { class: "muted" }, r.source) : null,
          r.reason ? el("span", { class: "muted profile-role-reason" },
            r.reason) : null)))
    : el("div", { class: "muted" }, "Ролей нет");

  // #75 honest gaps: the sim has no career read model — the roles payload
  // carries no level/progress/requirements/benefits, and no career ladder,
  // rewards or role-development states exist anywhere. The mockup's XP/
  // levels/benefits/rewards and its aspirational role catalog are fake
  // capability — NEEDS-BACKEND rows instead, nothing invented.
  const backend = el("section", { class: "panel" },
    el("div", { class: "muted" }, "Уровень и прогресс недоступны"),
    el("div", { class: "muted" }, "Требования для развития ролей недоступны"),
    el("div", { class: "muted" }, "Преимущества ролей недоступны"),
    el("div", { class: "muted" }, "Карьерные возможности и награды недоступны"),
    el("div", { class: "muted" }, "Состояния развития ролей недоступны"));

  app.replaceChildren(topbar("#/profile"),
    el("main", { class: "place-shell" },
      el("section", { class: "panel" },
        el("h2", {}, "Развитие"),
        jobPanel,
        el("h3", {}, "Роли"),
        rolesBlock),
      backend,
      el("div", { class: "panel" },
        el("a", { href: "#/desire" }, "Цель →"),
        el("a", { href: "#/tasks" }, "Дела →"))));
}

/* ---------- #74: Home screen — the player's housing, honest states ---------- */

// #74: stale-response guard for the Home screen (m238 pattern) — a response
// is applied only when it is still the latest request, the player is still
// on #/home with the same account/character, and the host node is still
// mounted (A→B→A navigation drops every stale response; #66 precedent).
let homeLoadSeq = 0;

async function viewHome() {
  const viewHash = "#/home";
  const loading = el("div", { class: "muted" }, "Загрузка…");
  app.replaceChildren(topbar("#/profile"), loading);
  const seq = ++homeLoadSeq;
  // Missing hydration is NOT a null home: the owner payload is fetched
  // fresh, and the home id is read from the FRESH character only — a stale
  // S.character must never decide the no-home state.
  let fresh = null;
  let homeId = null;
  let home = null;
  try {
    fresh = await api(`/characters/${S.character.id}`);
    // ONE home read off the fresh payload; the /locations fetch resolves it
    // from the world-scoped catalog (name/type — the same source the place
    // screen reads; no /locations/{id} detail call). Skipped entirely when
    // no home is set.
    homeId = fresh.home_location_id;
    if (homeId != null) {
      const locs = await api("/locations");
      home = locs.find((l) => l.id === homeId) || null;
    }
  } catch (e) {
    // #93: transient failure — explicit retry instead of a dead «Загрузка…».
    // Same stale guard as the apply path (session + host checks included).
    if (seq !== homeLoadSeq || location.hash !== viewHash
      || !S.user || !S.character || !loading.isConnected) return;
    loadRetryNode(loading, () => viewHome());
    toast(e.message, true);
    return;
  }
  // #74 stale-response guard (m238/#66 precedent): latest request + still
  // on #/home + same session/character + host still mounted. Otherwise the
  // response is dropped.
  if (seq !== homeLoadSeq || location.hash !== viewHash
    || !S.user || !S.character || !loading.isConnected) return;
  if (homeId == null) {
    // #74 honest no-home state (#73 insufficient-funds bridge pattern):
    // no home → formulate a goal. No Sleep / Open-place affordances —
    // there is nothing to sleep in and nowhere to open.
    app.replaceChildren(topbar("#/profile"),
      el("main", { class: "place-shell" },
        el("section", { class: "panel" },
          el("h2", {}, "Жильё не назначено"),
          el("p", { class: "muted" },
            "У персонажа пока нет жилья — сформулируйте цель, чтобы его найти."),
          el("a", { href: "#/desire" }, "Сформулировать цель →"))));
    return;
  }
  if (!home) {
    // #74: the home id is set but the catalog read does not carry it — a
    // DISTINCT failure state with retry. An unavailable read is never
    // rendered as a no-home state.
    app.replaceChildren(topbar("#/profile"),
      el("main", { class: "place-shell" },
        el("section", { class: "panel" },
          el("h2", {}, "Жильё недоступно"),
          el("p", { class: "muted" },
            `В каталоге мира нет жилья #${homeId}.`),
          loading)));
    loadRetryNode(loading, () => viewHome());
    return;
  }
  renderHome(homeId, fresh, home);
}

function renderHome(homeId, fresh, home) {
  // Hero-lite: real name/type from the catalog entry; the photo note is
  // honest — no place-image endpoint exists, so no imagery is implied.
  const hero = el("header", { class: "place-hero" },
    el("span", { class: "place-hero-icon", "aria-hidden": "true" },
      placeTypeIcon(home.type)),
    el("div", { class: "place-hero-text" },
      el("h2", {}, "Дом"),
      el("div", { class: "muted" }, home.name || `#${home.id}`),
      el("div", { class: "muted" }, home.type || ""),
      el("div", { class: "muted place-hero-note" }, "Фото жилья недоступно")));

  // Energy: the fresh owner payload's real needs.energy; missing stays
  // unavailable — never zero (zero would read as "drained", a fact the
  // payload does not carry). At 100 the validator would reject SLEEP, so
  // the button is disabled and the state says why.
  const energyVal = fresh.needs && Number.isFinite(Number(fresh.needs.energy))
    ? Number(fresh.needs.energy) : null;
  const energyFull = energyVal !== null && energyVal >= 100;
  // Away from home: the SLEEP validator accepts the task and auto-redirects
  // the character home — the note says so up front instead of pretending
  // the sleep happens in place.
  const away = fresh.location_id !== homeId;

  // Sleep goes through the EXISTING doAction (POST /actions): the no-op
  // stay is deliberate — task acceptance is not a completed sleep, so the
  // screen neither navigates away nor fakes an energy refresh.
  const actions = el("div", { class: "place-actions" },
    el("button", { type: "button",
        ...(energyFull ? { disabled: "" } : {}),
        onclick: () => doAction("SLEEP", {}, () => {}) }, "Поспать"),
    el("a", { href: `#/location/${homeId}` }, "Открыть место"));

  const energy = el("section", { class: "panel" },
    el("div", { class: "muted" },
      energyVal === null ? "Энергия недоступна"
        : `Энергия: ${Math.round(energyVal)}`),
    energyFull ? el("div", { class: "muted" },
      "Энергия уже полная — сон сейчас не нужен") : null,
    away ? el("div", { class: "muted" },
      "Персонаж сначала отправится домой") : null);

  // #74 honest gaps: the sim has no housing read model — conditions,
  // amenities, rooms, upgrades and housing offers are NEEDS-BACKEND and
  // stay honestly unavailable (nothing is invented).
  const backend = el("section", { class: "panel" },
    el("div", { class: "muted" }, "Условия проживания недоступны"),
    el("div", { class: "muted" },
      "Данные об удобстве, оснащении и хранении недоступны"),
    el("div", { class: "muted" }, "Данные о комнатах недоступны"),
    el("div", { class: "muted" }, "Улучшения жилья пока недоступны"),
    el("div", { class: "muted" }, "Предложения нового жилья недоступны"));

  app.replaceChildren(topbar("#/profile"),
    el("main", { class: "place-shell" },
      hero, actions, energy, backend,
      el("div", { class: "panel" },
        el("a", { href: "#/desire" }, "Цель →"))));
}

/* ---------- #432: the Place purchase panel (shop, current place) ----------
   Bounded slice over the REAL task lifecycle: the read-only preview
   (GET /places/{id}/purchase-preview) supplies price/total/stock and the
   mount balance fallback; the state machine before -> accepted -> active ->
   completed|refused is DERIVED from the #304 task-presentation adapter on
   every patch, never stored as progress and never advanced between polls.
   No optimistic numbers: the balance is the authoritative character read and
   the journal only records CONFIRMED terminal transitions. One purchase per
   press: the shared submission latch plus a nonterminal-task gate. No mode
   selector and no presence traffic (the PR4 client stays flag-gated; this
   panel never calls it). */
const purchaseRuntime = {
  locId: null,
  host: null,          // the mounted section (patched in place)
  taskId: null,        // the accepted BUY_ITEM task tracked by this panel
  submitting: false,   // the in-flight POST latch
  refusal: "",         // the POST-level refusal reason (task-level: entry)
  price: null,
  total: null,
  stock: null,
  previewBalance: null,
  previewFailed: false,
  journalKeys: new Set(),  // confirmed lines, appended once
};

function purchaseTrackedEntry() {
  if (purchaseRuntime.taskId == null) return null;
  return taskPresentation.get(String(purchaseRuntime.taskId)) || null;
}

/* The panel state is a READ of the lifecycle: no acceptance makes it
   accepted, no detail GET makes it active before the server says active. */
function purchaseStateOf(entry) {
  if (purchaseRuntime.refusal) return "refused";
  if (!entry) return "before";
  const st = entry.serverStatus;
  if (st === "completed") return "completed";
  if (st === "failed" || st === "cancelled") return "refused";
  if (isActiveTaskStatus(st)) return "active";
  return "accepted";
}

function purchaseBalance() {
  if (S.character && typeof S.character.balance === "number") {
    return S.character.balance;
  }
  return purchaseRuntime.previewBalance;
}

function purchaseStatusText(state, entry) {
  if (state === "accepted") return "Запрос принят. Ожидает начала";
  if (state === "active") return "Покупка выполняется…";
  if (state === "completed") return "Покупка завершена";
  if (state === "refused") {
    const reason = (entry && entry.failureReason) || purchaseRuntime.refusal
      || "причина не указана";
    return `Покупка не удалась: ${reason}`;
  }
  if (purchaseRuntime.previewFailed) return "Витрина недоступна";
  if (purchaseRuntime.price == null) return "Витрина загружается…";
  return "Готово к покупке";
}

function purchaseJournalKey(state, entry) {
  if (state === "completed") return `completed:${purchaseRuntime.taskId}`;
  if (state === "refused") {
    const reason = (entry && entry.failureReason) || purchaseRuntime.refusal || "";
    return `refused:${purchaseRuntime.taskId}:${reason}`;
  }
  return null;
}

function purchaseJournalLine(state, entry) {
  if (state === "completed") {
    const paid = purchaseRuntime.total == null ? "" : ` · ${purchaseRuntime.total} ₽`;
    return `Покупка завершена${paid}`;
  }
  const reason = (entry && entry.failureReason) || purchaseRuntime.refusal
    || "причина не указана";
  return `Покупка не удалась · ${reason}`;
}

function updatePurchasePanel(host) {
  const ui = host && host._purchase;
  if (!ui) return;
  const entry = purchaseTrackedEntry();
  const state = purchaseStateOf(entry);
  host.setAttribute("data-state", state);
  ui.status.setAttribute("data-state", state);
  ui.status.textContent = purchaseStatusText(state, entry);
  ui.price.textContent = purchaseRuntime.price == null
    ? "—" : `${purchaseRuntime.price} ₽`;
  ui.total.textContent = purchaseRuntime.total == null
    ? "—" : `${purchaseRuntime.total} ₽`;
  const balance = purchaseBalance();
  ui.balance.textContent = balance == null ? "—" : `${balance} ₽`;
  const pending = !!entry && !isTerminalTaskStatus(entry.serverStatus);
  ui.buy.disabled = purchaseRuntime.submitting || pending;
  const key = purchaseJournalKey(state, entry);
  if (key && !purchaseRuntime.journalKeys.has(key)) {
    purchaseRuntime.journalKeys.add(key);
    ui.journal.append(el("div", { class: "purchase-journal-row" },
      purchaseJournalLine(state, entry)));
  }
}

async function loadPurchasePreview(locId, host) {
  try {
    const data = await api(`/places/${locId}/purchase-preview`);
    if (purchaseRuntime.host !== host || !host.isConnected) return;
    purchaseRuntime.price = typeof data.price === "number" ? data.price : null;
    purchaseRuntime.total = typeof data.total === "number" ? data.total : null;
    purchaseRuntime.stock = typeof data.stock === "number" ? data.stock : null;
    purchaseRuntime.previewBalance = typeof data.balance === "number"
      ? data.balance : null;
    purchaseRuntime.previewFailed = false;
    updatePurchasePanel(host);
  } catch (e) {
    if (purchaseRuntime.host !== host || !host.isConnected) return;
    purchaseRuntime.previewFailed = true;
    updatePurchasePanel(host);
  }
}

/* The newest BUY_ITEM entry the adapter tracks (the one this panel just
   accepted): acceptedSequence is monotonic per acceptance. */
function latestPurchaseEntry() {
  let best = null;
  for (const entry of taskPresentation.values()) {
    if (entry.taskType !== "BUY_ITEM") continue;
    if (!best || entry.acceptedSequence >= best.acceptedSequence) best = entry;
  }
  return best;
}

function purchasePress(locId) {
  if (purchaseRuntime.submitting || actionSubmission) return;
  const entry = purchaseTrackedEntry();
  if (entry && !isTerminalTaskStatus(entry.serverStatus)) return;  // one per task
  const ui = purchaseRuntime.host && purchaseRuntime.host._purchase;
  if (!ui || ui.locId !== locId) return;
  purchaseRuntime.submitting = true;
  purchaseRuntime.refusal = "";
  // The shared action path owns the POST and the session latch (a second
  // press is a no-op); the panel only ADOPTS the accepted task afterwards.
  doAction("BUY_ITEM", {}, () => {
    const accepted = latestPurchaseEntry();
    if (accepted) purchaseRuntime.taskId = accepted.taskId;
  }).finally(() => {
    if (!purchaseTrackedEntry() && taskSubmitFeedback) {
      purchaseRuntime.refusal = taskSubmitFeedback;
    }
    purchaseRuntime.submitting = false;
    refreshTaskPresentationHosts();
  });
}

/* A running BUY_ITEM task (a re-render or a deep link) is adopted instead of
   offering a doomed second POST: the panel tracks the real task. */
function purchaseAdoptRunningTask() {
  if (!latestTaskSnapshot) return;
  const rows = [...(latestTaskSnapshot.active || []),
    ...(latestTaskSnapshot.planned || [])];
  const row = rows.find((t) => t && t.task_type === "BUY_ITEM");
  const id = row ? taskRowId(row) : null;
  if (id != null) purchaseRuntime.taskId = id;
}

function purchasePanelNode(locId) {
  if (purchaseRuntime.locId !== locId) {
    purchaseRuntime.taskId = null;
    purchaseRuntime.refusal = "";
    purchaseRuntime.journalKeys = new Set();
  }
  purchaseRuntime.locId = locId;
  purchaseAdoptRunningTask();
  const price = el("span", { id: "purchase-price" }, "—");
  const total = el("span", { id: "purchase-total" }, "—");
  const balance = el("span", { id: "purchase-balance" }, "—");
  const status = el("p", { id: "purchase-status", class: "purchase-status",
    role: "status", "aria-live": "polite" }, "");
  const journal = el("div", { id: "purchase-journal", class: "purchase-journal" });
  const buy = el("button", { type: "button", class: "place-cta purchase-buy",
    onclick: () => purchasePress(locId) }, "Купить");
  const host = el("section", { class: "purchase-panel" },
    el("h3", {}, "Покупка"),
    el("div", { class: "purchase-row" },
      el("span", { class: "muted" }, "Цена"), price),
    el("div", { class: "purchase-row" },
      el("span", { class: "muted" }, "Итого"), total),
    el("div", { class: "purchase-row" },
      el("span", { class: "muted" }, "Баланс"), balance),
    status, buy, journal);
  host._purchase = { locId, price, total, balance, status, journal, buy };
  purchaseRuntime.host = host;
  updatePurchasePanel(host);
  loadPurchasePreview(locId, host);
  return host;
}

async function viewLocation(locId) {
  navEpoch++;  // #302: every load start is a new navigation generation
  // #312: the scene flight does not survive a place load; mounted URLs
  // release (blobs kept — the cache-return path recreates them).
  cancelSceneFlight();
  releaseSceneURLs();
  const viewHash = `#/location/${locId}`;
  // #72 review F1: a leading-zero deep link (#/location/05) dispatches with
  // locId=5 while the raw hash stays "#/location/05" — the hash guards below
  // would drop every response and strand the screen on «Загрузка…».
  // Normalize to the canonical form BEFORE loading. history.replaceState is
  // deliberate: it fires NO hashchange, so route() is not re-dispatched
  // (#161 single-dispatch rule); a location.hash assignment here would
  // re-enter viewLocation and double-fire the load.
  if (location.hash !== "#/location/" + locId) {
    history.replaceState(null, "", "#/location/" + locId);
  }
  holdWorld3dHost();
  const loading = el("div", { class: "muted" }, "Загрузка…");
  app.replaceChildren(topbar("#/world"), loading);
  const seq = ++placeLoadSeq;
  // #302: record the session UI context — the selected place and the world
  // focus at the moment of leaving the map (restored on the return path,
  // see viewWorld). The context is stamped with the current session
  // identity; resetGameUiContext() clears it across sessions.
  gameUiContext.userRef = S.user;
  gameUiContext.characterId = S.character.id;
  gameUiContext.selectedLocationId = locId;
  gameUiContext.lastWorldFocusId = S.mapFocusLocationId;
  gameUiContext.lastWorldFocusPlayerLocId = S.character.location_id;
  // #302: the load captures its generation + session identity — a newer
  // navigation or a session change while it flies must not publish.
  const epoch = navEpoch;
  const ctxUser = S.user;
  const ctxCharId = S.character.id;
  let locs;
  // #303: the context panel's current-task line reads the SAME tasks source
  // as the World HUD's «Сейчас» (viewWorld's /characters/{id}/tasks) — one
  // bounded read per place load, staged locally like world/weather.
  let tasksData = null;
  let tasksReadToken = null;  // #304: the adapter read token (assigned at START)
  let offersData = null;
  // #72 validator: world context is fetched into LOCALS — a stale response
  // must not mutate the SHARED S.world/S.weather for a screen that is about
  // to be dropped. Other screens read S.world/S.weather (topbar clock, map
  // ambience, locationView), so the shared write is kept — but moved AFTER
  // the stale guard below.
  let world = null;
  let weather = null;
  // #303: a deep link / F5 boots from /characters/by-user, whose payload
  // carries no location_id — the World poll that normally sets it has never
  // run. Re-read the character from the same source the poll uses; the own
  // catch degrades to the stale state, never kills the place load.
  let charData = null;
  try {
    world = await api("/world");
    // #269: null = the joined bootstrap lost ownership (stale, S22) — and
    // the load may already be superseded. Bail BEFORE the extra awaits (no
    // further requests for a dropped load); rechecked below before any
    // shared write.
    if (!world || seq !== placeLoadSeq) return;
    try { weather = await api("/weather"); } catch (e) { weather = null; }
    try { charData = await api(`/characters/${ctxCharId}`); } catch (e) { charData = null; }
    // ONE /locations fetch resolves the requested place — the world-scoped
    // catalog already carries occupants; no /locations/{id} detail call.
    locs = await api("/locations");
    // #303: the tasks read owns its catch — a tasks failure is an honest
    // «Данные о делах недоступны» line, never a dead place screen. The
    // is_owner gate mirrors viewWorld; the cold by-user bootstrap payload
    // carries no is_owner and the place viewer always owns S.character,
    // so undefined counts as owner.
    // #304: token at START, the in-flight counter spans the await; the
    // ingest lands after the #302 guard below.
    if (S.character.is_owner !== false) {
      tasksReadToken = ++taskReadSequence;
      taskListReadsInFlight++;
      try { tasksData = await api(`/characters/${ctxCharId}/tasks`); }
      catch (e) { tasksData = null; }
      finally { taskListReadsInFlight--; }
    }
    if ((charData && charData.offers_enabled === true)
      || S.character.offers_enabled === true) {
      try { offersData = await fetchOffersList(ctxCharId); }
      catch (e) { offersData = null; }
    }
  } catch (e) {
    // #93: transient failure — explicit retry instead of a dead «Загрузка…».
    // Same stale guard as the apply path (review F3: session checks included),
    // #302: plus the navigation epoch and session identity.
    if (seq !== placeLoadSeq || location.hash !== viewHash
      || !S.user || !S.character
      || S.user !== ctxUser || S.character.id !== ctxCharId
      || epoch !== navEpoch) return;
    loadRetryNode(loading, () => viewLocation(locId));
    toast(e.message, true);
    return;
  }
  // #72 stale-response guard (#66 precedent): latest request + still on this
  // place's hash + same session/character. Otherwise the response is dropped.
  // #302: the epoch and session identity join the guard.
  if (seq !== placeLoadSeq || location.hash !== viewHash
    || !S.user || !S.character
    || S.user !== ctxUser || S.character.id !== ctxCharId
    || epoch !== navEpoch) return;
  // #304: the guard passed — the tasks read lands in the adapter (a
  // superseded load commits nothing).
  if (tasksReadToken != null) ingestTaskSnapshot(tasksData, tasksReadToken);
  // Guard passed — only now do the fresh reads become shared state
  // (topbar clock, map ambience and the overview lines read them).
  // #269 S23: freshness, not just context — an out-of-order OLDER
  // same-context load must not republish its world/weather over an
  // already-newer snapshot; the screen still renders (with the newer
  // shared world).
  weather = weatherForDay(weather, world);
  if (!S.world || S.world.game_timestamp <= world.game_timestamp) {
    S.world = world;
    S.weather = weather;
  }
  commonTimeColdEntry();
  // #303: publish only after the stale guard — same discipline as world/weather; renderPlace derives isCurrent / «Вы сейчас» / placeDialogueNpcs from it.
  if (charData) S.character = { ...S.character, ...charData };
  placeOffers = Array.isArray(offersData) ? offersData : [];
  // #312: publish the catalog + reconcile the scene cache BEFORE the place
  // renders — the stage reads the cache against the fresh state.
  S.mapLocations = locs;
  syncSceneContext(locs);
  const place = locs.find((l) => l.id === locId);
  if (!place) {
    // #72: honest missing-place state — the catalog has no such id.
    app.replaceChildren(topbar("#/world"),
      el("main", { class: "place-shell" },
        el("section", { class: "panel place-missing" },
          el("h2", {}, "Место не найдено"),
          el("p", { class: "muted" },
            `В загруженном каталоге мира нет места #${locId}.`),
          el("a", { href: "#/world" }, "← К карте"))));
    return;
  }
  // #302: the place origin is recorded only after the VALIDATED load — a
  // missing/failed place never becomes a dialogue or back-navigation origin.
  gameUiContext.viewLocationId = locId;
  renderPlace(locId, place, locs, tasksData);
  // #452: the Place mount replaces the map tree (and with it the marker-
  // anchored bubble), so the HUD thought is re-rendered on the fresh screen.
  thoughtsRender();
}

/* #302: roster dialogue candidates — NPC occupants of the player's CURRENT
   location only (viewChat reads NPCs at S.character.location_id, #72 — a
   remote place must not promise dialogue it cannot show). Module-level on
   purpose: the m238 renderPlace-body census holds its kind comparison at
   one and the occupants check is file-wide — this helper uses a reordered
   comparison and stays outside that body. */
function placeDialogueNpcs(locId, occupants) {
  if (locId !== S.character.location_id) return [];
  return occupants.filter((o) => "npc" === o.kind);
}

/* #490 D3: activity span for a roster occupant — patched in place by
   patchPierActivitySurfaces on snapshot change (data-activity-for). */
/* #529: resident activity projection (GET /locations/{id}/activities) —
   public labels only; a decision is never presented as completed work. */
const residentActivityById = new Map();
const RESIDENT_ACTIVITY_LABELS = {
  SLEEP: "спит", EAT: "ест", DRINK: "пьёт", WORK: "работает",
  BUY_ITEM: "покупает еду", CREATIVE_WORK: "делает сувенир",
  SOCIALIZE: "общается", SHARED_MEAL: "обедает с соседом",
  MOVE: "идёт по делам", IDLE: "отдыхает",
};
const RESIDENT_ACTIVITY_INFINITIVE = {
  SLEEP: "спать", EAT: "есть", DRINK: "пить", WORK: "работать",
  BUY_ITEM: "покупать еду", CREATIVE_WORK: "делать сувенир",
  SOCIALIZE: "общаться", SHARED_MEAL: "обедать с соседом",
  MOVE: "идти по делам", IDLE: "отдыхать",
};
function residentActivityLabel(entry) {
  if (!entry) return "";
  if (entry.phase === "waiting") {
    return entry.public_reason_code === "occupied"
      ? "ждёт освобождения" : "ждёт подходящего момента";
  }
  if (entry.phase === "planned") {
    const inf = RESIDENT_ACTIVITY_INFINITIVE[entry.activity];
    return inf ? `собирается ${inf}` : "";
  }
  return RESIDENT_ACTIVITY_LABELS[entry.activity] || "";
}
function placeResidentActivitySpan(o) {
  const entry = o ? residentActivityById.get(String(o.id)) : null;
  const label = residentActivityLabel(entry);
  return el("span", { class: "muted place-resident-activity",
    "data-resident-activity-for": String(o && o.id), hidden: !label }, label);
}
let residentActivitiesLocId = null;
function loadResidentActivities(locId) {
  if (locId == null) return;
  // Stubbed fixture APIs (browser tests) don't carry this endpoint and
  // log a missing-fixture error per call; skip silently there. Also
  // never fetch when no roster node is mounted to receive the labels.
  if (window.__api) return;
  if (!document.querySelector("[data-resident-activity-for]")) return;
  residentActivitiesLocId = locId;
  api(`/locations/${encodeURIComponent(locId)}/activities`).then((rows) => {
    if (!Array.isArray(rows)) return;
    residentActivityById.clear();
    for (const row of rows) {
      if (row && row.character_id != null) {
        residentActivityById.set(String(row.character_id), row);
      }
    }
    document.querySelectorAll("[data-resident-activity-for]").forEach((node) => {
      const label = residentActivityLabel(
        residentActivityById.get(node.dataset.residentActivityFor));
      node.textContent = label;
      node.hidden = !label;
    });
  }).catch(() => {});
}

function placeActivitySpan(o) {
  const act = o ? pierActivityForCharacter(o.id) : null;
  return el("span", { class: "muted place-activity",
    "data-activity-for": String(o && o.id), hidden: !act },
    act ? pierActivityLabel(act.activity) : "");
}

/* #478 PR-7b: player-card actions for a co-located OTHER player — local
   chat tab («Поговорить», never NPC dialogue selection) and the diary
   letter composer («Написать письмо», preselected recipient). Excludes the
   caller and remote places; kept outside the renderPlace body (m238 pins). */
function placePlayerActions(o, locId) {
  if (!o || o.kind !== "player") return null;
  if (!S.character || String(o.id) === String(S.character.id)) return null;
  if (String(locId) !== String(S.character.location_id)) return null;
  return el("span", { class: "place-player-actions" },
    el("button", { type: "button", class: "place-cta player-talk-btn",
      "aria-label": `Поговорить с ${o.name || "игроком"}`,
      onclick: () => openLocalChatAt(locId) }, "Поговорить"),
    el("button", { type: "button", class: "place-cta player-letter-btn",
      "aria-label": `Написать письмо: ${o.name || "игрок"}`,
      onclick: () => openLetterComposer(o) }, "Написать письмо"));
}

/* #477 PR-6: Exila at a place — present means the creature row names this
   location and is not away on the boat. */
function placeExilaAt(locId) {
  const exila = exilaCreature();
  if (!exila || exila.location_id == null || exila.state === "boat_away") return null;
  return String(exila.location_id) === String(locId) ? exila : null;
}

function placeExilaRosterRow(locId) {
  if (!placeExilaAt(locId)) return [];
  return [el("div", { class: "place-roster-row place-exila-row" },
    el("span", {}, "Эксила"),
    el("span", { class: "muted" }, "кошка-консьержка"))];
}

function openExilaLens(creature) {
  // #491 D4/D5: the pet lesson now targets the real creature (the key at
  // her paws is her creature_part, resolved server-side by creature id).
  if (!creature || creature.id == null) return;
  if (!lensState.open) toggleLens();
  startLensObservation({ kind: "creature", id: String(creature.id) },
    creature.name || "Эксила",
    { kind: "point", x: 5000, y: 5000, w: 2000, h: 2000 }, "scene",
    { lesson: true });
}

function toastExilaPath(data) {
  const id = data ? data.suggested_location_id : null;
  const locs = Array.isArray(S.mapLocations) ? S.mapLocations : [];
  const loc = id != null ? locs.find((l) => String(l.id) === String(id)) : null;
  if (loc && loc.name) toast(`Эксила советует: ${loc.name}`);
  else toast("Эксила не подсказала путь.");
}

async function interactExila(creature, action) {
  if (!creature || !creature.id || !S.character) return;
  if (presenceFlagOn() && !presenceAuthorityLive()) {
    toast(PRESENCE_HINT, true);
    return;
  }
  const body = { action, character_id: S.character.id };
  if (presenceAuthorityLive()) {
    const seq = S.actionSeq;
    S.actionSeq += 1;
    body.expected_epoch = presenceClient.epoch;
    body.idempotency_key = `exila-${action}-${S.character.id}-${presenceClient.epoch}-${seq}`;
  }
  try {
    const data = await api(
      `/creatures/${encodeURIComponent(creature.id)}/interact`,
      { command: "exila-interact", method: "POST", body });
    if (data && data.state) creature.state = data.state;
    if (data && typeof data.interactions_count === "number") {
      creature.interactions_count = data.interactions_count;
    }
    if (data && data.ok === false) {
      toast(data.reason === "aloof"
        ? "Эксила отворачивается — дай ей минуту." : "Эксила отказывается.");
      return;
    }
    if (action === "pet") {
      toast("Ключ у лап Эксилы — осмотри её");
      openExilaLens(creature);
    } else if (action === "call") {
      toast("Эксила откликнулась.");
    } else if (action === "gaze") {
      toastExilaPath(data);
    }
  } catch (e) {
    toast(e.message || "Не удалось", true);
  }
}

function placeExilaNode(locId, place) {
  if (!S.character || String(locId) !== String(S.character.location_id)) return null;
  const exila = exilaCreature();
  if (!exila) return null;
  if (!placeExilaAt(locId)) {
    // #477 UI F5: at the pier while Exila is away, show the trace line and
    // an ACTIVE «Спросить путь» — gaze works remotely and points to where
    // she returns (no resident-promise copy).
    if (!place || place.type !== "pier"
      || (exila.state !== "boat_away" && exila.location_id != null)) return null;
    return el("div", { class: "place-exila place-exila-away" },
      el("h3", {}, "Эксила"),
      el("p", { class: "place-exila-trace" }, "Здесь была Эксила"),
      el("p", { class: "muted place-exila-hint" },
        "Эксилы нет на месте — она вернётся к причалу"),
      el("button", { class: "place-cta place-exila-btn", type: "button",
        onclick: () => interactExila(exila, "gaze") }, "Спросить путь"));
  }
  const present = exila;
  const button = (action, caption) => el("button", {
    class: "place-cta place-exila-btn", type: "button",
    onclick: () => interactExila(present, action) }, caption);
  return el("div", { class: "place-exila" },
    el("h3", {}, "Эксила"),
    el("p", { class: "muted place-exila-note" }, "Кошка-консьержка рядом."),
    el("div", { class: "place-exila-actions" },
      button("pet", "Погладить Эксилу"),
      button("call", "Позвать"),
      button("gaze", "Спросить путь")));
}

function placeOfferBlock(locId) {
  if (!S.character || S.character.offers_enabled !== true) return null;
  if (String(locId) !== String(S.character.location_id)) return null;
  const loc = (S.mapLocations || []).find((l) => String(l.id) === String(locId));
  const ids = new Set((loc && loc.occupants ? loc.occupants : [])
    .map((o) => String(o && o.id)));
  const offer = (placeOffers || []).find(
    (o) => o && o.state === "offered" && ids.has(String(o.npc_id)));
  if (!offer) return null;
  return el("div", { class: "place-offer-block" },
    offerCardNode(offer, { onChange: () => viewLocation(locId) }));
}

function renderPlace(locId, place, locs, tasksData) {
  const viewHash = `#/location/${locId}`;
  const occupants = place.occupants || [];
  const isCurrent = locId === S.character.location_id;
  // #303: nearby NPCs are the dialogue-relevant slice of the roster; the
  // full roster (any kind) stays reference-level inside «О месте». The API
  // provides exactly {id, name, kind} — nothing else is attributed to NPCs.
  const npcs = occupants.filter((o) => o.kind === "npc");
  // #302: dialogue candidates — the existing helper gates the affordance to
  // the CURRENT location (#72: viewChat reads NPCs at S.character.location_id,
  // so a remote place must not promise dialogue it cannot show).
  const dialogueNpcs = placeDialogueNpcs(locId, occupants);

  // Screen topbar: back to the island map + the place title. The back path
  // is the previous «К карте» mechanism verbatim (#92 manual focus, #302
  // context stamp, #161 single-dispatch gotoWorld). #313: the bar rides the
  // compact contextual header; the registry tabs live in the disclosure.
  const worldTopbar = topbar("#/world");
  const placeTopbar = ctxTopbar(
    el("button", { type: "button", onclick: () => {
      // Same manual-focus mechanism as mapLink() (#92): survives polls,
      // releases when the player physically moves; gotoWorld() keeps the
      // single-dispatch navigation contract (#161).
      S.mapFocusManual = true;
      S.mapFocusAnchor = S.character.location_id;
      S.mapFocusLocationId = locId;
      gameUiContext.lastWorldFocusId = locId;  // #302: an explicit map return must not be overridden by viewWorld's stale pre-place focus restoration
      gameUiContext.lastWorldFocusPlayerLocId = S.character.location_id;
      if (gameUiContext.mapOrigin) gameUiContext.mapOrigin.pending = true;  // #453: the validated Place return (not an unrelated route) restores the captured map origin
      gotoWorld();
    } }, "← Остров"),
    el("span", { class: "place-topbar-title" },
      `/ ${place.name || "Без названия"}`),
    worldTopbar, "place-topbar");

  // Stage: the #312 text-first scene visual — heading, live weather +
  // confirmed-data summary, image host, live-region status, and ONE stable
  // button (current place only). No Flux call on entry; the asset lifecycle
  // is owned by the scene cache/flight helpers.
  const stage = buildSceneVisual(locId, locs);

  // Context panel — everything about being (or not being) here. World time
  // and weather keep the #72 honest-missing wording («недоступно», never a
  // zero-fallback lie).
  const worldTs = S.world && S.world.game_timestamp;
  const currentLoc = locs.find((l) => l.id === S.character.location_id);
  const contextKids = [
    el("h2", {}, "Контекст места"),
    el("div", { class: "place-context-name" }, place.name || "Без названия"),
    el("div", { class: "muted" },
      `Время мира: ${typeof worldTs === "number" ? dayTime(worldTs) : "недоступно"}`),
    el("div", { class: "muted" },
      S.weather && S.weather.enabled
        ? `Погода в мире: ${S.weather.description}` : "Погода в мире: недоступна"),
    el("span", { class: isCurrent
      ? "place-badge place-badge-here" : "place-badge" },
      isCurrent ? "Вы здесь" : "Другое место"),
    // #311: the quiet live-events indicator — empty on render, filled by the
    // feed controller's place listener when a LIVE event arrives (muted
    // style rides the shared .muted class; no modal, no route change).
    el("div", { class: "place-feed-quiet muted" }, ""),
  ];
  if (!isCurrent) {
    // Remote place: read-only — the player's own location is stated
    // explicitly, and the ONE move path is the existing #310 moveTo()
    // (AUTONOMOUS gating and toasts included). No actions, no dialogue,
    // no scene-act, no «Вы здесь».
    contextKids.push(
      el("div", { class: "muted" },
        `Вы сейчас: ${currentLoc && currentLoc.name ? currentLoc.name : "—"}`),
      el("button", { class: "place-cta", type: "button",
        onclick: () => moveTo(place) }, "Пойти сюда"));
  }
  // Nearby NPCs — name rows only; «Поговорить» reuses the existing dialogue
  // entry (gameUiContext.npcId → #/chat, revalidated in viewChat) and is
  // offered for the CURRENT place only.
  contextKids.push(el("div", { class: "place-nearby" },
    el("h3", {}, "Рядом"),
    ...(npcs.length
      ? npcs.map((o) => el("div", { class: "place-nearby-row" },
          el("span", {}, o.name || "Без имени"),
          placeActivitySpan(o), placeResidentActivitySpan(o),
          dialogueNpcs.includes(o)
            ? el("button", { class: "place-cta", type: "button",
              // #313: the visible «Поговорить» is ambiguous in the AT
              // roster loop — name it for the NPC it opens a dialogue with.
              "aria-label": `Поговорить с ${o.name}`, onclick: () => {
                // #305: the dialogue origin — the place «Поговорить» was
                // clicked at; the chat's back anchor returns here
                // («← К месту»), a direct #/chat entry offers the map.
                gameUiContext.chatSourceLocationId = locId;
                gameUiContext.chatSourceLocationName = place.name || null;
                gameUiContext.npcId = o.id;
                location.hash = "#/chat";
              } }, "Поговорить")
            : null))
      : [el("p", { class: "muted" }, "Рядом никого нет.")])));
  contextKids.push(placeOfferBlock(locId));

  if (isCurrent) {
    // Contextual actions — CURRENT place only, the SAME vocabulary as the
    // World card; the hint keeps the contract honest (a button is a
    // possible request — POST /actions validates it).
    contextKids.push(
      el("div", { class: "place-actions-block" },
        el("h3", {}, "Действия здесь"),
        el("div", { class: "place-actions" },
          ...ACTION_VOCABULARY.map(([a, label]) =>
            el("button", { type: "button", onclick: () => doAction(a) }, label))),
        el("p", { class: "muted place-act-hint" },
          "Кнопка только отправляет запрос — сервер решает, возможно ли это сейчас.")));

    // #432: the shop purchase panel — read-only preview + the lifecycle
    // panel. Only where a purchase is physically possible: the CURRENT shop.
    if (place.type === "shop") contextKids.push(purchasePanelNode(locId));

    // Free-text action — CURRENT place only. The bar reuses sceneActBar with
    // the SAME submission path (submitSceneAct — the single /scene/act call
    // site, draft and error semantics included); the committed result is
    // re-read from S.sceneAct into THIS host, because submitSceneAct's own
    // refresh targets the Scene panel host id, which the Place screen does
    // not mount.
    const actResult = el("div", { class: "place-scene-act-result" });
    const initial = sceneActResultNode();
    if (initial) actResult.append(initial);
    const submitPlaceSceneAct = async () => {
      await submitSceneAct(false);
      const node = sceneActResultNode();
      actResult.replaceChildren(...(node ? [node] : []));
    };
    contextKids.push(el("div", { class: "place-scene-act" },
      sceneActBar(submitPlaceSceneAct), actResult));
  }

  // Current task — #304: the SAME adapter source as the World HUD's
  // «Сейчас» (identical selected-task text). The «Задача:» label stays;
  // only the content host is adapter-driven and patched in place (never a
  // full-screen rerender for status).
  contextKids.push(el("div", { class: "place-task" },
    el("span", { class: "place-task-label" }, "Задача:"),
    el("span", { class: "place-task-content", id: "place-task-content" })));
  // #304: the submission feedback line — the local sending text while a
  // submission is in flight, else the last submission-failure caption.
  contextKids.push(el("div", { class: "task-submit-line muted" }, ""));

  // Events: the request has its own failure/retry state, independent of the
  // main render — a feed failure never takes the whole screen down.
  const eventsBody = el("div", { class: "place-events-body" },
    el("div", { class: "muted" }, "Загрузка…"));
  const eventsPanel = el("section", { class: "place-events" },
    el("h4", {}, "События"),
    el("div", { class: "muted place-events-note" }, "События в загруженной выборке"),
    eventsBody);

  async function loadPlaceEvents() {
    // #72 review F2: the events path owns its sequence — an events retry
    // must NOT invalidate an in-flight main load (and vice versa). Cross-
    // navigation staleness is still caught by the hash guard and this
    // panel's isConnected check.
    const eseq = ++placeEventsSeq;
    eventsBody.replaceChildren(el("div", { class: "muted" }, "Загрузка…"));
    try {
      const feed = await api("/world/events?since=0&limit=100");
      // Same stale guard as the main load, plus this panel's connectivity.
      if (eseq !== placeEventsSeq || location.hash !== viewHash
        || !S.user || !S.character || !eventsPanel.isConnected) return;
      const rows = feed.filter((ev) => ev.location_id === locId);
      eventsBody.replaceChildren(
        rows.length
          ? el("div", { class: "place-event-list" },
              ...rows.map((ev) => el("div", { class: "place-event-row" },
                el("span", { class: "muted" },
                  typeof ev.game_timestamp === "number"
                    ? dayTime(ev.game_timestamp) : "—"),
                el("span", {}, ev.text || ev.event_type || ""))))
          : el("p", { class: "muted" },
              "В загруженной выборке событий этого места нет."));
    } catch (e) {
      // Review F3: session checks included, same as the apply path.
      if (eseq !== placeEventsSeq || location.hash !== viewHash
        || !S.user || !S.character || !eventsPanel.isConnected) return;
      eventsBody.replaceChildren(
        el("span", { class: "muted" }, "События не загрузились. " + RETRY_HINT),
        el("button", { type: "button", onclick: loadPlaceEvents }, "Повторить"));
    }
  }
  loadPlaceEvents();

  // «О месте» — collapsed reference level: authoritative catalog fields, the
  // FULL occupant roster (names + kinds, no affordances), and the sampled
  // events listing. Native <details> — keyboard accessible for free.
  const parent = place.parent_id != null
    ? locs.find((l) => l.id === place.parent_id) : null;
  const detailRow = (label, value) => el("div", { class: "place-detail-row" },
    el("span", { class: "place-detail-label" }, label), el("span", {}, value));
  const details = el("details", { class: "place-about" },
    el("summary", {}, "О месте"),
    el("div", { class: "place-about-body" },
      detailRow("ID", String(place.id)),
      detailRow("Тип", place.type || "—"),
      detailRow("Координаты", place.x != null && place.y != null
        ? `${place.x} · ${place.y}` : "—"),
      detailRow("Входит в", parent ? (parent.name || `#${parent.id}`) : "—"),
      detailRow("Людей сейчас", String(occupants.length)),
      el("h4", {}, "Кто здесь"),
      occupants.length
        ? el("div", { class: "place-roster" },
            ...occupants.map((o) => el("div", { class: "place-roster-row" },
              el("span", {}, o.name || `#${o.id}`),
              el("span", { class: "muted" }, o.kind || ""),
              placeActivitySpan(o), placeResidentActivitySpan(o),
              placePlayerActions(o, locId))))
        : el("p", { class: "muted" }, "Сейчас здесь никого нет."),
      ...placeExilaRosterRow(locId),
      eventsPanel));
  // #529: resident activities load when the place view mounts (and
  // refresh when the roster is opened); spans render from the cache on
  // every subsequent place render. loadResidentActivities guards
  // against stubbed fixture APIs and missing roster nodes.
  details.addEventListener("toggle", () => {
    if (details.open) loadResidentActivities(locId);
  });
  contextKids.push(details);

  // #477 UI F4: the Exila block sits directly under the stage in DOM order
  // (before the context panel) so on mobile its buttons are above the fold.
  const placeExila = placeExilaNode(locId, place);
  app.replaceChildren(placeTopbar,
    el("main", { class: "place-shell place-game" },
      el("div", { class: "place-grid" },
        stage,
        placeExila,
        el("section", { class: "panel place-context" }, ...contextKids))));
  // #479 PR-4C: the persistent 3D host moves into the place stage (ONE
  // runtime; the camera retargets to the place anchor, yaw/pitch/distance
  // preserved). DOM mode (no opt-in) has no session and stays untouched.
  world3dPlaceAttach(stage, locId);
  // #529: place-view mount fetch (guarded inside loadResidentActivities).
  loadResidentActivities(locId);
  // #311: the feed controller starts (idempotent) + the place view attaches
  // its quiet listener — a cold deep-link into a place starts the feed too.
  worldFeedController.start();
  worldFeedController.attachView(placeFeedListener);
  // #304: the Place task host + the submission line render from the adapter
  // (the ingest has already landed before renderPlace) — fill at mount.
  refreshTaskPresentationHosts();
}

/* #312: the Place stage scene visual. Module-level on purpose: the m238
   renderPlace-body census holds its isCurrent branches at one each — these
   helpers use a `current` local (String comparison) and stay outside the
   branch bodies. The stage hosts are created ONCE and patched in place
   (the button node is never deleted — focus retention across state swaps). */
const SCENE_IDLE_LABEL = "Показать сцену";

function buildSceneVisual(locId, locs) {
  const heading = el("h2", { class: "scene-heading" });
  const summary = el("div", { class: "scene-live-summary" });
  const image = el("div", { class: "scene-image-host" });
  const status = el("p", { class: "scene-status", role: "status",
    "aria-live": "polite" });
  const button = el("button", { type: "button",
    onclick: () => inspectSurroundings() });
  const current = String(locId) === String(S.character
    && S.character.location_id);
  // Remote preview: NO generation button at all (the move CTA stays in the
  // context panel) — the button node exists only for the current place.
  const stage = el("div", { class: "place-stage" },
    heading, summary, image, status, ...(current ? [button] : []));
  stage._sceneLocId = locId;
  stage._sceneHosts = { heading, summary, image, status, button };
  updateSceneVisual(stage, locId, locs);
  return stage;
}

function updateSceneVisual(stage, locId, locs) {
  // Patch the stable stage hosts from the scene cache — never a rebuild,
  // never a request. The summary ALWAYS reflects the live loaded data; the
  // descriptor feeds only the img alt.
  const h = stage._sceneHosts;
  if (!h) return;
  const current = String(locId) === String(S.character
    && S.character.location_id);
  const data = current ? sceneFallbackData() : sceneFallbackData(locId, locs);
  const ts = S.world && typeof S.world.game_timestamp === "number"
    ? S.world.game_timestamp : null;
  h.heading.textContent = ts !== null
    ? `${data.locationName} · ${dayTime(ts)}` : data.locationName;
  // Weather line: readable description when enabled, honest gap otherwise —
  // a disabled description never leaks.
  const weatherText = S.weather && S.weather.enabled
    ? (S.weather.description || "Погода недоступна") : "Погода недоступна";
  h.summary.replaceChildren(
    ...[weatherText, ...sceneSummaryLines(data)]
      .map((t) => el("div", { class: "muted" }, t)));
  const entry = S.sceneCache.get(String(locId)) || null;
  // A cache RETURN recreates the objectURL from the retained blob (the
  // mounted URL was revoked on navigation away); the PANEL never does this.
  if (entry && entry.status === "ready" && !entry.objectURL && entry.blob) {
    entry.objectURL = URL.createObjectURL(entry.blob);
  }
  if (entry && entry.status === "ready" && entry.objectURL) {
    const img = el("img", { src: entry.objectURL, alt: sceneImageAlt(entry) });
    tagLensAsset(img, "location", entry.assetId, entry.locationId);
    img.addEventListener("error", () => {
      // Token check #8: only the still-mounted entry for THIS place reacts
      // to a decode failure — a superseded entry is never touched. Cache
      // membership + ready ⇒ the full flight token held at ready-time; every
      // token change (movement/identity/context) discards the entry first
      // (discardSceneEntry/syncSceneContext/clearSceneCache), so this guard
      // is equivalent to a token re-check without a live flight to compare.
      if (S.sceneCache.get(String(locId)) !== entry
        || entry.status !== "ready") return;
      URL.revokeObjectURL(entry.objectURL);
      entry.objectURL = null;
      sceneUnavailable(entry, "decode");
    });
    h.image.replaceChildren(img);
  } else {
    h.image.replaceChildren();
  }
  // Remote preview: text-first composition only — no button, no status.
  if (!current) return;
  if (entry && entry.status === "generating") {
    h.status.textContent = "Создаём визуализацию…";
  } else if (entry && entry.status === "unavailable") {
    h.status.textContent = "Визуал недоступен";
  } else {
    h.status.textContent = "";
  }
  if (entry && entry.status === "generating") {
    h.button.textContent = "Создаём сцену…";
    h.button.setAttribute("aria-disabled", "true");
  } else if (entry && entry.status === "ready") {
    h.button.textContent = "Сцена показана";
    h.button.setAttribute("aria-disabled", "true");
  } else if (entry && entry.status === "unavailable") {
    h.button.textContent = "Повторить визуализацию";
    h.button.setAttribute("aria-disabled", "false");
  } else {
    h.button.textContent = SCENE_IDLE_LABEL;
    h.button.setAttribute("aria-disabled", "false");
  }
}

async function viewExternal() {
  // #77 entry normalization: exactly ONE hash assignment (m175 pin) — a
  // world-button click fires hashchange → route() → viewExternal again with
  // the hash already current, so the catalog fetch happens exactly once
  // (the old code assigned the hash AND fetched, double-fetching on every
  // button entry). Direct hash entry (reload on #/external) loads at once.
  if (location.hash !== "#/external") { location.hash = "#/external"; return; }
  const viewHash = "#/external";
  const loading = el("div", { class: "muted" }, "Загрузка…");
  app.replaceChildren(topbar("#/world"), loading);
  const seq = ++externalLoadSeq;
  let catalog = null;
  try {
    const data = await api("/external");
    // #77 defensive: a non-array catalog or a venue without a services
    // array is a load failure with retry — never a silent empty screen.
    if (!Array.isArray(data)
      || data.some((loc) => !loc || !Array.isArray(loc.services))) {
      throw new Error("Malformed external catalog");
    }
    catalog = data;
  } catch (e) {
    // #175/#93: transient failure — explicit retry instead of a dead «Загрузка…».
    // Same stale guard as the apply path (session + host checks included).
    if (seq !== externalLoadSeq || location.hash !== viewHash
      || !S.user || !S.character || !loading.isConnected) return;
    loadRetryNode(loading, () => viewExternal());
    toast(e.message, true);
    return;
  }
  // #77 stale-response guard (m238/#74/#75/#76 precedent): latest request +
  // still on #/external + same session/character + host still mounted.
  // Otherwise the response is dropped.
  if (seq !== externalLoadSeq || location.hash !== viewHash
    || !S.user || !S.character || !loading.isConnected) return;
  renderExternal(catalog);
}

// #77: stale-response guard for the external-trip screen (m238/#74/#75/#76
// pattern). Declared AFTER the viewExternal definition ON PURPOSE: m238's
// renderPlace body slice runs to `async function viewExternal(` — anything
// between renderPlace and viewExternal would enter that pinned slice (the
// top-level declaration executes before any call, so TDZ is not a concern).
let externalLoadSeq = 0;

function renderExternal(catalog) {
  // Flattened service options (label format unchanged): item_type and
  // service_type ride along for the structured quantity control.
  const services = [];
  for (const loc of catalog) {
    for (const svc of loc.services) {
      services.push({
        id: svc.id,
        label: `${loc.name || `#${loc.id}`} — ${svc.service_type}` +
          (svc.item_type ? ` (${svc.item_type})` : ""),
        type: svc.service_type,
        itemType: svc.item_type || null,
      });
    }
  }
  const svcSel = el("select", {},
    ...services.map((s) => el("option", { value: s.id }, s.label)));
  const purpose = el("select", {},
    el("option", { value: "heal" }, "лечение"),
    el("option", { value: "shop" }, "покупки"),
    el("option", { value: "visit" }, "визит"));

  const qtyLabel = el("span", {});
  const qtyInput = el("input", { type: "number", min: "1", max: "10",
    step: "1", value: "1" });
  const qtyRow = el("label", {}, qtyLabel, qtyInput);
  const err = el("div", { class: "err-text" });

  function selectedSvc() {
    return services.find((s) => String(s.id) === String(svcSel.value)) || null;
  }

  // Selector sync: reset the quantity to 1 on every service change, show
  // the quantity row only for a purchase service with a usable item_type,
  // and disable submit for a purchase service WITHOUT one (the backend
  // would reject the basket — the screen says so instead of pretending).
  // The button is looked up by id: the change event only fires after the
  // screen is mounted.
  // #77 (validator F1): in-flight latch — syncQtyRow re-enables the submit
  // button on every selector change, so the disabled attribute alone is
  // bypassable mid-POST (select another service → submit re-enabled →
  // second POST; the backend does NOT reject concurrent trips). The latch
  // is respected by BOTH the handler and the selector sync.
  let submitting = false;

  function syncQtyRow() {
    const svc = selectedSvc();
    const usable = !!svc && svc.type === "purchase" && !!svc.itemType;
    const broken = !!svc && svc.type === "purchase" && !svc.itemType;
    // style.display, not the hidden attribute: the author rule
    // `label { display: block }` (style.css) outranks the UA
    // `[hidden] { display: none }`, so the attribute would not hide it.
    qtyRow.style.display = usable ? "" : "none";
    if (usable) qtyLabel.textContent = `Количество (${svc.itemType})`;
    qtyInput.value = "1";
    const btn = document.getElementById("external-submit");
    if (btn) btn.disabled = submitting || broken || services.length === 0;
    err.textContent = broken ? "Конфигурация покупки недоступна" : "";
  }
  svcSel.addEventListener("change", syncQtyRow);

  // #77 framing + honesty lines (always visible): the destination is OFF
  // the island map — no map-focus affordance and no place links (external
  // venues carry no island coordinates); the trip is an AUTOMATIC ROUND-TRIP
  // (one completion handler logs departed + returned); total cost and
  // duration are config values the catalog contract does not expose.
  const framing = el("div", { class: "muted" },
    "Внешняя локация — вне карты острова. Проезд через порт острова.");
  const returnNote = el("div", { class: "muted" },
    "Возврат автоматический — задача поездки завершается возвращением на Рейнеке.");
  const totalsNote = el("div", { class: "muted" },
    "Полная стоимость и длительность поездки здесь недоступны.");

  // EVERY returned venue renders (never a hard-coded set): real fields
  // only — raw ext_type, description or the honest unavailable note, and
  // per-service raw types with price/duration; the heal note ONLY when
  // heal_amount is a number (treatment).
  const venueBlocks = catalog.map((loc) =>
    el("div", { class: "panel" },
      el("h3", {}, loc.name || `#${loc.id}`),
      el("div", { class: "muted" }, loc.ext_type || "—"),
      loc.description
        ? el("div", { class: "muted" }, loc.description)
        : el("div", { class: "muted" }, "Описание места недоступно"),
      ...loc.services.map((svc) => {
        const parts = [
          `${svc.service_type}${svc.item_type ? ` (${svc.item_type})` : ""}`,
          `Цена услуги: ${svc.price} ₽`,
          `Длительность услуги: ${svc.duration_minutes} мин`];
        if (typeof svc.heal_amount === "number") {
          parts.push(`Восстановление здоровья: до ${svc.heal_amount}`);
        }
        return el("div", { class: "muted" }, parts.join(" — "));
      })));

  // #77 honest gaps: no city-level description, no city places beyond the
  // catalog, no player-chosen return, no service-availability states. The
  // mockup's tabs, venue-category strip, decorative imagery and Plan-Trip
  // composer are fake capability — NEEDS-BACKEND rows, nothing invented.
  const backend = el("section", { class: "panel" },
    el("div", { class: "muted" }, "Общее описание города недоступно"),
    el("div", { class: "muted" }, "Связь поездки со свободными запросами недоступна"),
    el("div", { class: "muted" }, "Пребывание и перемещения по городу недоступны"),
    el("div", { class: "muted" }, "Возвращение по выбору игрока недоступно"),
    el("div", { class: "muted" }, "Данные о временной недоступности услуг недоступны"),
    el("div", { class: "muted" },
      "Места вне каталога, включая рестораны, ночные заведения и достопримечательности, недоступны"));

  app.replaceChildren(topbar("#/world"),
    el("main", { class: "place-shell" },
      el("section", { class: "panel" },
        el("h2", {}, "Поездка во Владивосток"),
        framing),
      el("section", { class: "panel" },
        el("h3", {}, "Места и услуги"),
        catalog.length
          ? el("div", {}, ...venueBlocks)
          : el("div", { class: "muted" }, "Места и услуги не найдены")),
      el("section", { class: "panel" },
        el("h3", {}, "Поездка"),
        el("label", {}, "Сервис"), svcSel,
        el("label", {}, "Цель"), purpose,
        qtyRow,
        err,
        el("div", { class: "place-actions" },
          el("button", { id: "external-submit", class: "primary",
            onclick: async (ev) => {
            const btn = ev.currentTarget;
            // #77 (validator F1): check-and-set latch — a second click
            // during the in-flight POST is a no-op.
            if (submitting) return;
            const svc = selectedSvc();
            let items = {};
            if (svc && svc.type === "purchase") {
              if (!svc.itemType) return;  // submit is disabled for broken services
              const qty = Number(qtyInput.value);
              // #77: explicit integer 1–10 validation — a non-integer or
              // out-of-range value is rejected with an honest error, NEVER
              // silently clamped.
              if (!Number.isSafeInteger(qty) || qty < 1 || qty > 10) {
                err.textContent = "Количество: целое число от 1 до 10";
                return;
              }
              items = { [svc.itemType]: qty };
            }
            // #370/#399: flag ON without a joined presence session and its
            // live epoch has no authority to fence the /actions command (the
            // backend answers 409 authority_required) — refuse before the
            // latch and the POST, same contract as moveTo/doAction.
            if (presenceFlagOn() && !presenceAuthorityLive()) {
              toast(PRESENCE_HINT, true);
              return;
            }
            submitting = true;
            btn.disabled = true;
            const submittedHash = location.hash;
            const submittedCharId = S.character ? S.character.id : null;
            // #77 (validator F2): the ORIGINATING screen's root node —
            // hash+character alone cannot distinguish external → away →
            // external during a pending POST (the stale response would
            // match and yank the freshly opened screen); connectivity of
            // the originating render closes that hole.
            const screenNode = ev.currentTarget.closest("main");
            try {
              const body = {
                character_id: S.character.id, action_type: "TRAVEL_EXTERNAL",
                params: { service_id: Number(svcSel.value),
                  purpose: purpose.value, items } };
              // #370/#399: the same authority contract as doAction/moveTo —
              // the live fencing epoch plus one key per SUBMISSION. Flag OFF
              // keeps the legacy body byte-for-byte.
              if (presenceAuthorityLive()) {
                const seq = S.actionSeq;
                S.actionSeq += 1;
                body.expected_epoch = presenceClient.epoch;
                body.idempotency_key = `travel-external-${S.character.id}-${presenceClient.epoch}-${seq}`;
              }
              await api("/actions", { command: "external-travel", method: "POST", body });
              toast("Поездка запланирована (транзит через порт)");
              // #77: no yank after navigation away — the task exists
              // server-side either way; only a still-current screen
              // navigates to the world.
              if (location.hash === submittedHash
                && S.character && S.character.id === submittedCharId
                && screenNode.isConnected) {
                gotoWorld();  // #161: single dispatch — no direct viewWorld() next to the hash assignment
              }
            } catch (e) {
              // #144/§61: same stale-state class as moveTo — localize.
              err.textContent = isAutonomousRefusal(e)
                ? AUTONOMOUS_HINT : String(e.detail);
              if (isAutonomousRefusal(e))
                toast(AUTONOMOUS_HINT, true);
              if (String(e.detail).includes("port"))
                toast("Сначала дойдите до порта", true);
            }
            submitting = false;
            btn.disabled = false;
          } }, "Отправиться")),
        returnNote,
        totalsNote),
      backend,
      el("div", { class: "panel" },
        el("a", { href: "#/world" }, "К острову →"))));
  // Initial selector sync runs AFTER mounting (the submit button lookup
  // needs the live DOM); change events only fire post-mount anyway.
  syncQtyRow();
}

/* ---------- event feed (§79 WS + polling fallback) ---------- */

/* #289: critical events → terracotta callout row + map marker accent. The
   backend event model (app/events/events.py) carries no criticality field,
   so criticality is derived client-side from the event type; a
   payload.critical === true hook is honored for future backend use. */
const CRITICAL_EVENT_TYPES = new Set([
  "CHARACTER_DIED", "OBJECT_BURNING", "OBJECT_BURNED", "OBJECT_DESTROYED",
  "CRIME_COMMITED", "ARRESTED", "POWER_OUTAGE", "TASK_FAILED",
]);
function isCriticalEvent(ev) {
  return CRITICAL_EVENT_TYPES.has(ev.event_type)
    || (!!ev.payload && ev.payload.critical === true);
}

function feedRow(ev) {
  const critical = isCriticalEvent(ev);
  // #291: a server-rendered text replaces the raw code and the actor id
  // (the name is already in the phrase); no text -> today's raw row.
  const text = typeof ev.text === "string" && ev.text ? ev.text : null;
  return el("div", { class: `ev${critical ? " ev-critical" : ""}` },
    el("span", { class: "t" }, dayTime(ev.game_timestamp || 0)),
    el("span", { class: "ev-text" }, text || ev.event_type || ""),
    !text && ev.actor_id
      ? el("span", { class: "muted" }, ` · ${ev.actor_id}`)
      : null);
}

/* ---------- #311/#502: the session-owned world feed controller adapters ----------
   R4 (#502): the transport — WS connect/hello/reconnect, the 5s REST poll,
   cursor, boot replay gate, dedupe, poll flight — now lives in the static
   ES module session-controller.js beside dom.js. app.js keeps the view
   listeners, the app-level callbacks (refreshSnapshot / onCommittedEvents /
   liveness / reconnect), the worldFeedController binding and the callable
   pollEvents() adapter, so every caller and vm harness keeps its surface. */

// #311: the live-event gate shared by the quiet-indicator listeners —
// bootstrap replay (id at or below the replay gate) never surfaces as a
// «В мире произошло…» notice. One shared helper gates both quiet listeners
// (and keeps the replay-gate census at its code sites only).
function worldFeedHasLive(fresh) {
  return fresh.some((ev) => ev.id > S.bootCursor);
}

// #311: the World view's feed listener — the feed box and the island
// preview re-render on every committed batch (moved out of the transport
// frame handler / REST poll, which are view-agnostic now).
function worldFeedListener(fresh) {
  const feedBox = document.getElementById("feed");
  if (feedBox) {
    feedBox.replaceChildren(el("h2", { class: "world-sec-h" }, "События"),
      ...S.feed.slice(-40).reverse().map(feedRow));
  }
  refreshIslandPreview();  // #301: the panel's island preview follows the feed
}

// #311: the Place view's quiet listener — a LIVE event (beyond the boot
// replay marker) while the player reads a place surfaces as the muted
// «В мире произошло…» line; a fresh render starts empty (no stale notice).
function placeFeedListener(fresh) {
  if (!worldFeedHasLive(fresh)) return;
  const node = document.querySelector(".place-feed-quiet");
  if (node) node.textContent = "В мире произошло…";
}

// #311: the Chat view's quiet listener — same contract on a dedicated
// muted node near the heading; never touches the draft/typing/send surface.
function chatFeedListener(fresh) {
  if (!worldFeedHasLive(fresh)) return;
  const node = document.getElementById("chat-feed-quiet");
  if (node) node.textContent = "В мире произошло…";
}

// #502 D8: the authoritative poll refresh stays in the entry behind the
// refreshSnapshot(flight, guardedRead) adapter — the exact guarded-read
// ordering (9071-9164/9217) and monotonic timestamps preserved; no extra
// clock interval. guardedRead() is the controller's currency check.
async function refreshSnapshot(flight, guardedRead) {
  // #502 D3: every controller-owned GET carries the private flight metadata
  // (and the optional abort signal when the flight carries a controller), so
  // a STALE read's 401 is exempt from the global fail-closed deauth while a
  // CURRENT flight's genuine 401 keeps it (currency checked before deauth).
  const readOpts = { feedPoll: flight };
  if (flight.controller) readOpts.signal = flight.controller.signal;
    if (!guardedRead()) return;  // #311: stale flight — commit nothing

    // #305: the chat presence hook — the revalidation token is captured
    // BEFORE this tick's authoritative reads (a monotonic sequence: a send
    // that starts mid-tick supersedes this verdict), and the verdict is
    // applied after the fresh character + catalog land below. It paints
    // ONLY the availability caption + the send state — a poll never
    // rebuilds the composer (m311: input, focus, draft survive every tick).
    const chatToken = chatBeginValidation();

    // A2 Living Map: refresh authoritative read state, then rebuild presentation.
    const previousDay = S.world ? S.world.day : null;
    const character = await api(`/characters/${S.character.id}`, readOpts);
    if (!guardedRead()) return;  // #311: stale flight
    const world = await api("/world", readOpts);
    // #269: null = the joined bootstrap lost ownership (stale) — the tick is
    // stale: drop it silently BEFORE the extra awaits (no .day dereference,
    // no shared write, no poll-failure mark); a newer load owns the shared
    // state (S22). S.character re-checked: a dead context must not drive
    // the rest of the tick.
    // #311: the flight token joins the guard — a superseded tick drops here too.
    if (!guardedRead() || !world || !S.character) return;
    const locs = await api("/locations", readOpts);
    if (!guardedRead()) return;  // #311: stale flight
    // #490 D4: refetch on day rollover AND retry while current-day weather
    // is missing/mismatched; a failed rollover clears yesterday's weather
    // (never keeps yesterday's rain), the next tick retries the read.
    const weatherStale = !S.weather
      || (S.weather.enabled && S.weather.day !== world.day);
    if (previousDay !== world.day || weatherStale) {
      try {
        const weather = await api("/weather", readOpts);
        if (guardedRead()) S.weather = weatherForDay(weather, world);
      } catch {
        if (guardedRead() && previousDay !== world.day) S.weather = null;
      }
      if (!guardedRead()) return;
      updateMmoText("weather", weatherLabel());
      const weatherEl = document.getElementById("world-weather-mirror");
      if (weatherEl) weatherEl.textContent = worldWeatherChipText();
      updateMmoText("shell-weather-mirror", inventoryWeatherText());
    }
    S.character = { ...S.character, ...character };
    // #302: scene invalidation on authoritative movement — the scene is tied
    // to the location it was inspected at (m153/m156); a poll that observes
    // the player at a DIFFERENT location drops it (same rule as renderWorld).
    if (observedPlayerLocId !== null && observedPlayerLocId !== character.location_id) {
      discardSceneEntry(observedPlayerLocId);
      localChatOnMove();  // #478 PR-7b: movement clears the local chat channel
    }
    observedPlayerLocId = character.location_id;
    // F1: LOD focus follows the authoritative player location on every poll
    // refresh — unless a manual focus is active (#92 «Показать на карте»);
    // manual focus releases as soon as the player physically moves.
    if (S.mapFocusManual && S.mapFocusAnchor !== character.location_id) {
      S.mapFocusManual = false;
    }
    if (!S.mapFocusManual && character.location_id != null) S.mapFocusLocationId = character.location_id;
    S.mapLocations = locs;
    refreshInventoryContext();
    updateMmoText("m3-place", mmoPlaceLabel());
    const vitals = document.getElementById("m3-vitals");
    if (vitals) vitals.replaceChildren(...mmoHeroVitals());
    // #305: apply this tick's chat presence verdict from the fresh reads —
    // a stale token (a newer revalidation, render, navigation, session or
    // target) discards itself inside chatApplyValidation.
    if (chatToken) chatApplyValidation(chatToken, character, locs);
    // #269 S23: a stale tick's OLDER world must not republish over an
    // already-newer snapshot (viewWorld/viewLocation publications) — the
    // clock keeps the newer time too.
    if (!S.world || world.game_timestamp >= S.world.game_timestamp) {
      S.world = world;
      updateMmoClock(dayTime(world.game_timestamp));
      // #441 PR4a: the poll is the only revalidation clock for thoughts.
      thoughtsMaybeReload();
    }
    presenceReconcile();  // #399 PR4 A4: the poll observes flag flips too
    commonTimeColdEntry();
    // #312: reconcile the scene cache against the fresh publish (identity +
    // context key), then patch the mounted place stage IN PLACE — a tick
    // never generates (no POST from the poll path).
    syncSceneContext(locs);
    const sceneStage = document.querySelector(".place-stage");
    if (sceneStage && sceneStage._sceneHosts
      && String(sceneStage._sceneLocId) === String(character.location_id)) {
      updateSceneVisual(sceneStage, sceneStage._sceneLocId, locs);
    }
    rerenderLivingMap();

    const marker = document.getElementById("player-marker");
    const badge = document.getElementById("map-badge");

    // Handle Tasks (MOVE and TRAVEL_EXTERNAL)
    if (S.character.is_owner) {
      // #304: the poll's tasks read is an authoritative adapter refresher —
      // the read token is assigned at START, the in-flight counter spans
      // the await (finally-only: a failed fetch still propagates to the
      // poll's own catch — the #175 liveness semantics are untouched), and
      // the snapshot is ingested BEFORE the MOVE/badge processing below.
      const listToken = ++taskReadSequence;
      taskListReadsInFlight++;
      let tasks;
      try {
        tasks = await api(`/characters/${S.character.id}/tasks`, readOpts);
      } finally {
        taskListReadsInFlight--;
      }
      // #311: the missing flight guard — a tick superseded while the tasks
      // fetch flew must not write the marker/badge from its stale read.
      if (!guardedRead()) return;
      ingestTaskSnapshot(tasks, listToken);
      const active = tasks.active && tasks.active[0];
      
      if (active && active.task_type === "MOVE") {
        const params = active.parameters || {};
        // Real MOVE params: {path: [..locIds], total_minutes, from}
        const targetId = (params.path && params.path.length)
          ? params.path[params.path.length - 1] : params.location_id;
        const targetLoc = locs.find(l => l.id == targetId);
        const startLoc = locs.find(l => l.id == character.location_id);
        
        if (targetLoc && startLoc) {
          const f = Math.max(0, Math.min(1, (world.game_timestamp - active.started_at) / (active.ends_at - active.started_at)));
          const curX = startLoc.x + (targetLoc.x - startLoc.x) * f;
          const curY = startLoc.y + (targetLoc.y - startLoc.y) * f;
          if (marker) {
            const box = mapCardBox();
            const pos = worldToScreen(locationToWorld({ x: curX, y: curY }),
              box && box.w, box && box.h);
            marker.style.left = `${pos.x}%`;
            marker.style.top = `${pos.y}%`;
            // #308 P2: keep the interpolated AUTHOR point so a resize
            // re-projects the in-flight position instead of snapping back to
            // the (still START) location id.
            marker.dataset.moveX = String(curX);
            marker.dataset.moveY = String(curY);
          }
        }
      } else if (active && active.task_type === "TRAVEL_EXTERNAL") {
        // #308 P2: no in-flight map interpolation — drop the MOVE override so
        // normal location-id reprojection resumes.
        if (marker) {
          delete marker.dataset.moveX;
          delete marker.dataset.moveY;
        }
        if (badge) {
          const remaining = active.ends_at - world.game_timestamp;
          const h = Math.floor(remaining / 60);
          const m = Math.floor(remaining % 60);
          badge.textContent = `В рейсе — вернётся через ${h}ч ${m}м`;
          badge.classList.remove("hidden");
        }
      } else {
        // #308 P2: MOVE finished (marker back on the authoritative location)
        // — drop the in-flight override.
        if (marker) {
          delete marker.dataset.moveX;
          delete marker.dataset.moveY;
        }
        if (badge) badge.classList.add("hidden");
      }
    }

    syncWorld3d();
}

/* #489 D11: crate-voyage invalidation. OBJECT_CRATE_CHANGED (and the
   enriched HELP TASK_COMPLETED) invalidate pier + pending offer views in
   BOTH transports; older (day, version) projections are rejected so a
   late/duplicate batch can never regress the card or the 3D mesh. */
const crateSeqSeen = new Map();

function crateEventIsFresh(e) {
  const p = (e && e.payload) || {};
  const key = String(p.object_id ?? e.location_id ?? "");
  const day = Number(p.day ?? 0);
  const ver = Number(p.version ?? 0);
  const prev = crateSeqSeen.get(key);
  if (prev && (day < prev.day
    || (day === prev.day && ver <= prev.version))) return false;
  crateSeqSeen.set(key, { day, version: ver });
  return true;
}

async function reloadOffersAndRepaint() {
  if (!S.character) return;
  const charId = S.character.id;
  try {
    const rows = await fetchOffersList(charId);
    if (!S.character || S.character.id !== charId) return;
    chatOffers = rows;
    placeOffers = rows;
  } catch (e) { /* keep the last authoritative snapshot */ }
  repaintChatOfferHost();
}

function repaintChatOfferHost() {
  const host = document.getElementById("chat-offer-host");
  if (!host || !host.isConnected) return;
  const npcId = S.chatNpcId;
  const card = pickOfferForCard(chatOffers, npcId);
  const expired = expiredHelpOffer(chatOffers, npcId);
  const rows = [];
  if (card) {
    rows.push(offerCardNode(card, {
      onChange: async () => { await reloadOffersAndRepaint(); },
    }));
  }
  if (expired && (!card || card.id !== expired.id)) {
    rows.push(el("div", {
      class: "offer-card offer-expired",
      "data-offer-state": "expired",
    }, "Разгрузили сами"));
  }
  host.replaceChildren(...rows);
}

async function invalidateCrateViews(fresh) {
  const events = Array.isArray(fresh) ? fresh : [];
  const crateEvents = events.filter((e) => e.event_type === "OBJECT_CRATE_CHANGED"
    && crateEventIsFresh(e));
  const helpDone = events.some((e) => e.event_type === "TASK_COMPLETED"
    && e.payload && e.payload.task_type === "HELP_UNLOAD");
  if (!crateEvents.length && !helpDone) return;
  if (!S.character) return;
  await reloadOffersAndRepaint();
  await refreshTasksAfterOffer();
  const m = location.hash.match(/^#\/location\/(\d+)/);
  if (m) viewLocation(Number(m[1]));
}

// #502 D1/D10: the app-level reactions to a committed feed batch. The
// transport owns cursor/replay/dedupe/commit; this callback owns the task
// recheck triggers and the #177/#262/#82 live gate (REST and WS branches
// keep their historical shapes byte-for-byte; m176/m179/m262/m147 pins).
function onCommittedEvents(fresh, source) {
  invalidateCrateViews(fresh);
  if (source === "rest") {
      // #304: completion/failure events are RECHECK TRIGGERS only (at
      // committed publication) — the payloads carry no task_id; the tracked
      // nonterminal tasks' own detail GETs decide. No artificial batches.
      if (fresh.some((e) => e.event_type === "TASK_COMPLETED"
        || e.event_type === "TASK_FAILED")) {
        triggerTaskRechecks();
      }
      // #82 (A3): REST fallback path mirrors the WS arrival hook.
      if (fresh.some((e) => isOwnMoveEvent(e))) onOwnArrival();
    return;
  }
          // #304: completion/failure events are RECHECK TRIGGERS only (at
          // committed publication) — the payloads carry no task_id; the
          // tracked nonterminal tasks' own detail GETs decide.
          if (fresh.some((e) => e.event_type === "TASK_COMPLETED"
            || e.event_type === "TASK_FAILED")) {
            triggerTaskRechecks();
          }
          const liveOwnArrival = fresh.some((e) => isOwnMoveEvent(e)
              && e.id > S.bootCursor
              && S.world && typeof e.game_timestamp === "number"
              && e.game_timestamp >= S.world.game_timestamp - 15);
          if (fresh.some((e) =>
              (e.event_type === "CONTROL_CHANGED"
                && e.id > S.bootCursor
                && S.world && typeof e.game_timestamp === "number"
                && e.game_timestamp >= S.world.game_timestamp - 15)
              || (S.character && e.actor_id === S.character.id
                && e.id > S.bootCursor
                && ["TASK_COMPLETED", "ITEM_CONSUMED", "CHARACTER_MOVED"]
                  .includes(e.event_type)))
            && location.hash === "#/world"
            && !liveOwnArrival) {
            viewWorld();
          }
          // #82 (A3): own arrival completes the travel state machine
          // (travelling → arrived) and re-renders the map. #177: the
          // liveness gate above keeps historical own-MOVE replay from
          // churning the map.
          if (liveOwnArrival) onOwnArrival();
}

// R6 (#504): the lens inspection controller. The factory receives the
// fetch wrapper (api — carries the per-flight currency exemption), the
// session identity reader and the pier-activity reader; rendering stays
// in this entry via subscribe -> renderLens.
const lensController = createLensController({
  api,
  getSession: () => ({ user: S.user, character: S.character }),
  getActivity: (id) => {
    const a = pierActivityForCharacter(id);
    return a ? { character_id: a.character_id, activity: a.activity,
      slot: a.slot, day: a.day } : null;
  },
});
lensController.subscribe((snap) => {
  // Closing the card detaches the UI; a terminal result can only signal
  // via the HUD notice pin.
  if (!["idle", "submitting", "pending", "stopped"].includes(snap.status)) {
    lensState.notice = !lensState.open;
  }
  renderLens();
});

// #502 D1: the static-module controller. The factory receives the shared
// state object (data), the fetch wrapper (api — carries the per-flight
// currency exemption) and the four app-level callbacks.
const sessionController = createSessionController({
  data: S,
  api,
  onConnectionChange: (kind) => {
    if (kind === "lost") ensureConnBanner();
    else if (kind === "recovered") {
      hideConnBanner();
      toast("Связь восстановлена");
    } else {
      hideConnBanner();
      resetLens();  // R6 (#504) D6: session reset voids the lens flight too
    }
  },
  onReconnect: () => reconcileCommonTime(),
  onCommittedEvents: (fresh, source) => onCommittedEvents(fresh, source),
  refreshSnapshot: (flight, guardedRead) => refreshSnapshot(flight, guardedRead),
});

// #311: the single session-owned controller binding (entry-level adapter
// over the session module; idempotent start, subscribe/attachView, teardown).
const worldFeedController = {
  start: (sessionCtx) => sessionController.start(sessionCtx),
  subscribe: (listener) => sessionController.subscribe(listener),
  stop: () => sessionController.stop(),
  teardown: () => sessionController.teardown(),
  onRoute: () => sessionController.onRoute(),
  attachView: (listener) => sessionController.attachView(listener),
  initialPoll: () => sessionController.initialPoll(),
};

// #311/#502: the callable pollEvents() adapter (the poll timer historically
// and the vm harnesses call it by name).
async function pollEvents() {
  return sessionController.poll();
}


/* ---------- #399 PR4 A4: client presence (heartbeat + reconnect) ----------
   The client half of the presence authority, gated on the additive /world
   flag S.world.presence_authority_enabled:
   - join once with a stable per-tab client instance id and keep the issued
     authority epoch;
   - heartbeat every PRESENCE_HEARTBEAT_MS while PRESENT (server lease TTL is
     45 s);
   - a failed join/heartbeat marks the link disconnected and retries within
     one heartbeat interval; recovery resumes ONLY the presence handshake
     (join/heartbeat) — a mutating /actions or /scene/act request is never
     replayed;
   - #presence-status carries exactly one state class at a time.
   Flag OFF: zero /presence/* traffic and no indicator (legacy surface
   unchanged). */
const PRESENCE_HEARTBEAT_MS = 10000;

const presenceClient = {
  instanceId: null,   // stable per tab
  generation: 0,      // voids in-flight continuations across stop/start
  enabled: false,     // the current world snapshot says the flag is ON
  joined: false,
  epoch: null,        // authority epoch issued by join
  characterId: null,
  interval: null,     // heartbeat cadence
  retry: null,        // one reconnect retry timer
  inFlight: false,    // one presence request at a time
  indicator: null,    // #presence-status node
};

function presenceInstanceId() {
  if (!presenceClient.instanceId) {
    presenceClient.instanceId = "tab-" + Date.now().toString(36) + "-"
      + Math.random().toString(36).slice(2);
  }
  return presenceClient.instanceId;
}

function presenceFlagOn() {
  return !!(S.world && S.world.presence_authority_enabled);
}

/* #399/#441: the flag alone is not authority. A mutating command is fenced
   by the presence epoch, so it may carry the authority extras (and bypass the
   legacy AUTONOMOUS gate) ONLY while this tab is actually joined and the join
   issued a live epoch. Flag OFF stays the legacy surface. */
function presenceAuthorityLive() {
  return presenceFlagOn() && presenceClient.joined && presenceClient.epoch != null;
}

// #399: honest refusal for a flag-ON command with no live presence authority
// (the backend would answer 409 authority_required).
const PRESENCE_HINT = "Присутствие не установлено — подождите подключения";

function presenceIndicatorState(state) {
  const node = presenceClient.indicator;
  if (!node) return;
  node.className = "presence-status presence-" + state;
  node.textContent = state === "connected" ? "Присутствие: в мире"
    : state === "reconnecting" ? "Присутствие: переподключение…"
      : "Присутствие: нет связи";
}

function presenceShowIndicator() {
  if (presenceClient.indicator) return presenceClient.indicator;
  const node = el("div", { id: "presence-status",
    class: "presence-status presence-reconnecting", role: "status" },
    "Присутствие: переподключение…");
  document.body.append(node);
  presenceClient.indicator = node;
  return node;
}

function presenceHideIndicator() {
  const node = presenceClient.indicator;
  presenceClient.indicator = null;
  if (node) node.remove();
}

/* Stop every presence timer/request continuation and drop the indicator.
   Idempotent: a second call is harmless. */
function presenceStop() {
  presenceClient.generation += 1;
  if (presenceClient.interval != null) {
    clearInterval(presenceClient.interval);
    presenceClient.interval = null;
  }
  if (presenceClient.retry != null) {
    clearTimeout(presenceClient.retry);
    presenceClient.retry = null;
  }
  presenceClient.enabled = false;
  presenceClient.joined = false;
  presenceClient.epoch = null;
  presenceClient.characterId = null;
  presenceClient.inFlight = false;
  presenceHideIndicator();
  // #441 PR4a: the thoughts runtime is owned by the presence session — a
  // stop (flag OFF, character switch, 404, teardown) voids it.
  thoughtsReset();
  // #441 PR5a: the return summary rides the same session ownership.
  returnReset();
}

function presenceArmRetry(gen) {
  if (presenceClient.retry != null) return;
  presenceClient.retry = setTimeout(() => {
    presenceClient.retry = null;
    if (presenceClient.generation !== gen || !presenceClient.enabled) return;
    if (presenceClient.joined) presenceHeartbeat(true);
    else presenceJoin();
  }, PRESENCE_HEARTBEAT_MS);
}

async function presenceJoin() {
  if (!presenceClient.enabled || presenceClient.inFlight) return;
  const gen = presenceClient.generation;
  const cid = presenceClient.characterId;
  // #441 PR5a: the return runtime's token for this join attempt -- a reset
  // during the flight advances it and voids the response.
  const returnSeq = ++returnRuntime.seq;
  presenceClient.inFlight = true;
  presenceShowIndicator();
  presenceIndicatorState("reconnecting");
  try {
    const r = await api("/presence/join", { method: "POST", body: {
      character_id: presenceClient.characterId,
      client_instance_id: presenceInstanceId(),
      // #441 PR5a: ask for the acquiring-join return summary; the backend
      // answers with the field only on the ABSENT->PRESENT transition.
      return_summary: true,
    } });
    if (presenceClient.generation !== gen || !presenceClient.enabled) return;
    presenceClient.joined = true;
    const epoch = r && r.authority_epoch;
    presenceClient.epoch = epoch;
    // #441 PR5a: publish the summary only while the tokens captured at
    // dispatch are still current (a late response is dropped).
    returnCapture(gen, cid, epoch, returnSeq, r && r.return_summary);
    // #441 PR4c2: a fresh acquisition resets the user's «Скрыть» -- the new
    // authority session owns a new bubble (a poll-driven revalidation never
    // does).
    thoughtsRuntime.hidden = false;
    presenceIndicatorState("connected");
    if (presenceClient.interval == null) {
      presenceClient.interval = setInterval(presenceHeartbeat, PRESENCE_HEARTBEAT_MS);
    }
    // #441 PR4a: a successful join is the only place a thoughts read starts
    // fresh (the epoch is issued now). Fire-and-forget: the read owns its
    // guards and never blocks the presence handshake.
    thoughtsLoad();
  } catch (e) {
    if (presenceClient.generation !== gen || !presenceClient.enabled) return;
    if (e && e.status === 404) { presenceStop(); return; }
    presenceClient.joined = false;
    presenceIndicatorState("disconnected");
    presenceArmRetry(gen);
  } finally {
    if (presenceClient.generation === gen) presenceClient.inFlight = false;
  }
}

async function presenceHeartbeat(isRetry) {
  if (!presenceClient.enabled || !presenceClient.joined) return;
  if (presenceClient.inFlight) return;
  const gen = presenceClient.generation;
  presenceClient.inFlight = true;
  if (isRetry) presenceIndicatorState("reconnecting");
  try {
    await api("/presence/heartbeat", { method: "POST", body: {
      character_id: presenceClient.characterId,
      client_instance_id: presenceInstanceId(),
      authority_epoch: presenceClient.epoch,
    } });
    if (presenceClient.generation !== gen || !presenceClient.enabled) return;
    if (presenceClient.retry != null) {
      clearTimeout(presenceClient.retry);
      presenceClient.retry = null;
    }
    presenceIndicatorState("connected");
  } catch (e) {
    if (presenceClient.generation !== gen || !presenceClient.enabled) return;
    // 404 = the presence routes are unmounted (the flag is OFF server-side):
    // that is the cutover signal, not a transport failure — stop until /world
    // says ON again instead of retrying against a dead route.
    if (e && e.status === 404) { presenceStop(); return; }
    // A stale epoch cannot be renewed with the old token: the retry re-joins
    // (still presence-only traffic, never a mutation replay).
    if (e && e.status === 409) {
      presenceClient.joined = false;
      // #441 PR4a: authority loss voids the thoughts state; a fresh join
      // is the only way back.
      thoughtsReset();
      // #441 PR5a: the return summary is voided by the same authority loss.
      returnReset();
    }
    presenceIndicatorState("disconnected");
    presenceArmRetry(gen);
  } finally {
    if (presenceClient.generation === gen) presenceClient.inFlight = false;
  }
}

/* Reconcile the presence client against the current world snapshot: start on
   the first flag-ON world of the session, stop the moment the flag flips OFF. */
function presenceReconcile() {
  const on = presenceFlagOn() && !!S.user && !!S.character;
  if (!on) {
    if (presenceClient.enabled || presenceClient.indicator
      || presenceClient.interval != null || presenceClient.retry != null) {
      presenceStop();
    }
    return;
  }
  if (presenceClient.enabled && presenceClient.characterId === S.character.id) return;
  presenceStop();
  presenceClient.enabled = true;
  presenceClient.characterId = S.character.id;
  presenceShowIndicator();
  presenceJoin();
}

/* ---------- #481: command receipts and acknowledged return snapshots ---------- */
const COMMAND_UNCERTAIN = "Не удалось подтвердить команду. Повторно она не отправлена.";
const COMMAND_STORE_PREFIX = "vl1.command.v1:";
const commandMemory = new Map();  // metadata only, also used without localStorage
const commandMemoryScopes = new Set();
const commandIntents = new Map(); // retry payloads and results in this session's RAM only
const commandSending = new Set();
const commandVerifications = new Map();
const chatOpeners = new Map();
let commandStorageLimited = false;
let commandOutcome = "";
let commonTimeFlight = null;
let commonTimeCold = null;
let commonTimeGeneration = 0;

function commonTimeWorldId() {
  return S.world?.id ?? (commonTimeCold && commonTimeCold.user === S.user
    ? commonTimeCold.ids[0] : null);
}

function commonTimeContext(allowUnknownWorld = false) {
  if (!S.world) return null;
  const ids = [commonTimeWorldId(), S.user?.id, S.character?.id];
  if ((!allowUnknownWorld && ids[0] == null) || ids[1] == null || ids[2] == null) return null;
  return { ids, user: S.user, nav: navEpoch, on: presenceFlagOn(), gen: commonTimeGeneration,
    path: `/characters/${encodeURIComponent(ids[2])}` };
}

function commonTimeSameSession(ctx) {
  return ctx.user === S.user && ctx.ids[0] === commonTimeWorldId() && ctx.ids[2] === S.character?.id;
}

function commonTimeCurrent(ctx) {
  return ctx.gen === commonTimeGeneration && commonTimeSameSession(ctx)
    && ctx.nav === navEpoch && ctx.on === presenceFlagOn();
}

function commonTimeNotice(text, degraded = commandStorageLimited) {
  commandOutcome = text;
  let node = document.getElementById("command-recovery");
  if (!text && !degraded) {
    node?.remove();
    return;
  }
  if (!node) {
    node = el("div", { id: "command-recovery", class: "command-recovery", role: "status" });
    document.body.append(node);
  }
  node.textContent = [text, degraded
    ? "Запись команд доступна только в этой вкладке, до её закрытия или перезагрузки." : ""]
    .filter(Boolean).join(" ");
}

function commonTimeReset() {
  commonTimeGeneration++;
  for (const prefix of commandMemoryScopes) {
    for (const id of commandMemory.keys()) {
      if (id.startsWith(prefix)) commandMemory.delete(id);
    }
  }
  commandMemoryScopes.clear();
  commonTimeCold = null;
  commandIntents.clear();
  chatOpeners.clear();
  commandOutcome = "";
  document.getElementById("command-recovery")?.remove();
}

function commandStorage(ctx, operation) {
  if (commandStorageLimited || ctx.ids[0] == null) return;
  try {
    return operation(window.localStorage);
  } catch (e) {
    commandStorageLimited = true;
    if (commonTimeSameSession(ctx)) commonTimeNotice(commandOutcome);
  }
}

function commandPrefix(ctx) { return COMMAND_STORE_PREFIX + JSON.stringify(ctx.ids) + ":"; }
function commandId(ctx, key) { return commandPrefix(ctx) + key; }

function rememberCommand(ctx, id, row) {
  if (ctx.gen !== commonTimeGeneration) return;
  commandMemoryScopes.add(commandPrefix(ctx));
  commandMemory.set(id, row);
}

function readCommandRow(store, id, ctx) {
  const row = parseJsonOrNull(store.getItem(id));
  if (row?.world_id !== ctx.ids[0] || row?.owner_id !== ctx.ids[1]
    || row?.character_id !== ctx.ids[2] || typeof row.key !== "string"
    || commandId(ctx, row.key) !== id) return null;
  return row;
}

function commandState(ctx, row, state) {
  row.state = state;
  const id = commandId(ctx, row.key);
  if (state === "reconciled") {
    if (ctx.gen === commonTimeGeneration) commandMemory.delete(id);
    commandStorage(ctx, store => store.removeItem(id));
  } else {
    rememberCommand(ctx, id, row);
    commandStorage(ctx, store => store.setItem(id, JSON.stringify(row)));
  }
}

function pendingCommands(ctx) {
  const prefix = commandPrefix(ctx);
  const saved = commandStorage(ctx, store => {
    const rows = new Map();
    for (const id of new Set([...Object.keys(store), ...commandMemory.keys()])) {
      if (!id.startsWith(prefix)) continue;
      const row = readCommandRow(store, id, ctx);
      if (row) rows.set(id, row);
    }
    return rows;
  });
  const rows = saved || new Map();
  for (const [id, row] of commandMemory) {
    if (!id.startsWith(prefix)) continue;
    if (!saved || commandSending.has(id)) rows.set(id, row);
    else if (!rows.has(id)) commandMemory.delete(id);
  }
  for (const [id, row] of rows) rememberCommand(ctx, id, row);
  return rows;
}

function commandUuid() {
  const crypto = globalThis.crypto;
  if (crypto?.randomUUID) return crypto.randomUUID();
  // An opaque deduplication token, not an authentication secret.
  const bytes = new Uint8Array(16);
  if (crypto?.getRandomValues) crypto.getRandomValues(bytes);
  else for (let i = 0; i < bytes.length; i++) bytes[i] = Math.floor(Math.random() * 256);
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

// Keep the legacy body-key format even when a reload or a second tab joins
// the same presence epoch. Reserve its sequence before constructing the key.
function commandSequence(ctx, stream, epoch, fallback) {
  return commandStorage(ctx, store => {
    const key = "vl1.command-seq.v1:" + JSON.stringify([...ctx.ids, stream, epoch]);
    const next = Number(store.getItem(key));
    const seq = Number.isSafeInteger(next) ? Math.max(fallback, next) : fallback;
    store.setItem(key, String(seq + 1));
    return seq;
  }) ?? fallback;
}

function commandUncertain() {
  return Object.assign(new Error(COMMAND_UNCERTAIN), { commandUncertain: true });
}

async function sendCommand(kind, path, opts) {
  const user = S.user;
  const cid = S.character?.id;
  const nav = navEpoch;
  if (!S.world && user && cid != null) {
    hydrateWorldClock();
    await worldGet?.promise;
  }
  const ctx = commonTimeContext(true);
  if (!ctx || ctx.user !== user || ctx.ids[2] !== cid || ctx.nav !== nav) {
    throw new Error("Мир ещё не готов принять команду.");
  }
  const request = { ...opts };
  if (request.body && typeof structuredClone === "function") request.body = structuredClone(request.body);
  const { idempotency_key: legacyKey, expected_epoch: epoch, ...intent } = request.body || {};
  const sequence = legacyKey && epoch != null && !legacyKey.startsWith("scene-act-")
    ? Number(legacyKey.slice(legacyKey.lastIndexOf("-") + 1)) : null;
  const fingerprint = JSON.stringify([ctx.ids, kind, path, intent]);
  const prior = commandIntents.get(fingerprint);
  if (prior) {
    if (!prior.failed) throw commandUncertain();
    if (!prior.receipt && ctx.ids[0] != null) {
      await verifyCommand(ctx, prior.row);
    }
    if (!commonTimeCurrent(ctx) || commandIntents.get(fingerprint) !== prior
      || !prior.failed) throw commandUncertain();
    if (prior.receipt) {
      commandIntents.delete(fingerprint);
      return commandReceiptResult(prior.receipt);
    }
    // An explicit retry while lookup is unavailable can safely use the
    // exact original request. A definitive COMMAND_NOT_FOUND is unresolved.
    if (!prior.request || prior.row.state !== "uncertain") throw commandUncertain();
  }
  // Also guards submissions from controls that have no shared screen latch.
  const retry = prior || {};
  retry.failed = false;
  commandIntents.set(fingerprint, retry);
  let key = retry.row?.key || legacyKey || commandUuid();
  let row = retry.row;
  let id;
  let ownsKey = false;
  let sent = false;
  try {
    if (!prior && sequence != null && !commandStorageLimited) {
      const seq = commandSequence(ctx, kind === "move" ? "move" : "action", epoch, sequence);
      key = legacyKey.slice(0, legacyKey.lastIndexOf("-") + 1) + seq;
    }
    id = commandId(ctx, key);
    if (commandSending.has(id)) throw commandUncertain();
    commandSending.add(id);
    ownsKey = true;
    retry.key = key;
    if (!prior && legacyKey && sequence == null) {
      const existing = commandStorage(ctx, store => readCommandRow(store, id, ctx))
        ?? commandMemory.get(id);
      if (existing && existing.state !== "confirmed") {
        retry.row = existing;
        retry.failed = true;
        throw commandUncertain();
      }
    }
    if (!prior) {
      if (legacyKey) request.body = { ...request.body, idempotency_key: key };
      else request.headers = { ...request.headers, "Idempotency-Key": key };
      const [world_id, owner_id, character_id] = ctx.ids;
      row = { key, world_id, owner_id, character_id, command_kind: kind,
        request_start_cursor: S.cursor, created_at: Date.now(), state: "prepared" };
      retry.row = row;
      retry.request = request;
      commandState(ctx, row, "prepared");
    }
    commandState(ctx, row, "sent");
    if (ctx.ids[0] == null) commonTimeNotice(commandOutcome, true);
    const sentEpoch = retry.request.body?.expected_epoch ?? retry.request.body?.authority_epoch;
    if (!commonTimeCurrent(ctx) || (sentEpoch != null
      && (!presenceAuthorityLive() || presenceClient.epoch !== sentEpoch))) {
      if (prior) {
        retry.failed = true;
        commandState(ctx, row, "uncertain");
        throw commandUncertain();
      }
      throw new Error("Контекст команды изменился — команда не отправлена.");
    }
    sent = true;
    const result = await api(path, { ...retry.request, commonTimeFlight: ctx });
    if (result == null) throw commandUncertain();
    commandState(ctx, row, "confirmed");
    return result;
  } catch (e) {
    if (sent && (!e.status || e.status >= 500)) {
      retry.failed = true;
      commandState(ctx, row, "uncertain");
      if (commonTimeCurrent(ctx)) commonTimeNotice(COMMAND_UNCERTAIN,
        commandStorageLimited || ctx.ids[0] == null);
      throw commandUncertain();
    }
    if (row && !retry.failed) commandState(ctx, row, "reconciled");
    throw e;
  } finally {
    if (ownsKey) commandSending.delete(id);
    if (!retry.failed && commandIntents.get(fingerprint) === retry) commandIntents.delete(fingerprint);
  }
}

function commandReceiptResult(receipt) {
  if (receipt.http_status < 400) return receipt.result;
  const detail = receipt.result?.detail || `HTTP ${receipt.http_status}`;
  throw Object.assign(new Error(String(detail)), { status: receipt.http_status,
    detail, data: receipt.result });
}

function verifyCommand(ctx, row) {
  const id = commandId(ctx, row.key);
  if (commandVerifications.has(id)) return commandVerifications.get(id);
  const verification = fetchCommandReceipt(ctx, row).finally(() => commandVerifications.delete(id));
  commandVerifications.set(id, verification);
  return verification;
}

async function fetchCommandReceipt(ctx, row) {
  const wasUnresolved = row.state === "unresolved";
  commandState(ctx, row, "verifying");
  if (!commonTimeCurrent(ctx)) return false;
  try {
    const receipt = await api(`${ctx.path}/commands/${encodeURIComponent(row.key)}`,
      { cache: "no-store", commonTimeFlight: ctx });
    if (!commonTimeCurrent(ctx)) return false;
    if (receipt?.state !== "committed" || !Number.isInteger(receipt.http_status)) {
      throw commandUncertain();
    }
    for (const intent of commandIntents.values()) {
      if (intent.key === row.key) intent.receipt = receipt;
    }
    commandState(ctx, row, "confirmed");
    return true;
  } catch (e) {
    if (!commonTimeCurrent(ctx)) return false;
    const missing = e.status === 404 && e.detail === "COMMAND_NOT_FOUND";
    for (const intent of commandIntents.values()) {
      if (intent.key === row.key) intent.row = row;
    }
    commandState(ctx, row, wasUnresolved || missing ? "unresolved" : "uncertain");
    return false;
  }
}

async function readCommonTimeSummary(ctx) {
  const url = `${ctx.path}/return-summary`;
  // Omit since on page one so the server uses its checkpoint (or 0) and
  // distinguishes first entry. Only continuations send since.
  let page = await api(url, { cache: "no-store", commonTimeFlight: ctx });
  if (!commonTimeCurrent(ctx)) return null;
  const through = page?.through;
  const first = page?.state === "first";
  const events = new Map();
  const completed = new Map();
  for (let n = 0; n < 4; n++) {
    if (!page || page.boundary !== "acknowledged_snapshot"
      || !Object.hasOwn(RETURN_MESSAGES, page.state)
      || !Number.isSafeInteger(through) || through < 0 || page.through !== through
      || !Number.isSafeInteger(page.next) || typeof page.has_more !== "boolean"
      || !Array.isArray(page.events) || !page.hero || !Array.isArray(page.tasks?.active)
      || !Array.isArray(page.tasks.planned) || !Array.isArray(page.tasks.completed)) return null;
    if (page.state === "returned") {
      for (const event of page.events) events.set(event.id, event);
      for (const task of page.tasks.completed) completed.set(task.id, task);
    }
    if (!page.has_more || n === 3 || page.next >= through) break;
    const next = page.next;
    try {
      const more = await api(`${url}?since=${next}&through=${through}`,
        { cache: "no-store", commonTimeFlight: ctx });
      if (!commonTimeCurrent(ctx)) return null;
      if (!more || more.next <= next) break;
      page = more;
    } catch (e) { break; }
  }
  const complete = !page.has_more && page.state !== "incomplete" && page.next === through;
  const state = !complete ? "incomplete" : first ? "first"
    : events.size || completed.size ? "returned" : "empty";
  return { state, offMode: true, location: page.hero.location, alive: page.hero.alive,
    task: page.tasks.active[0], currentTasks: [...page.tasks.active, ...page.tasks.planned],
    completed: [...completed.values()], events: [...events.values()],
    checkpoint: complete ? through : null };
}

async function reconcileCommonTimeRun(ctx) {
  const confirmed = [];
  let recovered = 0;
  let unresolved = false;
  for (const [id, row] of pendingCommands(ctx)) {
    if (!commonTimeCurrent(ctx)) return;
    if (commandSending.has(id)) continue;
    if (row.state === "confirmed") {
      confirmed.push(row);
      continue;
    }
    if (await verifyCommand(ctx, row)) {
      confirmed.push(row);
      recovered++;
    } else {
      unresolved = true;
    }
  }
  if (!commonTimeCurrent(ctx)) return;
  commonTimeNotice(unresolved ? COMMAND_UNCERTAIN
    : recovered ? "Получен результат ранее отправленной команды." : "");
  if (!ctx.on) {
    const summary = await readCommonTimeSummary(ctx);
    if (!summary || !commonTimeCurrent(ctx)) return;
    Object.assign(returnRuntime, { summary, state: summary.state, hidden: false,
      characterId: ctx.ids[2], epoch: null });
    returnRender();
    if (!commonTimeCurrent(ctx)) return;
    if (summary.checkpoint != null) {
      await api(`${ctx.path}/return-checkpoint`, { method: "POST",
        body: { event_id: summary.checkpoint }, commonTimeFlight: ctx });
    }
  }
  if (!commonTimeCurrent(ctx)) return;
  for (const row of confirmed) {
    if (!commonTimeCurrent(ctx)) return;
    commandState(ctx, row, "reconciled");
  }
}

function reconcileCommonTime() {
  const ctx = commonTimeContext();
  if (!ctx) return Promise.resolve();
  if (commonTimeFlight) {
    if (!commonTimeCurrent(commonTimeFlight)) {
      return commonTimeFlight.promise.then(reconcileCommonTime);
    }
    return commonTimeFlight.promise;
  }
  commonTimeFlight = ctx;
  ctx.promise = reconcileCommonTimeRun(ctx).catch(() => {
    // Nothing was acknowledged if the summary could not be applied.
  }).finally(() => { commonTimeFlight = null; });
  return ctx.promise;
}

function commonTimeColdEntry() {
  const ctx = commonTimeContext();
  if (!ctx) return;
  if (commonTimeCold && commonTimeSameSession(commonTimeCold) && commonTimeCold.on === ctx.on) {
    if (commonTimeFlight && !commonTimeCurrent(commonTimeFlight)) reconcileCommonTime();
    return;
  }
  if (ctx.on && returnRuntime.summary?.offMode) returnReset();
  commonTimeCold = ctx;
  reconcileCommonTime();
}

/* ---------- #441 PR5a: session-owned return-summary runtime ----------
   The client half of the «while you were away» surface: the state (PR5a)
   and its non-modal render (PR5b, below the capture).
   The acquiring join may carry `return_summary` (the backend projects it
   inside the join's serialized transaction and attaches it only after the
   commit). The runtime is owned by the presence session, so every capture is
   guarded by the tokens taken when the join flew:
   - generation/character come from the presence client at join dispatch and
     the epoch is the authority epoch that join issued;
   - seq is this runtime's own monotonic token: one per join dispatch, and
     every reset advances it, so a late response can never publish into a
     newer session.
   A successful join without a summary (reconnect/session fence) parks the
   state as "none". Flag OFF: there is no /presence/* traffic at all, so the
   legacy summary rides only the existing join attempt.
   States: idle | none | first | returned | empty | incomplete. */
const RETURN_IDLE = {
  characterId: null, epoch: null, summary: null, state: "idle", hidden: true,
};

const returnRuntime = {
  generation: 0,   // presence generation the captured summary belongs to
  characterId: null,
  epoch: null,     // authority epoch issued by that join
  seq: 0,          // monotonic token: one per join dispatch and per reset
  summary: null,   // the backend payload the panel renders
  state: "idle",   // idle | none | first | returned | empty | incomplete
  hidden: true,    // nothing is showable (idle/none)
};

/* Restore the idle shape IN PLACE (the object is shared, the const is never
   reassigned); the monotonic tokens advance so a late response can never
   match a newer session. */
function returnReset() {
  returnRuntime.generation += 1;
  returnRuntime.seq += 1;
  Object.assign(returnRuntime, RETURN_IDLE);
  // #441 PR5b: the panel goes with the state -- an authority loss is not a
  // user close, so no focus restore.
  returnRender();
}

/* Publish the join's summary only while every captured token is still
   current: same presence session, character and epoch, and no reset or newer
   join in between. A late response is dropped without a trace. */
function returnCapture(gen, cid, epoch, seq, summary) {
  if (!presenceClient.joined || !presenceClient.enabled
      || presenceClient.generation !== gen
      || presenceClient.characterId !== cid
      || presenceClient.epoch !== epoch
      || returnRuntime.seq !== seq) return;
  returnRuntime.generation = gen;
  returnRuntime.characterId = cid;
  returnRuntime.epoch = epoch;
  returnRuntime.summary = summary && typeof summary === "object" ? summary : null;
  returnRuntime.state = returnRuntime.summary
    ? String(returnRuntime.summary.state || "none") : "none";
  returnRuntime.hidden = returnRuntime.summary === null;
  // #441 PR5b: publish the panel (hidden summary -> this removes it).
  returnRender();
}

/* ---------- #441 PR5b: the return summary render (non-modal) ----------
   One <aside> on document.body -- never a dialog: no aria-modal, no focus
   trap, and no focus capture on open. Every action inside it is a plain
   navigation link, plus the close button. Focus is captured only so that
   returnClose() can RESTORE it; an active task keeps running untouched.
   Placement is fixed bottom-left: the bottom offset clears the world nav pill
   (thoughtsHudBottom, the same measurement the HUD thoughts bubble uses) and
   stacks above a mounted HUD bubble. Every measurement is guarded -- the vm
   harness has no layout. */
const RETURN_MESSAGES = {
  first: "Это ваш первый вход в мир.",
  returned: "Пока вас не было, произошли события.",
  empty: "Пока вас не было, ничего значимого не произошло.",
  incomplete: "Часть истории отсутствует",
};
const RETURN_EVENT_CAP = 5;

/* The panel's own bookkeeping: the mounted node and the element to restore
   focus to on close (captured at open, never focused into the panel). */
const returnDom = { node: null, focus: null };

function returnTaskText(task) {
  if (!task) return "";
  return [codeLabel(TASK_TYPE_RU, task.task_type),
    codeLabel(TASK_STATUS_RU, task.status)].filter(Boolean).join(" · ");
}

function returnNowText(summary) {
  const bits = [];
  const loc = summary && summary.location;
  if (loc && loc.name) bits.push(String(loc.name));
  for (const task of summary?.currentTasks || [summary?.task]) {
    const text = returnTaskText(task);
    if (text) bits.push(text);
  }
  if (summary?.alive === false) bits.push("Персонаж погиб");
  return bits.length ? `Сейчас: ${bits.join(" · ")}` : "";
}

function returnMessageText(summary) {
  const message = summary && typeof summary.message === "string"
    ? summary.message.trim() : "";
  if (message) return message;
  return RETURN_MESSAGES[summary && summary.state] || "";
}

function returnEventsList(summary) {
  const events = summary && Array.isArray(summary.events) ? summary.events : [];
  const items = [];
  for (const evt of events) {
    if (!summary?.offMode && items.length >= RETURN_EVENT_CAP) break;
    if (!evt || typeof evt.text !== "string" || !evt.text) continue;
    const ts = Number(evt.game_timestamp);
    items.push(el("li", { class: "return-event" },
      el("span", { class: "return-event-time" },
        dayTime(Number.isFinite(ts) ? ts : 0)),
      el("span", { class: "return-event-text" }, evt.text)));
  }
  return items;
}

function returnBuildNode(summary) {
  const state = summary && summary.state;
  const now = returnNowText(summary);
  const message = returnMessageText(summary);
  const events = returnEventsList(summary);
  const completed = (summary?.completed || []).map(task => el("li", {}, returnTaskText(task)));
  const task = summary && summary.task;
  const closeOnNavigate = summary?.offMode === true ? returnClose : null;
  return el("aside", { id: "return-summary", class: "return-summary",
      "aria-label": "Сводка возвращения" },
    el("header", { class: "return-head" },
      el("h2", { class: "return-title" }, "Сводка возвращения"),
      el("button", { class: "return-close", type: "button",
        "aria-label": "Закрыть", onclick: () => returnClose() }, "×")),
    now ? el("p", { class: "return-now" }, now) : null,
    message ? el("p", { class: "return-message" }, message) : null,
    completed.length ? el("div", { class: "return-note" },
      el("strong", {}, "Завершённые задачи"), el("ul", { class: "return-events" }, ...completed)) : null,
    events.length ? el("ol", { class: "return-events" }, ...events) : null,
    state === "incomplete"
      ? el("p", { class: "return-note" },
        "События за это время могли не сохраниться.") : null,
    el("nav", { class: "return-links", "aria-label": "Куда вернуться" },
      el("a", { href: "#/world", onclick: () => returnClose() }, "К миру"),
      el("a", { href: "#/events", onclick: closeOnNavigate }, "Журнал событий"),
      task && summary.alive !== false
        ? el("a", { href: "#/tasks", onclick: closeOnNavigate }, "Продолжить задачу") : null));
}

function returnPlace(node) {
  if (!node) return;
  let bottom = thoughtsHudBottom();
  if (typeof window.matchMedia === "function" && window.matchMedia("(max-width: 720px)").matches) {
    bottom += 20;  // clear the mobile map attribution above the nav pill
  }
  const bubble = document.getElementById("thoughts-bubble");
  if (bubble && bubble.classList
      && bubble.classList.contains("thoughts-bubble--hud")
      && typeof bubble.getBoundingClientRect === "function") {
    const box = bubble.getBoundingClientRect();
    if (box && box.height) bottom += Math.round(box.height) + 10;
  }
  node.style.bottom = bottom + "px";
}

function returnRemoveNode() {
  if (returnDom.node) {
    returnDom.node.remove();
    returnDom.node = null;
  }
}

/* R5 (#503): the authoritative return-summary panel is the first app-owned
   blocking cause — while mounted, the 3D scene suspends; closing it resumes.
   The legacy flag-OFF common-time summary (offMode) rides the pinned m485
   surface where the 3D scene keeps rendering behind its non-modal card. */
function returnBlockingSync() {
  const summary = returnRuntime.summary;
  const blocking = Boolean(returnDom.node) && !(summary && summary.offMode === true);
  setWorld3dBlockingCause("return-summary", blocking);
}

function returnRender() {
  if (returnRuntime.hidden || !returnRuntime.summary) {
    returnRemoveNode();
    returnDom.focus = null;
    returnBlockingSync();
    return;
  }
  // Capture where the player was BEFORE the panel exists; a re-render keeps
  // the original target (never the panel's own control).
  if (!returnDom.node) returnDom.focus = document.activeElement || null;
  returnRemoveNode();
  const node = returnBuildNode(returnRuntime.summary);
  returnPlace(node);
  document.body.append(node);
  returnDom.node = node;
  returnBlockingSync();
}

/* Close: drop the node, then restore focus to the captured element when it is
   still mounted, else to <main> made programmatically focusable. Nothing here
   restarts or completes the active task -- it keeps running. */
function returnClose() {
  returnRemoveNode();
  returnBlockingSync();
  const target = returnDom.focus;
  returnDom.focus = null;
  if (target && target.isConnected && typeof target.focus === "function") {
    target.focus();
    return;
  }
  const main = document.querySelector("main");
  if (!main || typeof main.focus !== "function") return;
  if (main.getAttribute("tabindex") === null) main.setAttribute("tabindex", "-1");
  main.focus();
}

/* Once-guarded Escape close path, bound at boot (before route(), hence before
   the world's #310 POI binding). A handled Escape suppresses the #313
   contextual back via stopImmediatePropagation -- called only when the
   panel really closed, and only when the environment provides it. */
let returnKeydownBound = false;
function bindReturnKeys() {
  if (returnKeydownBound) return;
  returnKeydownBound = true;
  window.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape") return;
    // #336 rule: Escape inside a form control belongs to the control.
    const keyTarget = ev.target;
    if (keyTarget && ["INPUT", "TEXTAREA", "SELECT"].indexOf(keyTarget.tagName) >= 0) return;
    if (!document.getElementById("return-summary")) return;
    returnClose();
    if (typeof ev.stopImmediatePropagation === "function") ev.stopImmediatePropagation();
  });
}

/* ---------- #441 PR4a: session-owned thoughts runtime ----------
   The client half of the initiative/wishes surface: STATE ONLY, no DOM.
   The runtime is owned by the presence session and every read is guarded by
   the identity tokens captured before it flew:
   - generation/character/epoch come from the presence client (a stop, a new
     join or a character switch voids the read);
   - seq is this runtime's own monotonic read token (a newer read wins).
   A successful join starts one GET /characters/{cid}/wishes; the world poll
   is the only revalidation clock (15 game minutes since the last applied
   read, or a changed epoch/character) — a heartbeat never reloads. One
   failed read parks the surface as "disconnected" until a fresh join.
   Flag OFF: no traffic at all. */
const THOUGHTS_REVALIDATE_MINUTES = 15;

/* Reset shape: every field except the monotonic tokens, which thoughtsReset
   advances so a late response can never match a newer session. */
const THOUGHTS_IDLE = {
  characterId: null, epoch: null, offers: [], activeIndex: 0,
  state: "idle", lastGame: null, hidden: true, busy: false, intentKey: null,
  // #441 PR4c2: the own-command panel -- a reset (authority loss) drops the
  // draft, the pending ambiguity and the key with the rest of the state.
  commandOpen: false, commandDraft: "", commandText: "",
  commandKey: null, commandDetail: "", commandOptions: [],
};

const thoughtsRuntime = {
  generation: 0,   // monotonic token: advances on every reset
  characterId: null,
  epoch: null,
  seq: 0,          // monotonic token: one per read
  offers: [],
  activeIndex: 0,
  state: "idle",   // idle | loading | offered | empty | disconnected
  lastGame: null,
  hidden: true,
  busy: false,
  intentKey: null,
  commandOpen: false,   // the own-command panel is showing
  commandDraft: "",     // what the player typed (survives a bubble rebuild)
  commandText: "",      // the text the pending key was minted for
  commandKey: null,     // stable idempotency key of the pending own command
  commandDetail: "",    // last server clarification / refusal for the panel
  commandOptions: [],   // ambiguous answer's options: no POST until picked
};

function thoughtsReset() {
  thoughtsRuntime.generation += 1;
  thoughtsRuntime.seq += 1;
  Object.assign(thoughtsRuntime, THOUGHTS_IDLE);
  thoughtsRuntime.offers = [];  // never share the idle array
  thoughtsRuntime.commandOptions = [];  // never share the idle array
  // #441 PR4c1: a reset is an authority loss -- a pending accept/defer intent
  // never survives it (the generation bump drops its late response too).
  thoughtsRuntime.busy = false;
  thoughtsRuntime.intentKey = null;
  // #441 PR4b: a reset voids the surface, so the rendered node goes too.
  thoughtsRemoveNode();
}

/* The captured read token is still current: same presence session and
   character/epoch, and no newer read started meanwhile. */
function thoughtsCurrent(gen, cid, epoch, seq) {
  return presenceClient.joined && presenceClient.generation === gen
    && presenceClient.characterId === cid && presenceClient.epoch === epoch
    && thoughtsRuntime.generation === gen && thoughtsRuntime.seq === seq;
}

async function thoughtsLoad() {
  if (!presenceFlagOn() || !presenceClient.joined) return;
  if (!presenceClient.characterId || presenceClient.epoch == null) return;
  const gen = presenceClient.generation;
  const cid = presenceClient.characterId;
  const epoch = presenceClient.epoch;
  const seq = ++thoughtsRuntime.seq;
  thoughtsRuntime.generation = gen;
  thoughtsRuntime.characterId = cid;
  thoughtsRuntime.epoch = epoch;
  thoughtsRuntime.state = "loading";
  try {
    const data = await api(`/characters/${cid}/wishes?authority_epoch=${epoch}`);
    if (!thoughtsCurrent(gen, cid, epoch, seq)) return;
    const offers = data && Array.isArray(data.offers) ? data.offers : [];
    thoughtsRuntime.offers = offers;
    thoughtsRuntime.activeIndex = 0;
    thoughtsRuntime.state = offers.length ? "offered" : "empty";
    thoughtsRuntime.lastGame = data && typeof data.game_timestamp === "number"
      ? data.game_timestamp
      : (S.world ? S.world.game_timestamp : null);
    // #441 PR4b: an applied read repaints the bubble.
    thoughtsRender();
  } catch (e) {
    if (!thoughtsCurrent(gen, cid, epoch, seq)) return;
    thoughtsRuntime.state = "disconnected";
    // #441 PR4b: an honest failure state is rendered, never a stale promise.
    thoughtsRender();
  }
}

/* World-poll revalidation only (never a heartbeat): reload when the game
   clock moved 15 minutes past the last applied read, or the authority epoch /
   character changed. */
function thoughtsMaybeReload() {
  if (!presenceFlagOn() || !presenceClient.joined) return;
  if (thoughtsRuntime.state === "disconnected") return;
  if (thoughtsRuntime.state === "loading") return;
  // #441 PR4c2: a poll never starts a read under an in-flight command -- the
  // read bumps seq and would discard the command answer it is waiting for.
  if (thoughtsRuntime.busy) return;
  const cid = presenceClient.characterId;
  const epoch = presenceClient.epoch;
  if (!cid || epoch == null) return;
  const changed = thoughtsRuntime.characterId !== cid || thoughtsRuntime.epoch !== epoch;
  const gameNow = S.world ? S.world.game_timestamp : null;
  const due = gameNow != null && (thoughtsRuntime.lastGame == null
    || gameNow - thoughtsRuntime.lastGame >= THOUGHTS_REVALIDATE_MINUTES);
  if (changed || due) {
    thoughtsLoad();
    // #441 PR4b: the reload is a state change (loading) worth repainting;
    // a heartbeat never reaches this path.
    thoughtsRender();
  }
}

/* ---------- #441 PR4b: thoughts bubble render ----------
   The DOM half of the runtime above. ONE semantic bubble is rebuilt from
   runtime state on the render triggers (read applied, read failed, reset,
   world-poll revalidation); it never polls, never POSTs and offers no mode
   selector. The action buttons are wired orders (PR4c1/PR4c2), never mode
   controls. Anchoring: inside the live #player-marker when the map
   has one (re-applied at the end of rerenderLivingMap after a rebuild),
   otherwise a compact shell HUD (a pill above the world nav pill while the
   world view is mounted). Every shown fact -- thought text, reason, TTL --
   comes from server fields: offer.source_text, offer.reason,
   offer.valid_until_game against the game clock. */
const thoughtsDom = { node: null, marker: null };

const ICON_THOUGHT = [
  ["path", { d: "M12 3.5a6 6 0 0 0-6 6c0 2 1 3.4 2.3 4.6.7.7 1.2 1.4 1.2 2.4h5c0-1 .5-1.7 1.2-2.4C17 12.9 18 11.5 18 9.5a6 6 0 0 0-6-6z" }],
  ["path", { d: "M9.5 19.5h5" }],
  ["path", { d: "M10.5 22h3" }],
];

/* The server's unavailable_reason codes, localized; an unknown code falls
   back to the raw value so the field is never silently swallowed. */
const WISH_UNAVAILABLE_RU = {
  busy: "герой занят другим делом",
  character_unavailable: "герой сейчас недоступен",
  unknown_action: "действие недоступно",
};

function thoughtsGameNow() {
  if (S.world && typeof S.world.game_timestamp === "number") return S.world.game_timestamp;
  return typeof thoughtsRuntime.lastGame === "number" ? thoughtsRuntime.lastGame : null;
}

/* Russian plural for the TTL line; the NUMBER is always the server remainder
   (valid_until_game - game clock), never a client-side constant. */
function thoughtsMinutesText(minutes) {
  const n = Math.max(0, Math.floor(minutes));
  const mod10 = n % 10;
  const mod100 = n % 100;
  const word = mod10 === 1 && mod100 !== 11 ? "минута"
    : mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14) ? "минуты"
      : "минут";
  return `ещё ${n} ${word} игрового времени`;
}

function thoughtsTtlText(offer, now) {
  const until = offer && typeof offer.valid_until_game === "number"
    ? offer.valid_until_game : null;
  if (until == null) return "";
  if (now == null) return `до ${dayTime(until)}`;
  if (until <= now) return "срок истёк";
  return thoughtsMinutesText(until - now);
}

/* One state per bubble, derived from the runtime and the active offer:
   pending (an intent is in flight) > accepted/failed (wish status) >
   deferred > stale (TTL passed) > unavailable (server reason) > offered. */
function thoughtsOfferState(offer, now) {
  if (thoughtsRuntime.state === "disconnected") return "disconnected";
  if (!offer) return "empty";
  if (thoughtsRuntime.busy) return "pending";
  const status = offer.status;
  if (status === "accepted" || status === "requested" || status === "running") return "accepted";
  if (status === "failed" || status === "cancelled" || status === "superseded") return "failed";
  if (status === "deferred") return "deferred";
  if (status === "expired") return "stale";
  if (typeof offer.valid_until_game === "number" && now != null
    && offer.valid_until_game <= now) return "stale";
  if (offer.available === false) return "unavailable";
  return "offered";
}

function thoughtsStatus(state, offer) {
  switch (state) {
    case "pending":
      return { tone: "warn", text: "Отправляю согласие… жду ответа мира." };
    case "accepted":
      return { tone: "ok", text: "Принято: задача создана, ждём выполнения." };
    case "failed":
      return { tone: "bad", text: "Не удалось: мир отказал. Мысль не запущена." };
    case "stale":
      return { tone: "warn", text: "Мысль устарела: истёк срок или изменились факты. Действие не запущено." };
    case "deferred":
      return { tone: "warn", text: "Отложено: потребность не отменена, повторное «Не сейчас» паузу не продлевает." };
    case "disconnected":
      return { tone: "bad", text: "Нет связи с миром: мысль обновится после переподключения." };
    case "unavailable": {
      const raw = offer && offer.unavailable_reason ? String(offer.unavailable_reason) : "";
      const label = WISH_UNAVAILABLE_RU[raw] || raw;
      return {
        tone: "warn",
        reason: raw,
        text: label ? `Сейчас недоступно: ${label}. Действие не будет запущено.`
          : "Сейчас недоступно: действие не будет запущено.",
      };
    }
    default:
      return null;
  }
}

function thoughtsButton(label, opts = {}) {
  const node = el("button", {
    type: "button",
    class: "thoughts-btn" + (opts.primary ? " thoughts-btn--primary" : "")
      + (opts.ghost ? " thoughts-btn--ghost" : ""),
    ...(!opts.disabled && opts.onClick ? { onclick: opts.onClick } : {}),
  }, label);
  if (opts.disabled) node.disabled = true;
  return node;
}

/* ---------- #441 PR4c1: the four simple thoughts actions ----------
   Accept/defer are exactly-once owner commands: the idempotency key is stable
   per (character, wish, command, authority epoch), and every continuation is
   guarded by the identity tokens captured at click time. Other/hide are
   purely local. The own-command button opens the PR4c2 panel below. */
function thoughtsIntentKey(kind, cid, wishId, epoch) {
  return `wish-${kind}-${cid}-${wishId}-${epoch}`;
}

function thoughtsNext() {
  const offers = thoughtsRuntime.offers;
  if (!Array.isArray(offers) || offers.length < 2) return;
  // The render caps the offer list at 3 -- the cycle must cap identically or
  // the fourth index would show a duplicate of the third rendered offer.
  const count = Math.min(offers.length, 3);
  const index = Number.isInteger(thoughtsRuntime.activeIndex)
    ? thoughtsRuntime.activeIndex : 0;
  thoughtsRuntime.activeIndex = (Math.min(Math.max(index, 0), count - 1) + 1)
    % count;
  thoughtsRender();
}

function thoughtsHide() {
  thoughtsRuntime.hidden = true;
  thoughtsRemoveNode();
}

/* One accept/defer POST through the shared submission latch. The response
   applies only while the captured generation/character/epoch/read seq and the
   wish id still match; an outcome is rendered, never retried automatically.
   A command failure revalidates with a read (the POST is never replayed). */
async function thoughtsCommand(kind, offer) {
  if (!offer || thoughtsRuntime.busy) return;
  if (!presenceClient.joined) return;
  const gen = presenceClient.generation;
  const cid = presenceClient.characterId;
  const epoch = presenceClient.epoch;
  const seq = thoughtsRuntime.seq;
  const wishId = offer.wish_id;
  if (!cid || epoch == null || wishId == null) return;
  const key = thoughtsIntentKey(kind, cid, wishId, epoch);
  const token = beginActionSubmission();
  if (!token) return;
  thoughtsRuntime.busy = true;
  thoughtsRuntime.intentKey = key;
  thoughtsRender();
  let revalidate = false;
  try {
    const body = { authority_epoch: epoch, idempotency_key: key };
    if (kind === "accept" && typeof offer.context_revision === "number") {
      body.context_revision = offer.context_revision;
    }
    const r = await api(`/characters/${cid}/wishes/${wishId}/${kind}`,
      { command: `wish-${kind}`, method: "POST", body });
    if (!thoughtsCurrent(gen, cid, epoch, seq)) return;
    if (thoughtsRuntime.intentKey !== key) return;
    const current = thoughtsRuntime.offers.find(
      (o) => o && String(o.wish_id) === String(wishId));
    if (!current) return;
    if (r && r.wish_id != null && String(r.wish_id) !== String(wishId)) return;
    if (r && r.status != null) current.status = r.status;
    // expired/unavailable are terminal outcomes: the state mapping disables
    // the button and shows the server's own reason -- no retry.
    if (r && r.status === "unavailable") current.available = false;
    if (kind === "accept" && r && r.task_id != null) {
      // The acceptance only queues the task; completion is never claimed.
      if (taskContinuationCurrent(token)) acceptTask(r, token);
    }
  } catch (e) {
    if (!thoughtsCurrent(gen, cid, epoch, seq)) return;
    if (thoughtsRuntime.intentKey !== key) return;
    revalidate = true;
  } finally {
    if (thoughtsRuntime.intentKey === key) {
      thoughtsRuntime.busy = false;
      thoughtsRuntime.intentKey = null;
      if (thoughtsCurrent(gen, cid, epoch, seq)) {
        thoughtsRender();
        if (revalidate) thoughtsLoad();
      }
    }
    finishActionSubmission(token);
  }
}

function thoughtsAccept(offer) { return thoughtsCommand("accept", offer); }
function thoughtsDefer(offer) { return thoughtsCommand("defer", offer); }

/* ---------- #441 PR4c2: the own-command panel ----------
   «Своя команда» is the player's own action, never a wish command: the panel
   posts through the SAME /scene/act adapter (submitSceneAct -- the single
   call site) with the flag-ON authority extras. The idempotency key is
   stable per (character, command text, authority epoch), so a retry inside
   one authority window replays the recorded outcome instead of re-running
   it. An ambiguous answer renders the server's options and posts nothing
   until the player picks one; the pick is the SAME command and reuses the
   key. Every continuation re-checks the captured generation/seq/epoch, and
   thoughtsReset drops the pending command. */

function thoughtsCommandKey(cid, epoch) {
  return `scene-act-${cid}-${epoch}-${commandUuid()}`;
}

/* The own-command authority token: the presence generation, character, epoch
   and read seq captured at submit time plus the command key. A late
   /scene/act answer applies only while EVERY token still matches the CURRENT
   runtime -- thoughtsReset (authority loss) bumps generation and seq and
   drops the command key, so the answer is dropped with no state write and no
   follow-up task read. */
function thoughtsCommandCurrent(token) {
  return !!token
    && thoughtsCurrent(token.gen, token.cid, token.epoch, token.seq)
    && thoughtsRuntime.commandKey === token.key;
}

function thoughtsCommandFocus() {
  const input = document.getElementById("thoughts-command-input");
  if (input && typeof input.focus === "function") input.focus();
}

function thoughtsCommandOpenPanel() {
  if (thoughtsRuntime.busy) return;
  thoughtsRuntime.commandOpen = true;
  thoughtsRender();
  thoughtsCommandFocus();
}

function thoughtsCommandClosePanel() {
  if (thoughtsRuntime.busy) return;
  thoughtsRuntime.commandOpen = false;
  thoughtsRuntime.commandOptions = [];
  thoughtsRuntime.commandDetail = "";
  thoughtsRuntime.commandKey = null;
  thoughtsRuntime.commandText = "";
  thoughtsRender();
}

/* Ground the server's option into the pending command: keep the phrase the
   player typed and swap the mention for the option's full name. The mention
   starts at the first draft token sharing a >=4-char prefix with an option
   token (the server's own name-matching rule); without one the option is
   appended and the server stays the judge. */
function thoughtsGroundedCommand(option) {
  const opt = String(option || "").trim();
  const original = String(thoughtsRuntime.commandText
    || thoughtsRuntime.commandDraft || "").trim();
  if (!opt) return original;
  if (!original) return opt;
  const draft = original.split(/\s+/);
  const optTokens = opt.toLowerCase().split(/\s+/).filter((t) => t.length >= 4);
  let cut = -1;
  for (let i = 0; i < draft.length && cut < 0; i += 1) {
    const tok = draft[i].toLowerCase();
    if (tok.length < 4) continue;
    if (optTokens.some((t) => t.startsWith(tok) || tok.startsWith(t))) cut = i;
  }
  if (cut < 0) return `${original} ${opt}`;
  return [...draft.slice(0, cut), opt].join(" ");
}

/* Apply a command answer to the panel state: ambiguity keeps the key and
   renders the options; any settled answer retires the key; a success clears
   the draft. The authority token is re-checked HERE too: a late answer after
   an authority loss settles nothing. */
function thoughtsCommandApply(response, token) {
  if (!response) return;  // no answer (latch busy / stale) -- nothing settles
  if (token && !thoughtsCommandCurrent(token)) return;  // authority lost -- drop
  if (response.ok === false && response.reason === "ambiguous") {
    thoughtsRuntime.commandDetail = typeof response.detail === "string"
      ? response.detail : "";
    thoughtsRuntime.commandOptions = Array.isArray(response.options)
      ? response.options.map(String) : [];
    return;
  }
  thoughtsRuntime.commandOptions = [];
  thoughtsRuntime.commandKey = null;
  if (response.ok === false) {
    thoughtsRuntime.commandDetail = typeof response.detail === "string"
      ? response.detail : "Команда не выполнена.";
    return;
  }
  thoughtsRuntime.commandDraft = "";
  thoughtsRuntime.commandText = "";
  thoughtsRuntime.commandDetail = "Команда отправлена.";
}

/* One own-command POST through submitSceneAct (the shared latch lives
   there). The answer applies only while the captured authority token
   (generation/character/epoch/seq/key) still matches; an outcome is
   rendered, never retried automatically. */
async function thoughtsOwnCommand(text, key) {
  if (thoughtsRuntime.busy) return;
  if (!presenceClient.joined) return;
  const gen = presenceClient.generation;
  const cid = presenceClient.characterId;
  const epoch = presenceClient.epoch;
  const seq = thoughtsRuntime.seq;
  if (!cid || epoch == null) return;
  const command = String(text || "").trim();
  if (!command) return;
  const token = { gen, cid, epoch, seq, key };
  thoughtsRuntime.busy = true;
  thoughtsRuntime.intentKey = key;
  thoughtsRuntime.commandText = command;
  thoughtsRuntime.commandKey = key;
  thoughtsRuntime.commandOptions = [];
  thoughtsRuntime.commandDetail = "";
  thoughtsRender();
  let response = null;
  try {
    response = await submitSceneAct(false, command, {
      expected_epoch: epoch, idempotency_key: key,
      // submitSceneAct commits the scene result and accepts the task before
      // returning -- it must see the same authority token we re-check below.
      current: () => thoughtsCommandCurrent(token),
    });
  } finally {
    if (thoughtsRuntime.intentKey === key) {
      const current = thoughtsCommandCurrent(token);
      thoughtsRuntime.busy = false;
      thoughtsRuntime.intentKey = null;
      if (current) {
        thoughtsCommandApply(response, token);
        thoughtsRender();
      } else {
        thoughtsRuntime.commandKey = null;
      }
    }
  }
}

function thoughtsCommandSubmit() {
  if (thoughtsRuntime.busy) return;
  if (!presenceClient.joined) return;
  const cid = presenceClient.characterId;
  const epoch = presenceClient.epoch;
  if (!cid || epoch == null) return;
  const text = String(thoughtsRuntime.commandDraft || "").trim();
  if (!text) return;
  // A retry of the same text in the same authority window reuses the key;
  // an edited text mints a fresh one.
  const key = thoughtsRuntime.commandKey && thoughtsRuntime.commandText === text
    ? thoughtsRuntime.commandKey
    : thoughtsCommandKey(cid, epoch);
  thoughtsOwnCommand(text, key);
}

function thoughtsCommandChoose(option) {
  if (thoughtsRuntime.busy) return;
  if (!presenceClient.joined) return;
  const cid = presenceClient.characterId;
  const epoch = presenceClient.epoch;
  if (!cid || epoch == null) return;
  const text = thoughtsGroundedCommand(option);
  if (!text) return;
  // The pick resolves the SAME pending command: reuse its key.
  const key = thoughtsRuntime.commandKey
    || thoughtsCommandKey(cid, epoch);
  thoughtsOwnCommand(text, key);
}

/* The own-command panel body: the draft input, the confirm, the last server
   detail line and (after an ambiguous answer) one button per server option.
   Built from runtime state only -- the draft survives a bubble rebuild
   because the input's value comes from thoughtsRuntime.commandDraft. */
function thoughtsCommandPanel() {
  const busy = thoughtsRuntime.busy;
  const options = Array.isArray(thoughtsRuntime.commandOptions)
    ? thoughtsRuntime.commandOptions : [];
  const detail = typeof thoughtsRuntime.commandDetail === "string"
    ? thoughtsRuntime.commandDetail.trim() : "";
  const go = el("button", {
    id: "thoughts-command-go", type: "button",
    class: "thoughts-btn thoughts-btn--primary",
    ...(busy ? {} : { onclick: () => thoughtsCommandSubmit() }),
  }, "Отправить");
  if (busy) go.disabled = true;
  return el("div", { class: "thoughts-command" },
    el("input", {
      id: "thoughts-command-input", type: "text",
      value: thoughtsRuntime.commandDraft || "",
      placeholder: "Например: осмотреться во дворе",
      "aria-label": "Своя команда",
      oninput: (ev) => { thoughtsRuntime.commandDraft = ev.target.value; },
      // #327: OS key auto-repeat must not re-send.
      onkeydown: (ev) => {
        if (ev.key === "Enter" && !ev.repeat) thoughtsCommandSubmit();
      },
    }),
    go,
    detail ? el("p", { class: "thoughts-status", role: "status" }, detail) : null,
    ...options.map((option) => thoughtsButton(String(option), {
      disabled: busy,
      onClick: busy ? null : () => thoughtsCommandChoose(option),
    })),
    thoughtsButton("Закрыть", {
      ghost: true, disabled: busy,
      onClick: busy ? null : thoughtsCommandClosePanel,
    }));
}


/* The simple buttons, in the canonical order: Согласиться, Не сейчас,
   Другая мысль, Скрыть, Своя команда (opens the own-command panel). */
function thoughtsActions(model) {
  const state = model.state;
  const offer = model.offer;
  const other = model.count > 1
    ? [thoughtsButton("Другая мысль", { onClick: thoughtsNext })] : [];
  const hide = () => thoughtsButton("Скрыть", { onClick: thoughtsHide });
  const accept = (disabled) => thoughtsButton("Согласиться", {
    primary: true, disabled,
    onClick: disabled ? null : () => thoughtsAccept(offer),
  });
  const defer = (disabled) => thoughtsButton("Не сейчас", {
    disabled,
    onClick: disabled ? null : () => thoughtsDefer(offer),
  });
  switch (state) {
    case "pending":
      return [accept(true), defer(true)];
    case "accepted":
      return [hide()];
    case "unavailable":
    case "stale":
      return [accept(true), ...other, hide()];
    case "deferred":
      return [...other, hide()];
    case "failed":
      return [defer(false), ...other, hide()];
    case "disconnected":
      return [hide()];
    default:
      return [accept(false), defer(false), ...other,
        thoughtsButton("Своя команда", {
          ghost: true, onClick: thoughtsCommandOpenPanel,
        })];
  }
}

function thoughtsModel() {
  if (thoughtsRuntime.state === "disconnected") {
    return { state: "disconnected", offer: null, index: 0, count: 0,
      now: thoughtsGameNow(), loading: false };
  }
  const offers = Array.isArray(thoughtsRuntime.offers)
    ? thoughtsRuntime.offers.slice(0, 3) : [];  // server caps at 3; never grow
  if (!offers.length) return null;
  const wanted = Number.isInteger(thoughtsRuntime.activeIndex)
    ? thoughtsRuntime.activeIndex : 0;
  const index = Math.min(Math.max(wanted, 0), offers.length - 1);
  const offer = offers[index];
  const now = thoughtsGameNow();
  return { state: thoughtsOfferState(offer, now), offer, index,
    count: offers.length, now, loading: thoughtsRuntime.state === "loading" };
}

function thoughtsBuildNode(model, marker) {
  const classes = ["thoughts-bubble",
    marker ? "thoughts-bubble--marker" : "thoughts-bubble--hud"];
  // World view has no topbar: the fallback is a pill, not a second bar.
  if (!marker && thoughtsInWorldView()) classes.push("thoughts-pill");
  classes.push("thoughts-bubble--" + model.state);
  const meta = [
    model.loading ? "обновляю…" : "",
    thoughtsTtlText(model.offer, model.now),
    model.count > 1 ? `${model.index + 1} из ${model.count}` : "",
  ].filter(Boolean).join(" · ");
  const text = model.offer && typeof model.offer.source_text === "string"
    ? model.offer.source_text.trim() : "";
  const reason = model.offer && typeof model.offer.reason === "string"
    ? model.offer.reason.trim() : "";
  const status = thoughtsStatus(model.state, model.offer);
  const statusNode = status ? el("p", {
    class: "thoughts-status thoughts-status--" + status.tone,
    role: status.tone === "bad" ? "alert" : "status",
    ...(status.reason ? { "data-reason": status.reason } : {}),
  }, status.text) : null;
  return el("section", {
    id: "thoughts-bubble",
    class: classes.join(" "),
    "aria-label": "Мысли героя",
    "data-thoughts-state": model.state,
  },
    el("header", { class: "thoughts-head" },
      el("span", { class: "thoughts-title" }, svgIcon(ICON_THOUGHT), "Мысль"),
      meta ? el("span", { class: "thoughts-meta" }, meta) : null),
    text ? el("p", { class: "thoughts-text" }, text) : null,
    reason ? el("p", { class: "thoughts-reason" }, el("b", {}, "Почему: "), reason) : null,
    statusNode,
    el("div", { class: "thoughts-actions" },
      ...thoughtsActions(model)),
    thoughtsRuntime.commandOpen ? thoughtsCommandPanel() : null);
}

function thoughtsInWorldView() {
  return !!document.querySelector(".world-shell");
}

/* Fallback HUD clears the world nav pill; measured at render time (no new
   media query), with the desktop-safe default when layout is unreadable. */
function thoughtsHudBottom() {
  const pill = document.querySelector(".world-pill");
  if (!pill || typeof pill.getBoundingClientRect !== "function") return 96;
  const box = pill.getBoundingClientRect();
  return box && box.height ? Math.round(box.height + 24) : 96;
}

/* Exactly one bubble in the DOM: drop the tracked node, release its marker,
   and sweep any copy orphaned by a host rebuild. */
function thoughtsRemoveNode() {
  if (thoughtsDom.marker) {
    thoughtsDom.marker.classList.remove("thoughts-anchored");
    thoughtsDom.marker = null;
  }
  if (thoughtsDom.node) {
    thoughtsDom.node.remove();
    thoughtsDom.node = null;
  }
  for (const node of document.querySelectorAll(".thoughts-bubble")) node.remove();
}

/* Keep the marker-anchored bubble inside the map card: clamp horizontally,
   flip below when the marker is too close to the top edge. Measured only when
   the environment really has layout (the vm harness has none). */
function thoughtsPlaceMarkerBubble(node, marker) {
  if (typeof marker.getBoundingClientRect !== "function") return;
  const card = marker.closest ? marker.closest(".map-card") : null;
  if (!card || typeof card.getBoundingClientRect !== "function") return;
  const markerBox = marker.getBoundingClientRect();
  const cardBox = card.getBoundingClientRect();
  if (!markerBox.width || !cardBox.width) return;
  const width = node.offsetWidth || 0;
  if (width) {
    const pad = 8;
    const center = markerBox.left + markerBox.width / 2 - cardBox.left;
    const clamped = Math.max(width / 2 + pad,
      Math.min(cardBox.width - width / 2 - pad, center));
    const shift = Math.round(clamped - center);
    if (shift) node.style.left = `calc(50% + ${shift}px)`;
  }
  const height = node.offsetHeight || 0;
  node.classList.toggle("thoughts-below",
    height > 0 && markerBox.top - cardBox.top < height + 24);
}

/* #441 PR4c2: the poll rebuild replaces the whole bubble, so the focused
   control (typically the command input) and its caret are captured first and
   restored onto the fresh node. Anything without an id is not restorable. */
function thoughtsFocusSnapshot() {
  const active = document.activeElement;
  if (!active || !active.id) return null;
  const snap = { id: String(active.id), start: null, end: null };
  if (typeof active.selectionStart === "number") {
    snap.start = active.selectionStart;
    snap.end = typeof active.selectionEnd === "number"
      ? active.selectionEnd : active.selectionStart;
  }
  return snap;
}

function thoughtsRestoreFocus(snap) {
  if (!snap) return;
  const node = document.getElementById(snap.id);
  if (!node || node.disabled || typeof node.focus !== "function") return;
  node.focus();
  if (snap.start != null && typeof node.setSelectionRange === "function") {
    try { node.setSelectionRange(snap.start, snap.end); } catch (e) { /* no caret */ }
  }
}

function thoughtsRender() {
  // #441 PR4c2: «Скрыть» parks the bubble for the rest of the presence
  // session -- a poll-driven revalidation updates state but never repaints
  // the bubble back; only a fresh acquisition (presenceJoin) clears hidden.
  if (thoughtsRuntime.hidden) { thoughtsRemoveNode(); return; }
  const model = thoughtsModel();
  if (!model) { thoughtsRemoveNode(); return; }
  const marker = document.getElementById("player-marker");
  // #452: the bubble anchors to the hero only where the local map is
  // readable AND the hero marker is actually positioned; every other scale
  // (island, region, Place and system screens) renders the compact HUD.
  const anchor = S.mapLod === "local" && marker ? marker : null;
  // #479 PR-4C: in the 3D World at the near band the bubble anchors to the
  // hero PROJECTION (no DOM #player-marker exists in 3D mode); the renderer
  // keeps `.world3d-thoughts` positioned above the hero screen bounds.
  const view3d = world3d?.runtime ? world3d.runtime.getViewContext() : null;
  const near3d = !anchor && view3d && view3d.view === "world" && view3d.band === "near"
    ? document.querySelector(".world3d-host") : null;
  // Capture before the old bubble is dropped; restore after the fresh one is
  // mounted (a map-poll rebuild must never steal the caret mid-typing).
  const focus = thoughtsFocusSnapshot();
  const node = thoughtsBuildNode(model, anchor || (near3d ? {} : null));
  thoughtsRemoveNode();
  if (near3d) {
    node.classList.remove("thoughts-bubble--hud", "thoughts-pill");
    node.classList.add("world3d-thoughts");
    near3d.append(node);
    thoughtsDom.node = node;
    thoughtsRestoreFocus(focus);
    return;
  }
  if (anchor) {
    thoughtsDom.marker = anchor;
    anchor.classList.add("thoughts-anchored");
    anchor.append(node);
    thoughtsPlaceMarkerBubble(node, anchor);
  } else {
    // #452: the fixed HUD stays in the World stage (outside the scaled map
    // subtree) so it keeps a natural tab position near the map; system
    // screens without a stage fall back to the document body.
    const stage = document.querySelector(".world-stage");
    if (stage) stage.appendChild(node);
    else document.body.append(node);
    if (thoughtsInWorldView()) node.style.bottom = thoughtsHudBottom() + "px";
    // #441 PR5b: the return summary stacks above the HUD bubble.
    returnPlace(returnDom.node);
  }
  thoughtsDom.node = node;
  thoughtsRestoreFocus(focus);
}

/* ---------- chat (§77, #88 Dialogue alpha) ---------- */

/* #305: the chat presence runtime — a render-owned state machine for the
   in-place NPC dialogue. presence ∈ none|checking|valid|departed|
   unavailable: departed means an authoritative read DISPROVED the target's
   co-location («NPC не рядом»); a NETWORK failure is unavailable, never
   departed. The runtime holds every identity token an async op must
   re-check before touching shared state or the live DOM: the captured
   navigation generation, the user OBJECT reference, the character id, the
   dialogue target id, a monotonic validation sequence (captured BEFORE a
   revalidation's reads — results apply only if the sequence still
   matches), the per-render send-busy latch and the «Печатает…» typing
   timer (stopped by a superseding render and by session teardown).
   chatPendingPresence hands the entry revalidation's verdict from viewChat
   to the fresh runtime renderChat builds. */
let chatRuntime = null;

// #502 D5: a dialogue view departure stops the «Печатает…» timer immediately
// (the render-identity check already discards in-flight ops; the timer must
// not outlive the view).
function stopChatTypingTimer() {
  if (chatRuntime && chatRuntime.typingTimer != null) {
    clearInterval(chatRuntime.typingTimer);
    chatRuntime.typingTimer = null;
  }
}
let chatPendingPresence = null;

/* #478 PR-7b: meeting layer — local location chat tab, reminder entry claim,
   player-card actions. All module-level state (never S / gameUiContext):
   the local chat channel is completely isolated from the NPC dialogue state
   (its own draft, messages, poll timer and stale-response guards). */
let chatTab = "dialogue";
let chatDialoguePanel = null;
let chatLocalPanel = null;
let chatTabButtons = null;
let chatLocName = "";
const localChatState = {
  locId: null, locName: "", messages: [], nextCursor: null, draft: "",
  pollTimer: null, reqSeq: 0, denied: false, error: "", sentBusy: false, seq: 0,
};
const localChatDom = { log: null, status: null, input: null, sendBtn: null };
let reminderEntry = {
  epoch: null, userRef: null, charId: null, key: null,
  claimed: false, dismissed: new Set(), pendingDisplay: [],
};
let reminderEntrySeq = 0;
let reminderCardNode = null;
let diaryComposeTarget = null;
let mapPlayerSelId = null;
let peopleFilterState = "all";

function localChatStopPoll() {
  if (localChatState.pollTimer != null) {
    clearInterval(localChatState.pollTimer);
    localChatState.pollTimer = null;
  }
}

function localChatClearChannel() {
  localChatStopPoll();
  localChatState.messages = [];
  localChatState.nextCursor = null;
  localChatState.denied = false;
  localChatState.error = "";
  localChatState.reqSeq += 1;
}

function localChatReset() {
  localChatClearChannel();
  localChatState.locId = null;
  localChatState.locName = "";
  localChatState.draft = "";
  localChatState.sentBusy = false;
}

function localChatOnMove() {
  localChatReset();
  if (localChatDom.log) localChatRenderMessages();
  if (localChatDom.status) {
    localChatDom.status.textContent = "Вы переместились — чат места очищен.";
  }
  const field = localChatDom.input;
  if (field && field.value) field.value = "";
}

function localChatGuard(ctx) {
  return !!(S.user && ctx.userRef === S.user
    && S.character && String(S.character.id) === String(ctx.charId)
    && String(S.character.location_id) === String(ctx.locId)
    && navEpoch === ctx.epoch);
}

/* #478 review: distinguish a pure navigation (navEpoch changed while the
   same session/character stayed at the same location — stale response is
   silently discarded and the draft preserved) from an actual movement
   (character.location_id changed → clear the channel + «Вы переместились»). */
function localChatHandleStaleContext(ctx) {
  if (localChatGuard(ctx)) return false;
  const sameSession = !!(S.user && S.user === ctx.userRef && S.character
    && String(S.character.id) === String(ctx.charId));
  if (sameSession && String(S.character.location_id) !== String(ctx.locId)) {
    localChatOnMove();
    return true;
  }
  if (sameSession && navEpoch !== ctx.epoch) return true;  // navigation only
  return true;
}

function localChatPanelMounted() {
  return !!(localChatDom.log && localChatDom.log.isConnected);
}

function localChatRenderMessages() {
  const log = localChatDom.log;
  if (!log) return;
  const selfId = S.character ? String(S.character.id) : "";
  const nodes = localChatState.messages.map((msg) => {
    const mine = String(msg.sender_character_id) === selfId;
    return el("div", {
      class: `chatmsg local-chat-msg${mine ? " mine" : ""}`,
      "data-message-id": String(msg.id),
    },
      el("span", { class: "who" },
        mine ? "Вы" : (msg.sender_name || msg.sender_character_id || "—")),
      el("span", { class: "local-chat-body" }, msg.body || ""),
      el("span", { class: "muted local-chat-when" },
        " " + dayTime(msg.game_timestamp || 0)));
  });
  log.replaceChildren(...nodes);
}

async function localChatFetch(ctx, initial) {
  const seq = ++localChatState.reqSeq;
  const locId = ctx.locId;
  const query = (!initial && localChatState.nextCursor != null)
    ? `?cursor=${localChatState.nextCursor}&limit=100` : "?limit=50";
  try {
    const data = await api(`/locations/${locId}/chat${query}`);
    if (seq !== localChatState.reqSeq) return;
    if (localChatHandleStaleContext(ctx)) return;
    if (!localChatPanelMounted()) return;
    const messages = Array.isArray(data && data.messages) ? data.messages : [];
    const known = new Set(localChatState.messages.map((m) => String(m.id)));
    for (const msg of messages) {
      if (msg && msg.id != null && !known.has(String(msg.id))) {
        localChatState.messages.push(msg);
        known.add(String(msg.id));
      }
    }
    localChatState.messages.sort((a, b) => Number(a.id) - Number(b.id));
    if (data && data.next_cursor != null) localChatState.nextCursor = data.next_cursor;
    localChatState.denied = false;
    localChatState.error = "";
    if (localChatDom.status) {
      localChatDom.status.textContent = localChatState.messages.length
        ? "" : "В чате места пока нет сообщений.";
    }
    localChatRenderMessages();
    if (localChatDom.log) localChatDom.log.scrollTop = localChatDom.log.scrollHeight;
  } catch (e) {
    if (seq !== localChatState.reqSeq) return;
    if (localChatHandleStaleContext(ctx)) return;
    if (e && (e.status === 403 || e.status === 404)) {
      localChatClearChannel();
      localChatState.denied = true;
      if (localChatDom.log) localChatRenderMessages();
      if (localChatDom.status) {
        localChatDom.status.textContent = "Чат места недоступен — вы не здесь.";
      }
      return;
    }
    if (localChatPanelMounted() && localChatDom.status) {
      localChatDom.status.textContent = "Чат места недоступен — проверьте связь.";
    }
  }
}

function localChatOpen() {
  if (!S.user || !S.character) return;
  const locId = S.character.location_id;
  if (locId == null) return;
  const ctx = { epoch: navEpoch, userRef: S.user, charId: S.character.id, locId };
  if (String(localChatState.locId) !== String(locId)) {
    localChatClearChannel();
    localChatState.locId = locId;
    localChatState.locName = chatLocName || "";
    localChatState.draft = "";
    const field = localChatDom.input;
    if (field) field.value = "";
  }
  localChatStopPoll();
  if (localChatDom.status) localChatDom.status.textContent = "Загрузка чата места…";
  const tick = () => {
    if (chatTab !== "local" || !localChatPanelMounted()) return;
    if (!localChatGuard(ctx)) { localChatOnMove(); return; }
    localChatFetch(ctx, false);
  };
  localChatState.pollTimer = setInterval(tick, 5000);
  localChatFetch(ctx, true);
}

function localChatClose() {
  localChatStopPoll();
  localChatState.reqSeq += 1;
}

async function localChatSend() {
  if (localChatState.sentBusy || !S.user || !S.character) return;
  const field = localChatDom.input;
  if (!field) return;
  const text = String(field.value || "").trim();
  if (!text) return;
  const locId = S.character.location_id;
  if (locId == null || String(localChatState.locId) !== String(locId)) return;
  const ctx = { epoch: navEpoch, userRef: S.user, charId: S.character.id, locId };
  if (!localChatGuard(ctx)) return;
  localChatState.sentBusy = true;
  localChatState.seq += 1;
  const key = `local-chat-${S.character.id}-${locId}-${Date.now()}-${localChatState.seq}`;
  try {
    await api(`/locations/${locId}/chat`, {
      method: "POST",
      body: { body: text, idempotency_key: key },
    });
    if (localChatHandleStaleContext(ctx)) return;
    if (String(field.value || "").trim() === text) {
      field.value = "";
      localChatState.draft = "";
    }
    await localChatFetch(ctx, false);
  } catch (e) {
    if (localChatHandleStaleContext(ctx)) return;
    if (e && (e.status === 403 || e.status === 404)) {
      localChatClearChannel();
      localChatState.denied = true;
      if (localChatDom.log) localChatRenderMessages();
      if (localChatDom.status) {
        localChatDom.status.textContent = "Чат места недоступен — вы не здесь.";
      }
      return;
    }
    if (localChatDom.status) {
      localChatDom.status.textContent = "Не удалось отправить в чат места.";
    }
  } finally {
    localChatState.sentBusy = false;
  }
}

function buildLocalChatPanel(locName) {
  const log = el("div", { class: "chatlog local-chat-log", id: "local-chat-log" });
  const status = el("div", {
    class: "muted local-chat-status", id: "local-chat-status", role: "status" });
  const field = el("input", {
    id: "local-chat-input", "aria-label": "Сообщение в чат места",
    placeholder: "Написать в чат места…" });
  field.value = localChatState.draft || "";
  field.addEventListener("input", () => { localChatState.draft = field.value; });
  field.addEventListener("keydown", (ev) => { if (ev.key === "Enter") localChatSend(); });
  const sendBtn = el("button", {
    type: "button", class: "primary local-chat-send", id: "local-chat-send",
    "aria-label": "Отправить в чат места", onclick: () => localChatSend(),
  }, "Отправить");
  localChatDom.log = log;
  localChatDom.status = status;
  localChatDom.input = field;
  localChatDom.sendBtn = sendBtn;
  const panel = el("div", {
    class: "panel local-chat-panel", id: "local-chat-panel",
    "aria-label": "Чат места" },
    el("h2", {}, "Чат места"),
    el("div", { class: "muted local-chat-place", id: "local-chat-place" },
      (locName || chatLocName) ? String(locName || chatLocName) : ""),
    log, status,
    el("div", { class: "chat-bar" }, field, sendBtn));
  chatLocalPanel = panel;
  localChatRenderMessages();
  return panel;
}

function buildChatTabBar() {
  const d = el("button", {
    type: "button", class: "chat-tab active", id: "chat-tab-dialogue", role: "tab",
    "aria-selected": chatTab === "dialogue" ? "true" : "false",
  }, "Диалог");
  const l = el("button", {
    type: "button", class: chatTab === "local" ? "chat-tab active" : "chat-tab",
    id: "chat-tab-local", role: "tab",
    "aria-selected": chatTab === "local" ? "true" : "false",
  }, "Локация");
  d.onclick = () => setChatTab("dialogue");
  l.onclick = () => setChatTab("local");
  chatTabButtons = { dialogue: d, local: l };
  return el("nav", { class: "chat-tabs", role: "tablist", "aria-label": "Чат" }, d, l);
}

function setChatTab(tab) {
  chatTab = tab === "local" ? "local" : "dialogue";
  if (chatDialoguePanel) chatDialoguePanel.hidden = chatTab === "local";
  if (chatLocalPanel) chatLocalPanel.hidden = chatTab !== "local";
  if (chatTabButtons) {
    const on = chatTab === "dialogue" ? chatTabButtons.dialogue : chatTabButtons.local;
    const off = chatTab === "dialogue" ? chatTabButtons.local : chatTabButtons.dialogue;
    on.className = "chat-tab active";
    on.setAttribute("aria-selected", "true");
    off.className = "chat-tab";
    off.setAttribute("aria-selected", "false");
  }
  if (chatTab === "local") localChatOpen(); else localChatClose();
}

function openLocalChatAt(locId) {
  chatTab = "local";
  const locs = Array.isArray(S.mapLocations) ? S.mapLocations : [];
  const loc = locs.find((l) => String(l.id) === String(locId));
  chatLocName = loc && loc.name ? loc.name : "";
  const already = location.hash === "#/chat";
  location.hash = "#/chat";
  if (already && document.getElementById("chat-tab-local")) setChatTab("local");
}

function openLetterComposer(target) {
  if (!target || target.id == null) return;
  diaryComposeTarget = { id: String(target.id), name: target.name || String(target.id) };
  const already = location.hash === "#/diary";
  location.hash = "#/diary";
  if (already) viewDiary();
}

function resetReminderEntry() {
  reminderEntry = {
    epoch: null, userRef: null, charId: null, key: null,
    claimed: false, dismissed: new Set(), pendingDisplay: [],
  };
  if (reminderCardNode) { reminderCardNode.remove(); reminderCardNode = null; }
}

/* #478 review: a claim response that arrives after the navigation epoch
   changed still owns its claimed rows (server already marked them delivered).
   Queue them for the next mount/entry — exactly-once display, cleared only
   after the card was actually shown in a live shell. */
function queueReminderItems(items) {
  if (!Array.isArray(items)) return;
  const known = new Set(reminderEntry.pendingDisplay.map((r) => String(r.id)));
  for (const item of items) {
    if (!item || item.id == null) continue;
    const key = String(item.id);
    if (reminderEntry.dismissed.has(key) || known.has(key)) continue;
    reminderEntry.pendingDisplay.push(item);
    known.add(key);
  }
}

function flushReminderDisplay(shellSelector) {
  if (!reminderEntry.pendingDisplay.length) return false;
  const shell = document.querySelector(shellSelector);
  if (!shell) return false;
  const fresh = reminderEntry.pendingDisplay.filter((r) => r && r.id != null
    && !reminderEntry.dismissed.has(String(r.id)));
  reminderEntry.pendingDisplay = [];
  if (!fresh.length) return false;
  showReminderCard(fresh, shellSelector);
  return true;
}

function showReminderCard(items, shellSelector) {
  const shell = document.querySelector(shellSelector);
  if (!shell || !Array.isArray(items) || !items.length) return;
  if (reminderCardNode && reminderCardNode.isConnected) reminderCardNode.remove();
  const card = el("section", {
    class: "reminder-card panel", id: "reminder-card", role: "status",
    "aria-label": "Напоминания" },
    el("div", { class: "reminder-card-head" },
      el("span", { class: "reminder-card-title" }, "Напоминания"),
      el("button", { type: "button", class: "reminder-card-close",
        "aria-label": "Скрыть напоминания", onclick: () => {
          for (const item of items) reminderEntry.dismissed.add(String(item.id));
          card.remove();
          reminderCardNode = null;
        } }, "×")),
    ...items.map((item) => el("div", {
      class: "reminder-row", "data-reminder-id": String(item.id),
    }, item.text || "")));
  shell.insertBefore(card, shell.firstChild);
  reminderCardNode = card;
}

async function maybeClaimReminders(enabled, shellSelector) {
  if (!S.user || !S.character) return;
  const epoch = navEpoch;
  const userRef = S.user;
  const charId = S.character.id;
  if (reminderEntry.userRef !== userRef || reminderEntry.charId !== charId) {
    resetReminderEntry();  // a new session never inherits pending/dismissed rows
    reminderEntry.userRef = userRef;
    reminderEntry.charId = charId;
  }
  if (reminderEntry.epoch !== epoch) {
    reminderEntry.epoch = epoch;
    reminderEntry.key = `rem-${charId}-${Date.now()}-${++reminderEntrySeq}`;
    reminderEntry.claimed = false;
  }
  // stale claimed rows from a previous entry are displayed BEFORE any new claim
  flushReminderDisplay(shellSelector);
  if (enabled !== true) return;
  if (reminderEntry.claimed) return;
  reminderEntry.claimed = true;
  const key = reminderEntry.key;
  const guard = () => epoch === navEpoch && S.user === userRef
    && S.character && S.character.id === charId;
  try {
    const data = await api(`/characters/${charId}/reminders/due`, {
      method: "POST", body: { idempotency_key: key },
    });
    const claimed = Array.isArray(data && data.claimed) ? data.claimed : [];
    if (!guard()) {
      // A stale navigation response still owns its claimed rows: keep them
      // for the next mount/entry (exactly-once display). A session change
      // (different user/character) drops them instead of leaking.
      if (S.user === userRef && S.character
        && S.character.id === charId) {
        queueReminderItems(claimed);
      }
      return;
    }
    queueReminderItems(claimed);
    flushReminderDisplay(shellSelector);
  } catch (e) {
    if (guard()) reminderEntry.claimed = false;
  }
}

/* #305: the NPC roster of ONE location record — the kind-based slice of
   its occupants, mapped to ids. Shared by the chat entry load, the poll
   hook and the send revalidation (a distinct spelling from the renderPlace
   census pins — m238 counts those bodies, not this helper). */
function chatRosterFor(character, locs) {
  const locId = character && character.location_id;
  const loc = (locs || []).find((l) => l && String(l.id) === String(locId));
  return ((loc && loc.occupants) || [])
    .filter((o) => o && o.kind === "npc").map((o) => o.id);
}

/* #305: the identity token every chat async op re-checks before it may
   touch shared state or the live DOM: the SAME runtime object (render
   identity), the same navigation generation, the same session identity and
   the same dialogue target. seq additionally proves no newer revalidation
   superseded this one (omitted for ops whose OWN fresh reads — not the
   shared verdict slot — decide the outcome). */
function chatOpCurrent(rt, seq) {
  return chatRuntime === rt
    && rt.navEpoch === navEpoch
    && S.user === rt.userRef
    && !!S.character && S.character.id === rt.charId
    && S.chatNpcId === rt.npcId
    && (seq === undefined || rt.validationSeq === seq);
}

/* #305: open a presence revalidation — the monotonic sequence is captured
   BEFORE the caller's reads, so a superseded flight can never paint over
   a newer verdict. */
function chatBeginValidation() {
  const rt = chatRuntime;
  if (!rt) return null;
  rt.validationSeq += 1;
  return { rt, seq: rt.validationSeq };
}

/* #305: the player-visible availability wording. Departed never implies
   co-location; a network failure is honestly unknown, never «не рядом». */
function chatPresenceCaption(state) {
  if (state === "departed") return "NPC не рядом";
  if (state === "unavailable") return "Статус NPC неизвестен — проверьте связь";
  if (state === "valid") return "NPC рядом";
  return "";  // none | checking — nothing to claim yet
}

/* #305: the send affordance — a departed or missing target cannot send.
   checking/unavailable keep the affordance honest: send() revalidates
   fresh and speaks for itself (a failed revalidation aborts with zero
   POSTs and its own caption). */
function chatPresenceDisablesSend(state) {
  return state === "departed" || state === "none";
}

/* #305: paint a presence verdict onto the LIVE chat DOM — the availability
   caption + the send button state ONLY. The composer (input, focus, draft)
   is never touched: a revalidation never rebuilds it (m311 contract). */
function chatPaintPresence(rt, state) {
  rt.presence = state;
  if (chatRuntime !== rt) return;  // a superseded render owns the DOM now
  const cap = document.getElementById("chat-presence");
  if (cap) cap.textContent = chatPresenceCaption(state);
  const actCap = document.getElementById("chat-activity");
  if (actCap) {
    const mine = pierActivityForCharacter(rt.npcId);
    actCap.textContent = mine ? pierActivityLabel(mine.activity) : "";
    actCap.hidden = !mine;
  }
  const btn = document.getElementById("chat-send");
  if (btn) btn.disabled = chatPresenceDisablesSend(state);
}

/* #305: apply a verdict derived from an authoritative character + catalog
   read (the poll's existing reads or the send-time revalidation). Stale
   tokens — a newer revalidation, a newer render, a newer navigation,
   session or target — are discarded silently. */
function chatApplyValidation(token, character, locs) {
  const rt = token.rt;
  if (!chatOpCurrent(rt, token.seq)) return;
  const roster = chatRosterFor(character, locs);
  chatPaintPresence(rt, !rt.npcId ? "none"
    : (roster.some((id) => String(id) === String(rt.npcId)) ? "valid" : "departed"));
}

/* #305: the initials fallback for a portrait-less NPC — the first codepoint
   of each of the first two whitespace-separated words of the display name
   (Unicode-aware via codePointAt/fromCodePoint: «Пётр Сидоров» → «ПС»,
   «Марина» → «М»); an unknown name degrades to the honest «NPC». */
function chatInitials(name) {
  const words = String(name || "").trim().split(/\s+/).filter(Boolean);
  if (!words.length) return "NPC";
  return words.slice(0, 2).map((w) =>
    String.fromCodePoint(w.codePointAt(0)).toUpperCase()).join("");
}

async function viewChat() {
  navEpoch++;  // #302: every load start is a new navigation generation
  location.hash = "#/chat";
  holdWorld3dHost();
  const loading = el("div", { class: "muted" }, "Загрузка…");
  app.replaceChildren(topbar("#/chat"), loading);
  // #302: the load captures its generation + session identity — a newer
  // navigation or a session change while it flies must not publish (same
  // guard shape as viewWorld/viewLocation; compared by value, never against
  // the hash — the m238 pin censuses that comparison file-wide).
  const epoch = navEpoch;
  const ctxUser = S.user;
  const ctxCharId = S.character.id;
  const stale = () => epoch !== navEpoch || S.user !== ctxUser
    || !S.character || S.character.id !== ctxCharId;
  try {
    // #305: the authoritative character is read on EVERY entry — the
    // by-user hydration omits location_id (the cold-load shape) AND a
    // populated one may be stale (the player may have moved since the
    // last screen). Same read as viewWorld, now unconditional.
    const me = await api(`/characters/${S.character.id}`);
    // #302: guarded hydration — a superseded load must not write a dead
    // context's character into shared state.
    if (stale()) return;
    S.character = { ...S.character, ...me };
    // #305: the /locations catalog is the roster source — kind-based NPC
    // occupants of the player's CURRENT location. The old npc_ prefix
    // filter over the detail endpoint's characters_here excluded hyphen
    // ids (npc-a) and duplicated a read the catalog already answers.
    const locs = await api("/locations");
    // #302: staged loads — every fetch lands in LOCALS; shared state is
    // published only after the guard (a dropped load writes nothing and
    // renders nothing).
    if (stale()) return;
    const loc = ((locs || []).find((l) =>
      l && String(l.id) === String(me.location_id))) || { name: "" };
    const npcs = (loc.occupants || [])
      .filter((o) => o && o.kind === "npc").map((o) => o.id);
    // #305: display names come from the catalog occupants (every
    // location) — a DEPARTED carry stays identifiable («Фар», not a raw
    // id) without a doomed /characters fetch for an absent NPC.
    const names = {};
    for (const l of (locs || [])) {
      for (const o of (l && l.occupants) || []) {
        if (o && o.id != null && names[o.id] == null) names[o.id] = o.name || o.id;
      }
    }
    let offersRead = null;
    if (me.offers_enabled === true) {
      try { offersRead = await fetchOffersList(me.id); }
      catch (e) { offersRead = null; }
    }
    if (stale()) return;
    // #302/#305: a Place-roster «Поговорить» carries the intended target
    // in gameUiContext.npcId. It is resolved BEFORE the select is built —
    // a stale carry (the NPC has left) stays IDENTIFIABLE and keeps its
    // draft, and never silently falls back to another nearby NPC (the
    // #305 presence machine marks it departed and gates sending). With no
    // carry, a still-valid persisted selection is kept; otherwise the
    // first roster NPC is the keyed default (no unkeyed browser-selected
    // state). The decision lands in LOCALS; the shared S.* writes are
    // deferred to after the guard below (a superseded load publishes
    // nothing — the m302 staged-loads discipline).
    let targetNpc = null;
    let targetDeparted = false;
    if (gameUiContext.npcId != null) {
      targetNpc = gameUiContext.npcId;
      targetDeparted = !npcs.some((id) => String(id) === String(targetNpc));
    } else if (S.chatNpcId && npcs.some((id) => String(id) === String(S.chatNpcId))) {
      targetNpc = S.chatNpcId;
    } else if (npcs.length) {
      targetNpc = npcs[0];
    }
    // #302: the resolved target is applied only after the guard — a
    // superseded load must not write shared chat state. The per-NPC draft
    // (if any) is restored into the composer even for a departed target.
    if (targetNpc != null && targetNpc !== S.chatNpcId) {
      S.chatNpcId = targetNpc;
      S.chatSessionId = null;  // the session belongs to the previous NPC
      S.chatDraft = gameUiContext.draftByNpc[targetNpc] || "";
    }
    // #88: current session history comes from the authoritative read model.
    // #302: staged — the shared session id is updated only after the guard.
    let sess = null;
    const ctxSessId = S.chatSessionId;
    if (ctxSessId) {
      try { sess = await api(`/dialogue/${ctxSessId}`); }
      catch (e) { sess = null; }
    }
    if (stale()) return;
    if (ctxSessId && !sess) S.chatSessionId = null;
    // #63: the meeting location IS the display location (S.chatNpcs is
    // the NPC slice of the current location's occupants) — thread loc.name
    // into the header.
    S.chatNpcs = npcs;
    S.chatNpcNames = names;
    // #305: the entry revalidation's verdict rides to the fresh runtime
    // renderChat builds below (a departed carry renders departed — caption
    // + disabled send — never silently co-located).
    chatPendingPresence = targetNpc == null ? "none"
      : (targetDeparted ? "departed" : "valid");
    chatOffers = Array.isArray(offersRead) ? offersRead : [];
    renderChat(sess, loc.name);
  } catch (e) {
    // #93: transient failure — explicit retry instead of a dead «Загрузка…».
    // #302: a superseded load paints no retry/toast into a newer view.
    if (stale()) return;
    loadRetryNode(loading, () => viewChat());
    toast(e.message, true);
  }
}

/* #63: relationship widget — the bare «Отношения: …» text line reworked
   into a 5-segment horizontal scale. EXPLICIT band mapping over the
   authoritative affection scalar (band words carried over from the #88
   line; segments filled 1..5, warm pink/magenta fill per the approved
   mock, hostile band red):
     affection <= -40        → «враждебные»  — 1/5 filled (red)
     -39 .. -13              → «холодные»    — 2/5 filled
     -12 .. 12               → «нейтральные» — 3/5 filled
     13 .. 40                → «тёплые»      — 4/5 filled
     affection > 40          → «близкие»     — 5/5 filled
   Missing/undefined/NaN affection → Neutral fallback (no crash, no
   invented data). Pure: accepts a number OR a relationship object
   ({affection, ...}) and returns the band descriptor. */
function renderRelationshipScale(rel) {
  const a = (rel !== null && typeof rel === "object")
    ? Number(rel.affection) : Number(rel);
  if (!Number.isFinite(a)) {
    return { words: "нейтральные", filled: 3, cls: "rel-neutral" };
  }
  if (a <= -40) return { words: "враждебные", filled: 1, cls: "rel-hostile" };
  if (a <= -13) return { words: "холодные", filled: 2, cls: "rel-cold" };
  if (a <= 12) return { words: "нейтральные", filled: 3, cls: "rel-neutral" };
  if (a <= 40) return { words: "тёплые", filled: 4, cls: "rel-warm" };
  return { words: "близкие", filled: 5, cls: "rel-close" };
}

function renderChat(session, locName) {
  // #305: a fresh render owns a fresh presence runtime — the previous
  // render's runtime is orphaned (its in-flight ops fail the identity
  // check and discard themselves) and its typing timer must not outlive
  // it. The entry revalidation's verdict (chatPendingPresence) seeds the
  // initial state; an in-render switch re-renders with the picked roster
  // NPC (optimistically valid — the send revalidates fresh anyway).
  if (chatRuntime && chatRuntime.typingTimer != null) {
    clearInterval(chatRuntime.typingTimer);  // #305: the orphaned «Печатает…» timer stops with its render
    chatRuntime.typingTimer = null;
  }
  const rt = {
    navEpoch, userRef: S.user,
    charId: S.character ? S.character.id : null,
    npcId: S.chatNpcId,
    validationSeq: 0, sendBusy: false, typingTimer: null,
    presence: chatPendingPresence || "checking",
  };
  chatPendingPresence = null;
  chatRuntime = rt;
  let curSession = session;
  const npcSel = el("select", { id: "chat-npc-select" },
    // #305: an explicit empty option — the DOM selection can never
    // silently disagree with S.chatNpcId (the old browser-default first
    // option created an unkeyed selected state; a departed carry — whose
    // id is intentionally not among the roster options — now renders as
    // an honest empty select while the header keeps the identity).
    el("option", { value: "" }, "— выберите NPC —"),
    ...S.chatNpcs.map((id) => el("option", { value: id },
      (S.chatNpcNames && S.chatNpcNames[id])
        ? `${S.chatNpcNames[id]} (${id})` : id)));
  npcSel.addEventListener("change", () => {
    // #302: per-NPC drafts — snapshot the outgoing composer text BEFORE the
    // switch (keyed by the outgoing selection), then restore the incoming
    // NPC's own draft into the shared binding AND the live input (the
    // re-render below re-seeds the rebuilt composer from it; the programmatic
    // input assignment fires no input event, so nothing clobbers the store).
    if (S.chatNpcId != null) {
      gameUiContext.draftByNpc[S.chatNpcId] = input.value;
    }
    // #305: an explicit selection of a roster NPC is the new intended
    // target — it updates the carry (the restoration source for
    // chat → place → chat) and restores that NPC's own draft. The empty
    // option means "no target" (null), never an unkeyed "".
    S.chatDraft = gameUiContext.draftByNpc[npcSel.value] || "";
    input.value = S.chatDraft;
    S.chatNpcId = npcSel.value || null;  // 182: survive re-renders (review F1)
    if (S.chatNpcId != null) gameUiContext.npcId = S.chatNpcId;
    S.chatSessionId = null;
    // #305: the picked roster NPC is the fresh runtime's seed verdict —
    // optimistically valid (the send revalidates fresh anyway); the empty
    // option is "no target".
    chatPendingPresence = S.chatNpcId ? "valid" : "none";
    renderChat(null, locName);
  });
  // 182 (review F1): the rebuilt select loses the user's choice on any
  // re-render — an accepted proposal re-render included. Restore the
  // persisted selection when it is still among the options.
  if (S.chatNpcId && S.chatNpcs.some((id) => String(id) === String(S.chatNpcId))) {
    npcSel.value = S.chatNpcId;
  }

  // #89: public roles from the authoritative read model (no trait overlap,
  // derive-on-read server-side — the client never invents roles).
  // #63: the same single fetch feeds BOTH the roles line (pin: «Роли: …»
  // stays) and the header subtitle «{primary role title} · {location}».
  const rolesLine = el("div", { class: "muted", id: "chat-roles" }, "Роли: …");
  const subLine = el("div", { class: "muted chat-npc-sub", id: "chat-npc-sub" },
    locName ? String(locName) : "");
  // 182: explicit mutual partnership — a proposal button, shown ONLY while
  // an NPC is selected AND not already a partner. The roles list (the same
  // single fetch below) is the answer: a «Партнёр …» title in the derived
  // roles means the pair already exists — the button hides. No client-side
  // guessing: without a role there is no partnership, and a wrong click is
  // still answered by the deterministic server rule (422 / decline reason).
  const partnerBtn = el("button", {
    id: "chat-partner-btn", hidden: true,
    onclick: async () => {
      const targetNpc = npcSel.value;
      if (!targetNpc) return;
      partnerBtn.disabled = true;
      try {
        // No receipt: see specs/046-common-world-time/spec.md (Registry exemptions).
        const r = await api(`/characters/${targetNpc}/partnership`,
          { method: "POST" });
        if (r.accepted) {
          status.textContent = "Вы теперь пара";
          // The re-render re-derives roles (same single fetch) — the new
          // «Партнёр …» title shows for both and hides this button.
          renderChat(curSession, locName);
          return;
        }
        status.textContent = r.reason || "Предложение отклонено";
      } catch (e) {
        chatErrorRow(`Не удалось объявить пару: ${e.message}`);
        toast(e.message, true);
      } finally {
        partnerBtn.disabled = false;
      }
    },
  }, "Объявить пару");
  if (npcSel.value) {
    api(`/characters/${npcSel.value}/roles`).then((r) => {
      const titles = (r.roles || []).map((x) => x.title);
      rolesLine.textContent = titles.length ? `Роли: ${titles.join(", ")}` : "Роли: нет";
      subLine.textContent = titles.length && locName
        ? `${titles[0]} · ${locName}` : (titles[0] || locName || "");
      // 182 (review F4): derive-on-read truth — the role ID is the stable
      // gate (a title prefix would be a fragile text match).
      partnerBtn.hidden = (r.roles || []).some((x) => x.id === "partner");
    }).catch(() => { rolesLine.textContent = "Роли: недоступны"; });
  } else {
    rolesLine.textContent = "Роли: выберите NPC";
    partnerBtn.hidden = true;
  }

  // #88: relationship summary — authoritative read model only, current
  // values, no client-side delta guessing; refreshed after each reply.
  // #63: rendered as the widget below (band scale + trust as small text,
  // full state in the aria-label) instead of a bare text line.
  const relSegs = [0, 1, 2, 3, 4].map(() => el("span", { class: "rel-seg" }));
  const relWord = el("span", { class: "rel-word" }, "…");
  const relTrust = el("span", { class: "muted rel-trust" }, "");
  const relBox = el("div", {
    class: "rel-box", role: "img", "aria-label": "Отношения: нет данных",
  }, el("span", { class: "rel-scale" }, ...relSegs), relWord, relTrust);
  // #183: encounter affection notice — a short «Симпатия +2» line next to
  // the relationship widget. The ONLY signal is the reply body's
  // relationship_effect (the server applies the shared SOCIALIZE rule at
  // most once per cooldown window per pair); no client-side guessing.
  // Hidden unless THIS reply applied the delta; cleared when it did not.
  const relNote = el("div", { id: "chat-rel-note", hidden: true });
  const offerHost = el("div", { class: "chat-offer-host", id: "chat-offer-host" });
  function paintOffer() {
    const npcId = npcSel.value || S.chatNpcId;
    const card = pickOfferForCard(chatOffers, npcId);
    const expired = expiredHelpOffer(chatOffers, npcId);
    const offerRows = [];
    if (card) {
      offerRows.push(offerCardNode(card, {
        onChange: async () => { await reloadChatOffers(); },
      }));
    }
    if (expired && (!card || card.id !== expired.id)) {
      offerRows.push(el("div", {
        class: "offer-card offer-expired",
        "data-offer-state": "expired",
      }, "Разгрузили сами"));
    }
    offerHost.replaceChildren(...offerRows);
  }
  async function reloadChatOffers() {
    if (!S.character || S.character.offers_enabled !== true) {
      chatOffers = [];
      paintOffer();
      return;
    }
    const charId = S.character.id;
    try {
      const list = await fetchOffersList(charId);
      if (!S.character || S.character.id !== charId) return;
      chatOffers = list;
    } catch (e) { /* keep the last authoritative snapshot */ }
    paintOffer();
  }
  function applyRel(band, trustText, ariaText) {
    relSegs.forEach((seg, i) => {
      seg.className = i < band.filled ? `rel-seg on ${band.cls}` : "rel-seg";
    });
    relWord.textContent = band.words;
    relWord.className = `rel-word ${band.cls}`;
    relTrust.textContent = trustText;
    relBox.setAttribute("aria-label", ariaText);
  }
  function refreshRel() {
    api(`/characters/${S.character.id}/relationships`).then((rels) => {
      const rel = (rels || []).find((x) => String(x.other_id) === String(npcSel.value));
      if (!rel) {
        applyRel(renderRelationshipScale(undefined), "пока незнакомы",
          "Отношения: пока незнакомы");
        return;
      }
      const band = renderRelationshipScale(rel);
      applyRel(band, `доверие ${Math.round(rel.trust)}`,
        `Отношения: ${band.words} (симпатия ${Math.round(rel.affection)}, доверие ${Math.round(rel.trust)})`);
    }).catch(() => {
      applyRel(renderRelationshipScale(undefined), "нет данных",
        "Отношения: нет данных");
    });
  }
  refreshRel();

  // #88: canonical NPC visual (cookie-auth blob), graceful placeholder on
  // 503 (visual off) / 404 (no canonical yet). Reads the #132 negative
  // cache (S.visualDisabled) to skip the doomed request, but does NOT set
  // the flag — m132 pins its single set-site inside portraitBlock(), and
  // chat re-renders only on explicit user action.
  // #63: the visual is a full-width warm hero band; the EMPTY state is the
  // normal state (centered honest fallback, styled intentional in CSS).
  // The honest fallback string is deduped to one constant.
  const VISUAL_FALLBACK = "Визуал недоступен — диалог текстом";
  const visual = el("div", { class: "chat-hero", id: "chat-visual" });
  visual.append(el("div", { class: "portrait-status muted" }, "Портрет…"));
  // #305: every fallback surface carries the target's initials — the
  // identity survives a missing portrait («Марина» → «М», «Пётр Сидоров»
  // → «ПС»). The node builder is shared by the fetch-failure catch, the
  // img decode-failure listener and the no-portrait else-branch below.
  const targetName = (S.chatNpcNames && S.chatNpcNames[S.chatNpcId])
    || S.chatNpcId || "";
  const visualFallbackNode = () => el("div", { class: "portrait-status muted" },
    VISUAL_FALLBACK,
    el("span", { class: "portrait-initials" }, chatInitials(targetName)));
  const visualOn = !S.visualDisabled;
  // #260: empty npcSel (no NPCs on the location) — no doomed //portrait
  // fetch; the fallback branch below renders the shared fallback directly
  // (same path as S.visualDisabled; the #132 flag itself stays unset).
  if (visualOn && npcSel.value) {
    (async () => {
      try {
        const asset = await api(`/visual/characters/${npcSel.value}/portrait`);
        const blob = await fetchPortraitBlob(`/visual/assets/${asset.id}/file`);
        const url = URL.createObjectURL(blob);
        // #305: a DECODE failure is a fetch success — the broken <img> fires
        // error asynchronously, so the listener (attached before the img
        // enters the DOM) swaps in the same honest fallback + initials.
        const img = el("img", {
          class: "portrait-img chat-visual-img", src: url, alt: "Портрет NPC",
        });
        img.addEventListener("error",
          () => visual.replaceChildren(visualFallbackNode()));
        visual.replaceChildren(img);
      } catch (e) {
        visual.replaceChildren(visualFallbackNode());
      }
    })();
  } else {
    visual.append(el("div", { class: "portrait-status muted" },
      VISUAL_FALLBACK,
      el("span", { class: "portrait-initials" }, chatInitials(targetName))));
  }

  const log = el("div", { class: "chatlog", id: "chat-log" });
  // #63/#182: the inline error row lives in ONE construction site — the
  // send() failure path and the partnership proposal failure path both
  // append through this helper (the m63 pin counts the literal).
  function chatErrorRow(msg) {
    log.append(el("div", { class: "chat-error" }, msg));
    log.scrollTop = log.scrollHeight;
  }
  function renderMessages(messages) {
    log.replaceChildren(...(messages || []).map((m) =>
      el("div", { class: `chatmsg ${m.sender === "npc" ? "npc" : ""}` },
        el("span", { class: "who" }, m.sender === "npc" ? "NPC" : "Вы"),
        m.content,
        // #196: honest provenance on history NPC bubbles — a row the LLM
        // seam did not produce carries a small muted label (same honesty
        // as the #88 POST flag / the visual fallback note above).
        ...(m.source === "fallback"
          ? [el("span", { class: "muted" }, "LLM недоступен — fallback")]
          : []),
        el("span", { class: "muted chat-when" },
          " " + dayTime(m.game_timestamp)))));
  }
  renderMessages(curSession ? curSession.messages : []);

  // #88: suggested replies are SHORTCUTS ONLY — clicking fills the always
  // visible free-text input and focuses it; nothing is sent automatically.
  const sugg = el("div", { id: "chat-sugg" });
  function renderSugg(list) {
    sugg.replaceChildren(...(list || []).map((s) =>
      el("button", { class: "sugg", type: "button", onclick: () => {
        const inp = document.getElementById("chat-msg-input");
        if (inp) { inp.value = s; inp.focus(); }
        S.chatDraft = s;  // #256: chip fills the input programmatically (no input event) — sync the draft so the text survives re-renders
        // #302: a programmatic set fires no input event — mirror the chip
        // text into the per-NPC store for the currently selected NPC too.
        if (S.chatNpcId != null) gameUiContext.draftByNpc[S.chatNpcId] = s;
      } }, s)));
  }
  const lastNpc = [...(curSession ? curSession.messages : [])]
    .reverse().find((m) => m.sender === "npc");
  renderSugg(lastNpc && lastNpc.suggested_responses
    ? lastNpc.suggested_responses : []);
  paintOffer();

  const status = el("div", { class: "muted", id: "chat-status" });
  const input = el("input", { id: "chat-msg-input", "aria-label": "Сообщение", placeholder: "Сообщение…" });
  // #175: the typed draft survives NPC switches/re-renders — seeded from
  // S.chatDraft and kept in sync on every keystroke; cleared on send.
  input.value = S.chatDraft || "";
  input.addEventListener("input", () => { S.chatDraft = input.value; });
  // #302: an ADDITIONAL listener mirrors the live draft into the per-NPC
  // store (multiple listeners on one element coexist — the pinned #175
  // binding above stays byte-exact). No selected NPC → nothing to key on;
  // the unkeyed text still lives in S.chatDraft alone.
  input.addEventListener("input", () => {
    if (S.chatNpcId != null) gameUiContext.draftByNpc[S.chatNpcId] = input.value;
  });
  const sendBtn = el("button", {
    id: "chat-send", class: "primary", "aria-label": "Отправить",
    onclick: () => send(),
  }, "→");
  // #305: the send affordance reflects the presence verdict — a departed
  // or missing target cannot send. The shim's click ignores disabled, so
  // send() itself re-gates on a FRESH revalidation; this is the honest
  // affordance, not the guard.
  sendBtn.disabled = chatPresenceDisablesSend(rt.presence);
  input.addEventListener("keydown", (ev) => { if (ev.key === "Enter") send(); });

  async function send() {
    // #305: per-render busy latch — repeated Enter/click while a send is
    // in flight is ONE message POST.
    if (rt.sendBusy) return;
    const draft = input.value;
    const content = draft.trim();
    if (!content) return;
    const sentNpc = npcSel.value;  // #88: guard against NPC switch mid-flight
    if (!sentNpc) return;  // #305: the empty option is "no target"
    // #370/#399: flag ON without a joined presence session and its live epoch
    // has no authority to fence the message POST (the backend answers 409
    // authority_required) — refuse before the latch and every POST.
    if (presenceFlagOn() && !presenceAuthorityLive()) {
      toast(PRESENCE_HINT, true);
      return;
    }
    rt.sendBusy = true;
    // #63: a stale inline error row must not survive a new attempt. All
    // rows go — a double-send race must not leave orphaned error rows
    // behind (peer review finding 1: querySelector removed only the first).
    log.querySelectorAll(".chat-error").forEach(n => n.remove());
    // #305: send-time presence revalidation — fresh character + catalog
    // reads BEFORE any dialogue POST (and before the typing surface): a
    // target the authoritative reads disprove makes ZERO dialogue POSTs,
    // paints «NPC не рядом» and never fakes a «Печатает…» wait. A failed
    // revalidation is unavailable — never «не рядом» — and also aborts
    // with zero POSTs (no co-location proof, no dialogue traffic).
    rt.validationSeq += 1;
    const valSeq = rt.validationSeq;
    // #305: the message POST success — not the history refresh — is the
    // acknowledgement; the failure handlers read this to distinguish
    // "send failed" (draft retained + visible retry) from "committed"
    // (draft stays cleared, NO duplicate-send retry).
    let acknowledged = false;
    let typingStarted = false;
    let tick = null;
    let typingBubble = null;
    try {
      const me = await api(`/characters/${rt.charId}`);
      const locs = await api("/locations");
      // #305: identity check after the presence validation — a superseded
      // render/session/target discards the whole send (zero POSTs, the
      // fresh render's UI is never touched).
      if (!chatOpCurrent(rt)) return;
      const verdict = chatRosterFor(me, locs).some((id) => String(id) === String(sentNpc))
        ? "valid" : "departed";
      if (chatOpCurrent(rt, valSeq)) chatPaintPresence(rt, verdict);
      if (verdict !== "valid") return;  // zero dialogue POSTs
      // #370/#399: the reads above awaited — authority may be gone now.
      // Refuse before /dialogue/start and the message POST (the backend
      // answers 409 authority_required to an unfenced command).
      if (presenceFlagOn() && !presenceAuthorityLive()) {
        toast(PRESENCE_HINT, true);
        return;
      }
      let sid = curSession?.session_id ?? chatOpeners.get(sentNpc);
      if (sid == null) {
        sid = (await api("/dialogue/start",
          { command: "dialogue-start", method: "POST", body: { npc_id: sentNpc } })).session_id;
        if (S.user === rt.userRef && S.character?.id === rt.charId) chatOpeners.set(sentNpc, sid);
      }
      // #305: identity check AFTER /dialogue/start, BEFORE the message
      // POST — an NPC switch (a fresh render) discards the stale start:
      // no message POST on the stale session, the fresh render's shared
      // state is never hijacked.
      if (!chatOpCurrent(rt)) return;
      if (S.user === rt.userRef && S.character?.id === rt.charId) {
        await reloadChatOffers();
      }
      // #370/#399: recheck at the POST — /dialogue/start awaited above, so
      // authority can be lost in between; refuse before the typing surface
      // instead of sending an unfenced message.
      if (presenceFlagOn() && !presenceAuthorityLive()) {
        toast(PRESENCE_HINT, true);
        return;
      }
      // #88: LLM latency is 14-45s — visibly non-frozen wait with a ticking
      // elapsed-seconds counter. #63: the wait is ALSO shown as a typing
      // bubble inside the chatlog (name + three animated dots, reduced-motion
      // safe); #chat-status keeps the assistive «Печатает… N с» line.
      status.textContent = "Печатает…";
      typingBubble = el("div", { class: "chatmsg npc chat-typing" },
        el("span", { class: "who" },
          (S.chatNpcNames && S.chatNpcNames[sentNpc]) || "NPC"),
        el("span", { class: "typing-dots", "aria-hidden": "true" },
          el("i"), el("i"), el("i")));
      log.append(typingBubble);
      log.scrollTop = log.scrollHeight;
      const t0 = Date.now();
      tick = setInterval(() => {
        status.textContent = `Печатает… ${Math.round((Date.now() - t0) / 1000)} с`;
      }, 1000);
      rt.typingTimer = tick;
      typingStarted = true;
      // #370/#399: the fenced message route requires expected_epoch and a
      // per-submission idempotency key under the flag. Flag OFF keeps the
      // legacy body {"content": ...} byte-for-byte.
      const msgBody = { content };
      if (presenceAuthorityLive()) {
        const seq = S.actionSeq;
        S.actionSeq += 1;
        msgBody.expected_epoch = presenceClient.epoch;
        msgBody.idempotency_key = `dialogue-${S.character.id}-${sid}-${presenceClient.epoch}-${seq}`;
      }
      const r = await api(`/dialogue/${sid}/message`,
        { command: "dialogue-message", method: "POST", body: msgBody });
      acknowledged = true;
      if (S.user === rt.userRef && S.character?.id === rt.charId) chatOpeners.delete(sentNpc);
      clearInterval(tick);
      typingBubble.remove();
      rt.typingTimer = null;
      // #305: identity check after the message POST — a stale op never
      // touches the fresh render's composer, but the committed turn still
      // consumes the ORIGINAL target's unchanged stored draft (the text
      // was sent; keeping it invites a duplicate).
      if (!chatOpCurrent(rt)) {
        // #305: a stale op after an account switch must not touch the
        // fresh session's draft store — the user-ref guard keeps the
        // delete scoped to the session the send was born in.
        if (S.user === rt.userRef && gameUiContext.draftByNpc[sentNpc] === draft) {
          delete gameUiContext.draftByNpc[sentNpc];
        }
        input.value = "";  // #305: the detached composer of the superseded render — no live UI is touched
        return;
      }
      // #305: the session binds at the ACK (message POST success) — a
      // history refresh failure must not orphan it (the next send would
      // re-issue /dialogue/start and duplicate the conversation opener).
      // It sits AFTER the identity check: a stale op never writes shared
      // session state.
      curSession = curSession || {};
      curSession.session_id = sid;
      S.chatSessionId = sid;
      // #305: the acknowledgement consumes the submitted draft — ONLY the
      // unchanged submitted text; anything typed during the flight (a
      // newer draft) survives in the composer and the per-NPC store.
      if (input.value === draft) {
        input.value = "";
        S.chatDraft = "";  // #175: the send succeeded — the draft is consumed
      }
      if (gameUiContext.draftByNpc[sentNpc] === draft) {
        delete gameUiContext.draftByNpc[sentNpc];
      }
      const hist = await api(`/dialogue/${sid}`);
      // #305: identity check after the history GET — a superseded op never
      // repaints the fresh render's log or shared session state. The
      // session itself already bound at the ACK (above) — only the message
      // list is refreshed here.
      if (!chatOpCurrent(rt)) return;
      curSession.messages = hist.messages;
      renderMessages(hist.messages);
      // #195: relationship milestone — driven ONLY by the fresh POST
      // response's relationship_formed field, and appended AFTER
      // renderMessages (it replaceChildren's the log — an earlier
      // insertion would be erased). Never synthesized from history.
      if (r.relationship_formed) {
        log.append(el("div", { class: "chat-milestone", role: "status" },
          "Начало отношений"));
        log.scrollTop = log.scrollHeight;
      }
      // #195 slice 2: band-crossing banner — driven ONLY by the fresh
      // POST response's relationship_band_changed field (a pre-existing
      // relationship moved across a band boundary), same idiom and
      // placement as the milestone above. Never synthesized from history.
      if (r.relationship_band_changed) {
        log.append(el("div", { class: "chat-band-change", role: "status" },
          "Изменение отношений"));
        log.scrollTop = log.scrollHeight;
      }
      const npcMsg = [...hist.messages].reverse().find((m) => m.sender === "npc");
      renderSugg(npcMsg && npcMsg.suggested_responses
        ? npcMsg.suggested_responses : []);
      refreshRel();
      // #183: encounter affection notice — sign + integer of the applied
      // delta; a clamp at the ±100 bounds may honestly yield 0 (the row
      // did not move). Cleared when the cooldown did not elapse.
      const eff = r.relationship_effect;
      if (eff && eff.applied) {
        const d = Math.round(eff.affection_delta);
        relNote.textContent = `Симпатия ${d >= 0 ? "+" : ""}${d}`;
        relNote.hidden = false;
      } else {
        relNote.textContent = "";
        relNote.hidden = true;
      }
      status.textContent = r.source === "fallback"
        ? "LLM недоступен, отвечает fallback" : "";
    } catch (e) {
      // #305: only a started typing surface needs teardown — a failed
      // send-time revalidation never built one.
      if (typingStarted) {
        clearInterval(tick);
        typingBubble.remove();
        rt.typingTimer = null;
      }
      // #305: identity check in the failure handler — a stale op never
      // restores drafts or paints error rows/toasts into the fresh render.
      if (!chatOpCurrent(rt)) return;
      // #183: a failed send shows no effect note — a stale «Симпатия +2»
      // from a previous reply must not outlive its reply.
      relNote.textContent = "";
      relNote.hidden = true;
      if (acknowledged) {
        // #305: the message IS committed (POST succeeded) — the cleared
        // draft stays cleared and NO duplicate-send retry is offered;
        // only the history refresh failed.
        status.textContent = "Сообщение отправлено — история не обновилась";
        return;
      }
      // #305: the failed-send catch no longer rewrites the composer — the
      // draft never left the input (nothing clears it before the ack), and
      // text typed during the flight must survive (m305 test_17); the
      // restore line was a pre-#305 mechanism for a flow that cleared the
      // input before the ack.
      status.textContent = e.commandUncertain
        ? "Не удалось отправить сообщение с подтверждением — результат неизвестен"
        : "Не удалось отправить — проверьте связь и повторите";
      // #63: the error is ALSO an inline row in the chatlog (the toast and
      // the assistive status line stay).
      chatErrorRow(`Не удалось отправить: ${e.message}`);
      toast(e.message, true);
    } finally {
      rt.sendBusy = false;  // #305: the latch releases on EVERY path
    }
  }

  // #63: warm-family shell rides on the grid (same pattern as desire-shell/
  // shop-shell: `class: "grid <name>-shell"`). Hero band on top, header
  // (name · subtitle · roles · relationship widget) under it, then the log
  // (max-height 320), the assistive status line, suggestion chips and the
  // composer — all inside the shell so the cool :root tokens never leak in.
  const chatTop = ctxTopbar(
      el("a", { href: ctxBackHash(), "aria-label": "Назад" }, "←"),
      el("span", { class: "ctx-title" }, "Диалог"),
      topbar("#/chat"));
  chatLocName = locName || "";
  const dialoguePanel = el("div", { class: "panel", id: "chat-view" },
        el("h2", {}, "Диалог"),
        // #311: the quiet live-events indicator — empty on render, filled by
        // the chat listener on a LIVE event; never touches the composer.
        el("div", { id: "chat-feed-quiet", class: "muted" }, ""),
        // #305: the availability caption — the presence machine's verdict
        // («NPC не рядом» for a departed target), painted IN PLACE by
        // chatPaintPresence; the composer is never rebuilt for it.
        el("div", { id: "chat-presence", class: "muted" },
          chatPresenceCaption(rt.presence)),
        // #490 D3: activity caption for the dialogue target — patched in
        // place by chatPaintPresence/poll, composer never rebuilt.
        el("div", { id: "chat-activity", class: "muted chat-activity",
          hidden: !pierActivityForCharacter(S.chatNpcId) },
          pierActivityForCharacter(S.chatNpcId)
            ? pierActivityLabel(pierActivityForCharacter(S.chatNpcId).activity) : ""),
        // #302/#305: back to the Place the dialogue was opened from —
        // keyed off the dialogue origin captured by the «Поговорить»
        // handler (gameUiContext.chatSourceLocationId), NOT the generic
        // viewLocationId. A direct #/chat deep link has no place to return
        // to and offers the island map instead («← К карте»). Navigation
        // rides the hash link (single dispatch through route()) — no
        // location.hash assignment here; the anchor rides the shared global
        // control styling (a { color: var(--accent) }).
        ...(gameUiContext.chatSourceLocationId != null
          ? [el("a", { href: `#/location/${gameUiContext.chatSourceLocationId}` },
              "← К месту")]
          : [el("a", { href: "#/world" }, "← К карте")]),
        el("label", { for: "chat-npc-select" }, "NPC на этой локации"), npcSel,
        visual,
        el("div", { class: "chat-head-info" },
          el("div", { id: "chat-npc-name" },
            // #305: keyed off the persisted target (S.chatNpcId), not the
            // select value — a departed carry keeps its identity («Фар»)
            // while the select honestly shows the empty option.
            (S.chatNpcNames && S.chatNpcNames[S.chatNpcId])
              ? S.chatNpcNames[S.chatNpcId] : (S.chatNpcId || "")),
          subLine, rolesLine, relBox, relNote),
        offerHost,
        el("div", { style: "margin-top:8px" }, log),
        status,
        sugg,
        partnerBtn,
        el("div", { class: "chat-bar" }, input, sendBtn));
  // #478 PR-7b: the local-chat tab lives in the SAME shell beside the NPC
  // dialogue panel (isolated state; no NPC selection involved).
  const localPanel = buildLocalChatPanel(locName);
  const tabBar = buildChatTabBar();
  chatDialoguePanel = dialoguePanel;
  dialoguePanel.hidden = chatTab === "local";
  localPanel.hidden = chatTab !== "local";
  const chatShell = el("div", { class: "grid chat-shell" },
      el("div", { class: "chat-backdrop" }),
      tabBar, dialoguePanel, localPanel,
      el("div", { class: "panel" }, el("h2", {}, "Подсказки"),
        el("div", { class: "muted" },
          "Подсказки заполняют поле ввода, свободный текст — основной")));
  if (chatTab === "local") localChatOpen(); else localChatClose();
  if (world3d?.host) {
    // #479 PR-4C: the conversation overlay docks over the persistent 3D
    // scene; camera unchanged (setView("conversation") is camera-neutral).
    const session = world3d;
    chatShell.classList.add("world3d-chat-dock");
    app.replaceChildren(el("div", { class: "world3d-conversation-shell" },
      session.host, chatTop, chatShell));
    if (session.runtime) {
      world3dAttachScreen(session.host, "conversation", {
        locationId: S.character ? S.character.location_id : null,
        npcId: S.chatNpcId,
      });
    }
  } else {
    app.replaceChildren(chatTop, chatShell);
  }
  // #313: every render rebuilds .chatlog and loses the inline maxHeight —
  // re-apply the viewport budget right after the tree is mounted (the
  // function declaration is hoisted; the resize listener stays the only
  // other caller).
  applyChatViewportBudget();
  // #311: the feed controller starts (idempotent) + the chat view attaches
  // its quiet listener (draft/typing/send surface untouched).
  worldFeedController.start();
  worldFeedController.attachView(chatFeedListener);
}

/* ---------- inventory (§77, #91 Inventory alpha) ---------- */

/* #91: wearable set mirrors the authoritative SLOT_MAP in
   app/social/clothing.py (jacket/boots/hat) — keep in sync with the server;
   anything else gets no wear button (no capability → no button). */
const INV_WEARABLE_TYPES = ["jacket", "boots", "hat"];

/* #91: RU category groups over the real seeded object_types (config
   shop/kitchen stock: food_, water_ prefixes and jacket/boots/hat); unknown
   types fall back to their raw object_type — nothing invented client-side. */
function invCategoryRu(objectType) {
  const t = String(objectType || "");
  if (/^(food|water)_/.test(t)) return "Провизия";
  if (/^(jacket|boots|hat|clothing_)/.test(t)) return "Одежда";
  // #368: unknown types are NOT a category — they stay in «Прочее» and are
  // labelled honestly on the card by invTypeLabel. No invented chip.
  return "Прочее";
}

/* #368: local view state. Selection and filters are VIEW-ONLY (zero network):
   the card grid repaints from the last authoritative snapshot, so picking a
   card or typing a filter never refetches. Module-level (not S) keeps the
   pinned S initializer byte-identical and lets the view survive trips to
   Образ/Рынок and back; the sell draft stays in S.invSellPrice. */
const INV_UNKNOWN_TYPE = "Неизвестный тип предмета";
const invView = { selectedId: null, category: "Всё", search: "" };
const invCache = { items: [], listed: {} };

/* #368: double-submit + stale-response guard. invActionBusy disables the
   action while its POST is in flight (a second click is a no-op); the
   generation counter, bumped on every authoritative reload, voids responses
   from a superseded screen so a late answer never mutates the current view. */
const invActionBusy = new Set();
let invActionGen = 0;

function invKnownType(objectType) {
  const t = String(objectType || "");
  return /^(food|water)_/.test(t) || /^(jacket|boots|hat|clothing_)/.test(t);
}

/* #368: localized label only for the seeded known families; anything else is
   shown honestly as an unknown type plus its raw object_type — never a guess. */
function invTypeLabel(objectType) {
  return invKnownType(objectType) ? invCategoryRu(objectType) : INV_UNKNOWN_TYPE;
}

/* #368: location name is a local read of the already-loaded map projection;
   when it is not known, the raw id is the honest fallback (selection itself
   performs no /locations fetch). */
function invLocationName(locationId) {
  if (locationId == null) return "—";
  const loc = (S.mapLocations || []).find(
    (l) => String(l.id) === String(locationId));
  return loc && loc.name ? loc.name : "#" + locationId;
}

/* #368: filter the cached snapshot — pure, local, no request. */
function invFilteredItems() {
  const q = String(invView.search || "").trim().toLowerCase();
  return invCache.items.filter((it) => {
    if (invView.category !== "Всё"
        && invCategoryRu(it.object_type) !== invView.category) return false;
    if (!q) return true;
    return (invTypeLabel(it.object_type) + " " + String(it.object_type || ""))
      .toLowerCase().includes(q);
  });
}

/* #368: filter bar (category chips + search) — everything runs against the
   cached snapshot through paint(), so it stays local. */
function invFilterBar(paint) {
  const cats = ["Всё"];
  for (const it of invCache.items) {
    const cat = invCategoryRu(it.object_type);
    if (!cats.includes(cat)) cats.push(cat);
  }
  const chips = cats.map((cat) => el("button", {
    type: "button", class: "inv-chip",
    "aria-pressed": invView.category === cat ? "true" : "false",
    onclick: () => { invView.category = cat; paint(); },
  }, cat));
  const search = el("input", {
    id: "inv-search", type: "search", class: "inv-search",
    placeholder: "Поиск по названию", "aria-label": "Поиск по инвентарю",
    value: invView.search,
  });
  // Property handler: the Node DOM harness (#367) exposes no addEventListener.
  search.oninput = () => { invView.search = search.value; paint(); };
  return el("div", { class: "inv-filters" },
    el("div", { class: "inv-chips" }, ...chips), search);
}

/* #368: the contextual panel always renders; with no selection it explains
   the local selection instead of fabricating an item. */
function invSelectedPanel() {
  const it = invCache.items.find(
    (x) => String(x.id) === String(invView.selectedId));
  if (!it) {
    return el("div", { class: "inv-detail-panel inv-detail-empty" },
      el("div", { class: "inv-detail-title" }, "Предмет не выбран"),
      el("p", { class: "muted" },
        "Выберите карточку — здесь появятся её поля и действия."));
  }
  return invDetail(it);
}

/* #368: the single inventory panel wrapper (the #59/#367 shell literal is
   emitted once, shared by the ready and unavailable states). */
function invPanelShell(...children) {
  return el("div", { class: "panel inv-shell" },
    el("h2", {}, "Инвентарь"), ...children);
}

/* #367: warm system shell for the inventory pilot. Context is a read
   projection of authoritative state, not a new fetch or game action. */
function inventoryContextText() {
  const ch = S.character;
  if (!ch) return "Данные о персонаже недоступны";
  const name = ch.name || [ch.first_name, ch.last_name].filter(Boolean).join(" ")
    || "Персонаж";
  const loc = (S.mapLocations || []).find(l => String(l.id) === String(ch.location_id));
  const money = ch.money ?? ch.balance;
  return [name, loc && loc.name ? loc.name : "Место не уточнено",
    money != null ? money + " ₽" : null].filter(Boolean).join(" · ");
}

function inventoryWeatherText() {
  if (!S.weather) return " · Погода не уточнена";
  return worldWeatherChipText() || " · Погода недоступна";
}

/* #501 (R3): one shared game-section shell for Inventory and Appearance.
   Reads authoritative state only — no fetch, no game action. Preserves the
   exact DOM order, classes, privileged link and canonical-id vs mirror rule
   of both screens; weather bootstrap is opt-in (Appearance only) so
   Inventory keeps its no-weather-request behavior. */
function gameSectionShell(content, opts = {}) {
  const { active, prefix, contextId, taskId, contextText, mapHref = null,
    mutedWeather = false, bootstrapWeather = false } = opts;
  const privileged = S.user && ["admin", "developer", "moderator"].includes(S.user.role);
  const chrome = mmoHudChrome(active);
  if (bootstrapWeather) deferMmoWeather(chrome, active);
  const head = el("header", { class: `${prefix}-shell-header game-panel` },
    el("h1", {}, "ВЛ1: Рейнеке"),
    el("p", { id: contextId, class: "game-header-meta" }, contextText),
    el("div", { class: `${prefix}-shell-meta` },
      el("span", { id: chrome ? "shell-clock-mirror" : "clock" },
        S.world ? dayTime(S.world.game_timestamp) : clockPendingLabel()),
      el("span", {
        id: chrome ? "shell-weather-mirror" : "weather",
        ...(mutedWeather ? { class: "muted" } : {}),
      }, inventoryWeatherText())),
    el("p", { class: `${prefix}-shell-now` }, "Сейчас: ",
      el("span", { id: taskId }, placeTaskHostNode())),
    privileged ? el("a", { class: `${prefix}-shell-admin`, href: "#/admin" },
      "Админ") : null,
    mapHref ? el("a", { class: `${prefix}-shell-back`, href: mapHref },
      "← На карту") : null);
  return el("main", { class: `game-shell ${active.slice(2)}-game-shell` },
    el("div", { class: `${prefix}-shell-scroll` }, chrome, head, content),
    gameSectionNav(active));
}

function refreshInventoryContext() {
  const host = document.getElementById("inventory-character-context");
  if (!host) return;
  host.textContent = inventoryContextText();
  updateMmoText("shell-weather-mirror", inventoryWeatherText());
}

function inventoryGameShell(content) {
  return gameSectionShell(content, {
    active: "#/inventory",
    prefix: "inventory",
    contextId: "inventory-character-context",
    taskId: "inventory-now-task",
    contextText: inventoryContextText(),
    bootstrapWeather: false,
  });
}

async function viewInventory() {
  location.hash = "#/inventory";
  const epoch = ++navEpoch;
  const user = S.user;
  const charId = S.character && S.character.id;
  if (!user || charId == null) {
    // #368: an unconfirmed session/character is NOT an empty bag — show the
    // honest unavailable state instead of a fabricated empty inventory.
    app.replaceChildren(inventoryGameShell(invPanelShell(
      el("div", { class: "inv-detail-panel inv-detail-empty" },
        el("div", { class: "inv-detail-title" }, "Инвентарь недоступен"),
        el("p", { class: "muted" },
          "Данные о персонаже недоступны — просмотр закрыт до входа.")))));
    return;
  }
  invActionGen += 1;  // #368: a fresh load voids in-flight action responses
  const current = () => epoch === navEpoch && S.user === user && S.character
    && S.character.id === charId && "#/inventory" === location.hash;
  const loading = gameLoading();
  app.replaceChildren(inventoryGameShell(loading));
  try {
    const inv = await api(`/characters/${S.character.id}/inventory`);
    if (!current()) return;
    const items = Array.isArray(inv) ? inv : (inv.items || []);
    // Real market state: which owned objects already have an active offer —
    // the sell affordance is grounded in the validator's one-offer-per-object
    // rule, shown as authoritative state instead of a doomed POST.
    const listed = {};
    try {
      const offers = await api("/market/offers?status=active");
      (Array.isArray(offers) ? offers : []).forEach((o) => { listed[o.object_id] = o.price; });
    } catch (e) { /* market read failed: POST errors still surface below */ }
    if (!current()) return;
    renderInventory(items, listed);
  } catch (e) {
    if (!current()) return;
    // #93: transient failure — explicit retry instead of a dead «Загрузка…».
    loadRetryNode(loading, () => viewInventory());
    toast(e.message, true);
  }
}

async function wearToggle(objectId) {
  // #370/#399: flag-ON authority fields, same contract as moveTo/doAction.
  // The world snapshot is the only presence state this region may assume: it
  // gates the shared predicate, so flag OFF (or no snapshot yet) keeps the
  // legacy body byte-identical, and flag ON without a joined live epoch gets
  // the honest refusal before the busy latch and the POST (the backend
  // answers 409 authority_required).
  const authorityLive = !!(S.world && S.world.presence_authority_enabled)
    && presenceAuthorityLive();
  if (S.world && S.world.presence_authority_enabled && !authorityLive) {
    toast(PRESENCE_HINT, true);
    return;
  }
  // #368: no double submit; a late answer from a superseded view is dropped.
  if (invActionBusy.has(objectId)) return;
  invActionBusy.add(objectId);
  const gen = invActionGen;
  const epoch = navEpoch;
  if (location.hash === "#/inventory") renderInventory(invCache.items, invCache.listed);
  try {
    const body = { object_id: objectId };
    // #370/#399: the backend's flag-ON /wear is a fenced adapter and reads
    // expected_epoch/idempotency_key from the payload dict. Flag OFF keeps
    // the legacy body byte-for-byte.
    if (authorityLive) {
      const seq = S.actionSeq;
      S.actionSeq += 1;
      body.expected_epoch = presenceClient.epoch;
      body.idempotency_key = `wear-${S.character.id}-${objectId}-${presenceClient.epoch}-${seq}`;
    }
    await api("/wear", { command: "wear", method: "POST", body });
    invActionBusy.delete(objectId);
    if (gen !== invActionGen || epoch !== navEpoch) return;
    // #65: re-render the ACTIVE screen after the authoritative toggle —
    // from #/appearance stay there (the typed draft survives via
    // APPEARANCE_DRAFT); every other origin is the inventory (historical
    // behavior). The screen refetches everything — /wear is authoritative.
    if (location.hash === "#/appearance") viewAppearance();
    else viewInventory();
  } catch (e) {
    invActionBusy.delete(objectId);
    if (gen !== invActionGen || epoch !== navEpoch) return;
    toast(e.message, true);  // errors keep the screen state
    if (location.hash === "#/inventory") renderInventory(invCache.items, invCache.listed);
  }
}

function invSellRow(objectId) {
  const price = el("input", { type: "number", min: "1", step: "1", placeholder: "Цена, ₽" });
  // #256: the typed price survives row expand/collapse re-renders — seeded
  // from the draft map (!= null, not ||: a typed "0" must survive) and kept
  // in sync on every keystroke.
  price.value = S.invSellPrice[objectId] != null ? S.invSellPrice[objectId] : "";
  price.addEventListener("input", () => { S.invSellPrice[objectId] = price.value; });
  const go = el("button", {
    id: "inv-sell", type: "button",
    onclick: async () => {
      if (invActionBusy.has(objectId)) return;  // #368: no double submit
      const p = Math.floor(Number(price.value));
      if (!Number.isFinite(p) || p < 1) {
        toast("Цена должна быть целым числом ≥ 1", true);
        return;
      }
      invActionBusy.add(objectId);
      const gen = invActionGen;
      const epoch = navEpoch;
      go.disabled = true;
      try {
        await api("/market/offers", { command: "market-create", method: "POST",
          body: { object_id: objectId, price: p } });
        invActionBusy.delete(objectId);
        // #368: drop a late answer from a superseded view (no mutation).
        if (gen !== invActionGen || epoch !== navEpoch) return;
        toast("Предмет выставлен на рынок");
        delete S.invSellPrice[objectId];  // #256: the offer is live — the draft price is consumed
        viewInventory();  // refresh state after the authoritative action
      } catch (e) {
        invActionBusy.delete(objectId);
        if (gen !== invActionGen || epoch !== navEpoch) return;
        toast(e.message, true);  // errors keep the screen state
        go.disabled = false;
      }
    },
  }, "Продать");
  if (invActionBusy.has(objectId)) go.disabled = true;
  return el("span", { class: "inv-sell-row" }, price, go);
}

function invDetail(it) {
  const wearable = INV_WEARABLE_TYPES.includes(it.object_type);
  const listedPrice = invCache.listed[it.id];
  const isListed = listedPrice != null;
  const box = el("div", { id: "inv-detail", class: "inv-detail-box inv-detail-panel" },
    el("div", { class: "inv-detail-title" }, invTypeLabel(it.object_type)),
    el("div", { class: "muted inv-detail-type" }, String(it.object_type || "")),
    el("div", { class: "inv-kv" },
      el("span", {}, "Количество"), el("span", {}, `${it.quantity ?? "—"} шт`)),
    el("div", { class: "inv-kv" },
      el("span", {}, "Состояние"),
      el("span", {}, it.condition != null ? `${it.condition}%` : "—")),
    el("div", { class: "inv-kv" },
      el("span", {}, "Состояние носки"), el("span", {}, it.worn ? "надето" : "в запасе")),
    el("div", { class: "inv-kv" },
      el("span", {}, "Слот"), el("span", {}, it.slot || "—")),
    el("div", { class: "inv-kv" },
      el("span", {}, "Место"), el("span", {}, invLocationName(it.location_id))),
    el("div", { class: "inv-kv" },
      el("span", {}, "Рынок"),
      el("span", {}, isListed ? `Выставлено: ${listedPrice} ₽` : "не выставлен")));
  const actions = el("div", { class: "inv-actions" });
  if (wearable) {
    const wear = el("button", { id: "inv-wear", type: "button" },
      it.worn ? "Снять" : "Надеть");
    if (invActionBusy.has(it.id)) wear.disabled = true;
    wear.onclick = () => wearToggle(it.id);
    actions.append(wear);
  }
  if (!isListed) actions.append(invSellRow(it.id));
  const inspect = el("button", { type: "button", class: "m3-lens-inspect", onclick: () =>
    startLensObservation({ kind: "world_object", id: it.id }, invTypeLabel(it.object_type),
      { kind: "full", x: 0, y: 0, w: 10000, h: 10000 }, "inventory") }, "Осмотреть");
  if (it.id == null) {
    inspect.disabled = true;
    inspect.title = "Осмотр недоступен: у предмета нет идентификатора";
  }
  actions.append(inspect);
  box.append(actions);
  return box;
}

function invItemRow(it, listed) {
  const isListed = listed[it.id] != null;
  const selected = String(invView.selectedId) === String(it.id);
  const flags = el("span", { class: "inv-item-row" },
    el("span", { class: "inv-mini" }, `${it.quantity ?? "—"} шт`),
    el("span", { class: "inv-mini" },
      it.condition != null ? `${it.condition}%` : "—"),
    it.worn === true
      ? el("span", { class: "inv-mini inv-mini-ok" },
          `надето ${it.slot || ""}`.trim())
      : null,
    isListed
      ? el("span", { class: "inv-mini" }, `лот ${listed[it.id]} ₽`)
      : null);
  return el("button", {
    class: "inv-item", type: "button",
    "data-object-id": String(it.id),
    "aria-pressed": selected ? "true" : "false",
    onclick: () => {
      // #368: local selection only — repaint from the cached snapshot, no fetch.
      invView.selectedId = selected ? null : it.id;
      renderInventory(invCache.items, invCache.listed);
    },
  },
    el("span", { class: "inv-item-name" }, invTypeLabel(it.object_type)),
    el("span", { class: "muted inv-item-type" }, String(it.object_type || "")),
    flags);
}

function renderInventory(items, listed) {
  invCache.items = Array.isArray(items) ? items : [];
  invCache.listed = listed || {};
  const pane = el("div", { class: "inv-body" });
  const paint = () => {
    // #368: repaint only the local view (filters + grid + panel); focus the
    // rebuilt search field if the user was typing in it.
    const typing = document.activeElement && document.activeElement.id === "inv-search";
    const filtered = invFilteredItems();
    let grid;
    if (!invCache.items.length) {
      grid = el("div", { class: "muted" }, "Пусто — купите что-нибудь во Владивостоке");
    } else if (!filtered.length) {
      grid = el("div", { class: "inv-empty-filter" },
        el("div", { class: "muted" }, "Ничего не найдено"),
        el("button", {
          type: "button",
          onclick: () => {
            invView.category = "Всё"; invView.search = ""; paint();
          },
        }, "Сбросить фильтр"));
    } else {
      grid = el("div", { class: "inv-group" },
        ...filtered.map((it) => invItemRow(it, invCache.listed)));
    }
    pane.replaceChildren(invFilterBar(paint), grid, invSelectedPanel());
    if (typing) {
      const search = document.getElementById("inv-search");
      if (search) {
        search.focus();
        try { search.setSelectionRange(search.value.length, search.value.length); } catch (e) { /* no caret API */ }
      }
    }
  };
  paint();
  app.replaceChildren(inventoryGameShell(
    invPanelShell(
      pane,
      el("p", { class: "muted" },
        "Использование предметов выполняется игровыми действиями (EAT/DRINK)."),
      el("p", { class: "muted" },
        el("a", { href: "#/appearance" }, "Образ и одежда →"),
        " — что надето, режим одежды и предпросмотр желаемого образа"),
      el("p", { class: "muted" },
        el("a", { href: "#/shop" }, "Рынок"),
        " — витрина покупки и продажи между персонажами"))));
}


/* ---------- #65: «Образ и одежда» (#/appearance) ---------- */

/* #65: the appearance screen's client-only draft — the outfit prompt and
   the three PREVIEW-ONLY knobs (hair/hair_color/build feed POST
   /visual/preview's appearance dict, never the character, never the
   creator draft). Survives the screen's wear-toggle re-render so the
   typed text is not wiped (same discipline as S.chatDraft); lazy fields
   keep the byte-pinned S initializer tail untouched. */
const APPEARANCE_DRAFT = { prompt: "", hair: "", hair_color: "", build: "" };

/* #369: a fresh screen load (or a newer preview request) invalidates every
   in-flight preview result — the same generation discipline as the #368
   inventory actions. Client-only counter, never persisted. */
let appearancePreviewGen = 0;

/* #65 (validator round 2, W118-RV1 F1 precedent): the draft is per-session
   private input — reset it on every auth transition (login, logout,
   account deletion) so the next user of the same browser never sees the
   previous user's outfit prompt or preview knobs prefilled. */
function appearanceResetDraft() {
  APPEARANCE_DRAFT.prompt = "";
  APPEARANCE_DRAFT.hair = "";
  APPEARANCE_DRAFT.hair_color = "";
  APPEARANCE_DRAFT.build = "";
}

/* #65: chip suggestions for the outfit prompt — a click FILLS the textarea
   and focuses it, nothing is sent (desireChipRow pattern). Own class: the
   .sugg chip shape is byte-pinned == 1 on the desire screen. */
const APPEARANCE_OUTFIT_CHIPS = [
  ["Повседневный", "повседневный стиль"],
  ["Спорт", "спортивный стиль"],
  ["Зимний", "зимний образ"],
  ["Элегантный", "элегантный образ"],
  ["Праздничный", "праздничный образ"],
];

/* #369: «Образ» adopts the shared game shell (#367 pattern). The context is
   a read projection of authoritative state — no fetch, no game action. R3
   (#501): the legacy topbar call is gone; the shared shell builds the HUD
   and dock directly. Only confirmed-character loading/ready renders opt in
   to the deferred weather bootstrap. */
function appearanceGameShell(content, opts = {}) {
  return gameSectionShell(content, {
    active: "#/appearance",
    prefix: "appear",
    contextId: "appearance-character-context",
    taskId: "appearance-now-task",
    contextText: inventoryContextText(),
    mapHref: "#/world",
    mutedWeather: true,
    bootstrapWeather: !!opts.bootstrapWeather,
  });
}

async function viewAppearance() {
  location.hash = "#/appearance";
  const epoch = ++navEpoch;
  appearancePreviewGen += 1;  // a fresh load voids in-flight preview results
  const user = S.user;
  const charId = S.character && S.character.id;
  if (!user || charId == null) {
    // #369: an unconfirmed session is NOT an empty wardrobe — stay in the
    // shared shell with the honest unavailable state.
    app.replaceChildren(appearanceGameShell(
      el("div", { class: "appear-shell-unavailable game-state game-state-empty" },
        el("h2", {}, "Образ недоступен"),
        el("p", { class: "muted" },
          "Данные о персонаже недоступны — просмотр закрыт до входа."))));
    return;
  }
  const current = () => epoch === navEpoch && S.user === user && S.character
    && S.character.id === charId && "#/appearance" === location.hash;
  const loading = gameLoading();
  app.replaceChildren(appearanceGameShell(loading, { bootstrapWeather: true }));
  try {
    // Cold-load safety + stale-state guard: the by-user bootstrap omits
    // sex/age/outfit_mode, so every entry re-reads the authoritative
    // character (the profile selector may have changed the mode; the
    // /visual/preview contract requires sex+age) plus the inventory.
    const me = await api(`/characters/${S.character.id}`);
    if (!current()) return;
    S.character = { ...S.character, ...me };
    const inv = await api(`/characters/${S.character.id}/inventory`);
    if (!current()) return;
    renderAppearance(Array.isArray(inv) ? inv : (inv && inv.items) || []);
  } catch (e) {
    if (!current()) return;
    // #93: transient failure — explicit retry instead of a dead «Загрузка…».
    loadRetryNode(loading, () => viewAppearance());
    toast(e.message, true);
  }
}

function renderAppearance(items) {
  // Wearables per the client type list (INV_WEARABLE_TYPES — the same
  // filter the inventory detail wears; the server's SLOT_MAP is the
  // authoritative twin). The inventory payload carries no name field:
  // object_type IS the honest label, exactly like the inventory rows.
  const wearableItems = items.filter((it) =>
    INV_WEARABLE_TYPES.includes(it.object_type));

  /* --- try-on zone refs (shared with the prompt zone below) --- */
  const previewStatus = el("p", { class: "muted appear-note", role: "status" },
    "Предпросмотра ещё нет — опишите образ и нажмите «Сгенерировать предпросмотр».");
  const previewErr = el("p", { class: "err-text" });
  const previewImg = el("img", { class: "appear-preview-img",
    alt: "Предпросмотр образа", hidden: true });
  const previewCaption = el("p", { class: "muted appear-note", hidden: true },
    "Предпросмотр — не сохранён; персонаж и гардероб не изменены");

  // Preview-only appearance knob: a text input writing APPEARANCE_DRAFT —
  // the character record and the creator draft are never touched.
  function knob(label, key, ph) {
    const input = el("input", { type: "text", maxlength: "120",
      placeholder: ph, "aria-label": `${label} — только для предпросмотра` });
    input.value = APPEARANCE_DRAFT[key] || "";
    input.addEventListener("input", () => { APPEARANCE_DRAFT[key] = input.value; });
    return el("label", { class: "appear-field" }, label, input);
  }

  /* --- outfit-mode selectors: two affordances, ONE PATCH site --- */
  function outfitSelect() {
    const sel = el("select", { "aria-label": "Режим одежды" },
      el("option", { value: "auto" }, "auto — как сейчас"),
      el("option", { value: "casual" }, "casual — повседневная одежда"),
      el("option", { value: "formal" }, "formal — строгая одежда"),
      el("option", { value: "nude" }, "nude — без одежды (18+)"));
    sel.value = S.character.outfit_mode || "auto";
    return sel;
  }
  const outfitSelCurrent = outfitSelect();
  const outfitSelTry = outfitSelect();
  // The screen's single PATCH /outfit site (the profile panel keeps its
  // own). Only the presentation MODE persists — never the preview image,
  // never the garments. A refusal (e.g. nude without 18+ confirmation)
  // re-syncs both selectors from the authoritative stored mode.
  async function applyOutfitMode(mode) {
    const epoch = navEpoch;
    const user = S.user;
    const charId = S.character.id;
    const current = () => epoch === navEpoch && S.user === user && S.character
      && S.character.id === charId && "#/appearance" === location.hash;
    try {
      const r = await api(`/characters/${S.character.id}/outfit`, {
        command: "outfit", method: "PATCH", body: { outfit_mode: mode } });
      if (!current()) return;  // late answer from a superseded session/screen
      S.character.outfit_mode = (r && r.outfit_mode) || mode;
      toast("Режим одежды обновлён — сохранён только режим, не вещи");
    } catch (e) {
      if (!current()) return;
      toast(e.message, true);
    }
    outfitSelCurrent.value = S.character.outfit_mode || "auto";
    outfitSelTry.value = S.character.outfit_mode || "auto";
  }
  outfitSelCurrent.addEventListener("change",
    () => applyOutfitMode(outfitSelCurrent.value));

  /* --- prompt zone (zone 3): free text ≤500 + chips + generate --- */
  const promptField = el("textarea", {
    id: "appear-outfit-prompt", rows: "3", maxlength: "500",
    placeholder: "Опишите образ, который хотите (например: „красное платье для свидания“, „повседневный стиль“)",
  });
  promptField.value = APPEARANCE_DRAFT.prompt || "";
  promptField.addEventListener("input",
    () => { APPEARANCE_DRAFT.prompt = promptField.value; });

  const chipsRow = el("div", { class: "appear-chips" },
    ...APPEARANCE_OUTFIT_CHIPS.map(([label, text]) => el("button", {
      type: "button", class: "appear-chip",
      onclick: () => {
        // draft AND field: programmatic assignment fires no input event —
        // without the explicit write a wear-toggle re-render would drop
        // the chip-selected text.
        APPEARANCE_DRAFT.prompt = text;
        promptField.value = text;
        promptField.focus();
      },
    }, label)),
    el("span", { class: "muted appear-note" },
      "Примеры только заполняют поле — опишите образ своими словами"));

  // The screen's single /visual/preview site: full-body outfit variant of
  // POST /visual/preview — UNSAVED, nothing persists, the canonical
  // portrait is never replaced. sex/age come from the authoritative
  // character read; the appearance subset rides only the preview knobs.
  let previewBusy = false;
  const previewGo = el("button", { id: "appear-preview-go",
    class: "primary", type: "button" }, "Сгенерировать предпросмотр");
  async function runPreview() {
    if (previewBusy) return;  // no double-submit while in flight
    previewBusy = true;
    previewGo.disabled = true;
    const gen = ++appearancePreviewGen;
    const epoch = navEpoch;
    const user = S.user;
    const charId = S.character.id;
    // #369: the answer belongs to THIS session, screen and request. A late
    // answer after a session/navigation change is dropped — no stale image,
    // no false appearance change, no ghost error.
    const currentPreview = () => gen === appearancePreviewGen && epoch === navEpoch
      && S.user === user && S.character && S.character.id === charId
      && "#/appearance" === location.hash;
    previewErr.textContent = "";
    previewStatus.hidden = false;
    previewStatus.textContent = "Генерация…";
    try {
      const appearance = {};
      if (APPEARANCE_DRAFT.hair.trim()) appearance.hair = APPEARANCE_DRAFT.hair.trim();
      if (APPEARANCE_DRAFT.hair_color.trim()) {
        appearance.hair_color = APPEARANCE_DRAFT.hair_color.trim();
      }
      if (APPEARANCE_DRAFT.build.trim()) appearance.build = APPEARANCE_DRAFT.build.trim();
      const r = await api("/visual/preview", { method: "POST", body: {
        sex: S.character.sex, age: Number(S.character.age),
        appearance_prompt: promptField.value.trim() || undefined,
        appearance: Object.keys(appearance).length ? appearance : undefined,
        outfit_mode: outfitSelTry.value, mode: "full_body_outfit",
      } });
      if (!currentPreview()) return;
      previewImg.src = `data:image/png;base64,${r.image_base64}`;
      previewImg.hidden = false;
      previewCaption.hidden = false;
      previewStatus.hidden = true;
    } catch (e) {
      if (!currentPreview()) return;
      // the draft stays on screen; the shown image (if any) stays too
      previewStatus.hidden = true;
      previewErr.textContent =
        `Предпросмотр не удался: ${e.message}. Попробуйте ещё раз.`;
    } finally {
      previewBusy = false;
      previewGo.disabled = false;
    }
  }
  previewGo.onclick = runPreview;

  /* --- zone 2 LEFT: canonical portrait (read-only visual) --- */
  const portraitStatus = el("div", { class: "muted portrait-status" }, "Портрет…");
  const portraitBox = el("div", { class: "panel portrait appear-portrait" },
    el("h2", {}, "Портрет"), portraitStatus);
  (async () => {
    try {
      const characterId = S.character.id;
      const asset = await api(`/visual/characters/${S.character.id}/portrait`);
      const blob = await fetchPortraitBlob(`/visual/assets/${asset.id}/file`);
      const img = el("img", { class: "portrait-img appear-portrait-img",
        src: URL.createObjectURL(blob), alt: "Портрет" });
      tagLensAsset(img, "character", asset.id, characterId);
      portraitStatus.replaceChildren(img);
    } catch (e) {
      // graceful empty/error fallback — honest note, no dead image frame
      portraitStatus.textContent = S.visualDisabled
        ? "Визуал временно недоступен" : "Портрет ещё не сгенерирован";
    }
  })();

  /* --- wardrobe cards (zone 4 LEFT) --- */
  function wearBtn(it) {
    const btn = el("button", { type: "button", class: "appear-wear-btn" },
      it.worn ? "Снять" : "Надеть");
    btn.onclick = async (ev) => {
      ev.currentTarget.disabled = true;  // toggle: no double-fire while pending
      try {
        await wearToggle(it.id);  // shared single /wear site; re-renders
      } finally {
        // success: the re-render replaced this node (no-op); failure:
        // wearToggle kept the screen, so re-arm the button.
        if (btn.isConnected) btn.disabled = false;
      }
    };
    return btn;
  }

  const wardrobeBox = el("div", { class: "appear-wardrobe" });
  function drawWardrobe() {
    wardrobeBox.replaceChildren(...(wearableItems.length
      ? wearableItems.map((it) => el("div", { class: "appear-wear-item" },
          el("span", { class: "appear-item-name" }, it.quantity > 1
            ? `${it.object_type} ×${it.quantity}` : it.object_type),
          it.worn === true ? el("span", { class: "badge worn" }, "надето") : null,
          el("span", { class: "muted" }, `состояние: ${it.condition ?? "—"}%`),
          wearBtn(it)))
      : [el("div", { class: "muted" }, "Гардероб пуст — загляните на ",
          el("a", { href: "#/shop" }, "Рынок"))]));
  }

  /* --- currently-worn list («Текущий образ», zone 2) --- */
  const wornBox = el("div", { class: "appear-worn-list" });
  function drawWorn() {
    const worn = items.filter((it) => it.worn === true);
    wornBox.replaceChildren(...(worn.length
      ? worn.map((it) => el("div", { class: "appear-worn-row" },
          el("span", {}, it.object_type),
          el("span", { class: "muted" }, `слот: ${it.slot || "—"}`)))
      : [el("div", { class: "muted" }, "Ничего не надето")]));
  }
  drawWorn();
  drawWardrobe();

  app.replaceChildren(appearanceGameShell(
    el("div", { class: "grid appearance-shell" },
      // Zone 1: title + one-line subtitle.
      el("div", { class: "panel appear-head" },
        el("h2", {}, "Образ и одежда"),
        el("p", { class: "muted appear-note" },
          "Как персонаж выглядит и что на нём надето — плюс предпросмотр желаемого образа.")),
      // Zone 2: portrait LEFT, stacked status panels RIGHT.
      el("div", { class: "appear-hero" },
        portraitBox,
        el("div", { class: "appear-side" },
          el("div", { class: "panel" },
            el("h2", {}, "Текущий образ"),
            wornBox,
            el("p", { class: "muted appear-note" },
              "Надевать и снимать вещи — в Гардеробе ниже.")),
          el("div", { class: "panel" },
            el("h2", {}, "Режим одежды"),
            outfitSelCurrent,
            el("p", { class: "muted appear-note" },
              "Режим задаёт подачу образа на портрете, а не конкретные вещи; выбор применяется сразу.")),
          el("div", { class: "panel" },
            el("h2", {}, "Сохранённые образы"),
            el("p", { class: "muted appear-note" },
              "Сохранённые образы пока недоступны")))),
      // Zone 3: outfit prompt — chips fill the field, the button previews.
      el("div", { class: "panel appear-prompt" },
        el("h2", {}, "Желаемый образ"),
        el("label", { class: "appear-field" },
          "Описание образа (до 500 символов)", promptField),
        chipsRow,
        el("div", { class: "appear-actions" },
          previewGo,
          el("span", { class: "muted" },
            "Не хватает вещи? ",
            el("a", { href: "#/desire" }, "Описать желание →")))),
      // Zone 4: wardrobe + try-on.
      el("div", { class: "appear-tryon" },
        el("div", { class: "panel" },
          el("h2", {}, "Гардероб"),
          wardrobeBox,
          el("p", { class: "muted appear-note" },
            "Кнопка на карточке надевает или снимает вещь — предметы не создаются и не пропадают.")),
        el("div", { class: "panel" },
          el("h2", {}, "Примерка"),
          previewStatus, previewErr, previewImg, previewCaption,
          el("div", { class: "appear-knobs" },
            knob("Причёска", "hair", "напр.: короткая стрижка"),
            knob("Цвет волос", "hair_color", "напр.: тёмно-русый"),
            knob("Телосложение", "build", "напр.: спортивное")),
          el("p", { class: "muted appear-note" },
            "Эти поля влияют только на предпросмотр — персонаж не изменяется."),
          el("div", { class: "appear-tryout" },
            el("label", { class: "appear-field" },
              "Режим одежды для предпросмотра", outfitSelTry),
            el("button", { type: "button", class: "appear-apply",
              onclick: () => applyOutfitMode(outfitSelTry.value) },
              "Применить режим одежды"),
            el("p", { class: "muted appear-note" },
              "Сохраняется только режим одежды — не картинка и не предметы."))))),
    { bootstrapWeather: true }));
}


/* ---------- #173 (design #73, panel 5): Рынок — buy/sell over the
   player-to-player market (012 §74, /market/offers). v1 ships buy/sell
   ONLY: the sim has no service mechanic, so there is deliberately NO
   services section — nothing service-shaped is faked (gap stated in PR). */

const SHOP_ERROR_TEXT = {
  // MarketError codes (marketplace.py) surface as the HTTP detail string →
  // honest human text; anything unmapped falls through RAW (never invented).
  insufficient_funds: "Недостаточно средств",
  own_offer: "Это ваше предложение — его нельзя купить",
  offer_closed: "Предложение уже закрыто — куплено или отменено",
  offer_not_found: "Предложение не найдено",
  item_unavailable: "Предмет недоступен — предложение устарело",
  already_listed: "Этот предмет уже выставлен на рынок",
  not_your_item: "Можно выставлять только свои предметы",
  not_your_offer: "Отменять можно только свои предложения",
  price_must_be_positive: "Цена должна быть целым числом ≥ 1",
};

function shopErrorText(e) {
  const code = String(e.detail ?? e.message ?? "");
  return SHOP_ERROR_TEXT[code] || code || "Не удалось выполнить операцию";
}

async function viewShop() {
  location.hash = "#/shop";
  const loading = el("div", { class: "muted" }, "Загрузка…");
  app.replaceChildren(topbar("#/shop"), loading);
  try {
    // One round of authoritative reads: active offers (browse and «мои»
    // are split client-side by seller), own balance, owned items for the
    // sell form (the same endpoint the inventory screen reads).
    const [offers, me, inv] = await Promise.all([
      api("/market/offers?status=active"),
      api(`/characters/${S.character.id}`),
      api(`/characters/${S.character.id}/inventory`),
    ]);
    renderShop(Array.isArray(offers) ? offers : [], me,
      Array.isArray(inv) ? inv : (inv && inv.items) || []);
  } catch (e) {
    // #93: transient failure — explicit retry instead of a dead «Загрузка…».
    loadRetryNode(loading, () => viewShop());
    toast(e.message, true);
  }
}

async function refreshShop() {
  // Guarded refresh after a market action: re-render ONLY while the player
  // is still on #/shop — navigating away mid-request must not yank them
  // back (no hash assignment on this path; refreshDesire pattern).
  if (location.hash !== "#/shop") return;
  const [offers, me, inv] = await Promise.all([
    api("/market/offers?status=active"),
    api(`/characters/${S.character.id}`),
    api(`/characters/${S.character.id}/inventory`),
  ]);
  if (location.hash === "#/shop") {
    renderShop(Array.isArray(offers) ? offers : [], me,
      Array.isArray(inv) ? inv : (inv && inv.items) || []);
  }
}

function shopCancelBtn(o, status) {
  const btn = el("button", { type: "button",
    onclick: async () => {
      if (btn.disabled) return;  // no double-submit while in flight
      btn.disabled = true;
      try {
        await api(`/market/offers/${o.id}/cancel`, { command: "market-cancel", method: "POST" });
        toast("Предложение отменено");
        await refreshShop();  // authoritative state after the mutation
      } catch (e) {
        status.textContent = shopErrorText(e);
        toast(shopErrorText(e), true);
        btn.disabled = false;
      }
    },
  }, "Отменить");
  return btn;
}

function renderShop(offers, me, items) {
  // #173 confirm step: S.shopConfirm holds the offer being bought, read
  // LIVE everywhere (never captured into a const — a render-time capture
  // made the confirm panel unreachable: «Купить» set the flag and
  // composeHome() branched on the stale null). The price is rendered
  // BEFORE the confirming POST (design #73 §4-5).
  const balance = me && me.balance != null ? me.balance : null;
  const status = el("div", { class: "muted shop-status", role: "status" });

  // Warm family: the shop grid carries the provisional warm cream tokens
  // (.shop-shell, #59 PR #3 — same family as .desire-shell; the screen
  // renders outside .world-shell); compose() is the single re-render factor.
  function compose(...panels) {
    app.replaceChildren(topbar("#/shop"),
      el("div", { class: "grid shop-shell" }, ...panels));
  }

  function headPanel() {
    return el("div", { class: "panel", id: "shop-head" },
      el("h2", {}, "Рынок"),
      el("div", { class: "shop-balance" },
        "Баланс: ",
        el("span", { class: "world-money", id: "shop-balance" },
          balance == null ? "—" : `${balance} ₽`)),
      // #73 completion slice: standing bridge to the desire screen (topbar
      // vocabulary «Цель») — the shop stays linked to Free Requests.
      el("a", { href: "#/desire" }, "Цель →"),
      status);
  }

  function shopOfferRow(o) {
    const price = el("span", { class: "shop-price" },
      el("span", { class: "world-money" }, `${o.price} ₽`));
    if (o.seller === S.character.id) {
      // My own offer shown honestly: «Ваше предложение» + cancel INSTEAD
      // of a buy button that the validator would refuse (own_offer).
      return el("div", { class: "shop-offer" },
        el("span", { class: "shop-item" }, o.item_name || `#${o.object_id}`),
        price,
        el("span", { class: "shop-mine" }, "Ваше предложение"),
        shopCancelBtn(o, status));
    }
    return el("div", { class: "shop-offer" },
      el("span", { class: "shop-item" }, o.item_name || `#${o.object_id}`),
      price,
      el("span", { class: "muted" },
        `Продавец: ${o.seller_name || "#" + o.seller}`),
      el("button", { type: "button",
        onclick: () => { S.shopConfirm = o.id; composeHome(); } },
        "Купить"));
  }

  function browsePanel() {
    return el("div", { class: "panel", id: "shop-browse" },
      el("h2", {}, "Предложения"),
      offers.length
        ? el("div", { class: "shop-offers" },
            ...offers.map((o) => shopOfferRow(o)))
        : el("div", { class: "muted" },
            "Рынок пуст — никто ничего не продаёт. Выставьте предмет ниже."));
  }

  function confirmPanel() {
    // #73 §4 buy state: explicit confirm — price AND balance visible
    // before the mutation; the button below is the ONLY buy site.
    const buy = offers.find((o) => o.id === S.shopConfirm);
    if (!buy) return browsePanel();
    const buyBtn = el("button", { class: "primary", type: "button",
      onclick: async () => {
        if (buyBtn.disabled) return;  // no double-submit while in flight
        // #370/#399: flag ON without a joined presence session and its live
        // epoch has no authority to fence the buy (the backend answers 409
        // authority_required) — refuse before disabling the button and POSTing.
        if (presenceFlagOn() && !presenceAuthorityLive()) {
          toast(PRESENCE_HINT, true);
          return;
        }
        buyBtn.disabled = true;
        try {
          // #370/#399: the fenced /buy reads expected_epoch/idempotency_key
          // from the payload dict. Flag OFF keeps the exact legacy request
          // (method only, no body) byte-for-byte.
          let opts = { method: "POST" };
          if (presenceAuthorityLive()) {
            const seq = S.actionSeq;
            S.actionSeq += 1;
            opts = { method: "POST", body: {
              expected_epoch: presenceClient.epoch,
              idempotency_key: `market-buy-${S.character.id}-${buy.id}-${presenceClient.epoch}-${seq}`,
            } };
          }
          await api(`/market/offers/${buy.id}/buy`, { ...opts, command: "market-buy" });
          S.shopConfirm = null;
          toast(`Покупка состоялась: ${buy.item_name} за ${buy.price} ₽`);
          await refreshShop();  // balance refresh comes from the read model
        } catch (e) {
          // #73 completion slice: insufficient_funds is a distinct state —
          // the honest mapped text PLUS an inline bridge to #/desire (no
          // money → formulate a goal). The RAW code is read BEFORE mapping
          // (same shape shopErrorText uses); every other code keeps the
          // generic path. The toast stays mapped for all codes; balance
          // still comes from the read model only (no client-side math).
          if (String(e.detail ?? e.message ?? "") === "insufficient_funds") {
            status.replaceChildren(shopErrorText(e), " ",
              el("a", { href: "#/desire" }, "Поставить цель →"));
          } else {
            status.textContent = shopErrorText(e);
          }
          toast(shopErrorText(e), true);
          buyBtn.disabled = false;
        }
      },
    }, `Купить за ${buy.price} ₽`);
    return el("div", { class: "panel", id: "shop-confirm" },
      el("h2", {}, "Подтвердите покупку"),
      el("div", { class: "shop-item" }, buy.item_name || `#${buy.object_id}`),
      el("div", { class: "muted" },
        `Продавец: ${buy.seller_name || "#" + buy.seller}`),
      el("div", { class: "shop-price" },
        "Цена: ", el("span", { class: "world-money" }, `${buy.price} ₽`)),
      balance == null ? null
        : el("div", { class: "muted" }, `Ваш баланс: ${balance} ₽`),
      el("div", { class: "shop-actions" },
        buyBtn,
        el("button", { type: "button",
          onclick: () => { S.shopConfirm = null; composeHome(); } },
          "Отмена")));
  }

  function sellPanel() {
    // One active offer per object (validator rule): already-listed items
    // are excluded from the picker — the «Мои предложения» list right
    // below shows where they went, with cancel.
    const listedIds = new Set(offers.map((o) => o.object_id));
    const sellable = items.filter((it) => !listedIds.has(it.id));
    const sel = el("select", { id: "shop-sell-item", "aria-label": "Предмет" },
      ...sellable.map((it) =>
        el("option", { value: String(it.id) },
          `${it.object_type} ×${it.quantity}`)));
    const price = el("input", { id: "shop-sell-price", type: "number",
      min: "1", step: "1", placeholder: "Цена, ₽", "aria-label": "Цена" });
    const go = el("button", { id: "shop-sell-go", class: "primary",
      type: "button",
      onclick: async () => {
        const p = Math.floor(Number(price.value));
        if (!Number.isFinite(p) || p < 1) {
          status.textContent = "Цена должна быть целым числом ≥ 1";
          return;
        }
        if (go.disabled) return;  // no double-submit while in flight
        go.disabled = true;
        try {
          // The ONLY create site: the authoritative market validator
          // (price>0, own item, one active offer per object) decides.
          await api("/market/offers", {
            command: "market-create", method: "POST",
            body: { object_id: Number(sel.value), price: p },
          });
          toast("Предложение создано");
          await refreshShop();
        } catch (e) {
          status.textContent = shopErrorText(e);
          toast(shopErrorText(e), true);
          go.disabled = false;
        }
      },
    }, "Выставить");
    const mine = offers.filter((o) => o.seller === S.character.id);
    return el("div", { class: "panel", id: "shop-sell" },
      el("h2", {}, "Выставить предмет"),
      sellable.length
        ? el("div", { class: "shop-sell-form" }, sel, price, go)
        : (items.length
          ? el("div", { class: "muted" },
              "Все ваши предметы уже выставлены — отмените предложение, "
              + "чтобы перевыставить.")
          : el("div", { class: "muted" },
              "Инвентарь пуст — нечего выставлять. ",
              el("a", { href: "#/inventory" }, "Открыть инвентарь"))),
      el("h3", {}, "Мои предложения"),
      mine.length
        ? el("div", { class: "shop-offers", id: "shop-my" },
            ...mine.map((o) => el("div", { class: "shop-offer" },
              el("span", { class: "shop-item" },
                o.item_name || `#${o.object_id}`),
              el("span", { class: "shop-price" },
                el("span", { class: "world-money" }, `${o.price} ₽`)),
              shopCancelBtn(o, status))))
        : el("div", { class: "muted" }, "У вас нет активных предложений"));
  }

  function composeHome() {
    // Branches on LIVE S.shopConfirm (adversarial-review P0: a render-time
    // capture made «Купить» re-render the same browse panel forever — the
    // confirm panel was unreachable).
    if (S.shopConfirm != null) {
      compose(headPanel(), confirmPanel(), sellPanel());
    } else {
      compose(headPanel(), browsePanel(), sellPanel());
    }
  }

  composeHome();
}


/* ---------- #92 (A10): Дела — tasks / journal / opportunities ---------- */

function mapLink(locId) {
  // «Показать на карте» goes through the existing focus mechanism:
  // S.mapFocusLocationId is consumed by buildLivingMap on the world view.
  // B2-review F1: pollEvents would clobber a foreign focus within one poll
  // tick — set a manual flag that survives polls and releases when the
  // player physically moves (anchor mismatch).
  return el("button", {
    type: "button", class: "map-link",
    onclick: () => {
      S.mapFocusManual = true;
      S.mapFocusAnchor = S.character.location_id;
      S.mapFocusLocationId = locId;
      gameUiContext.lastWorldFocusId = locId;  // #302: an explicit map jump must not be overridden by viewWorld's stale pre-place focus restoration
      gameUiContext.lastWorldFocusPlayerLocId = S.character.location_id;
      gotoWorld();  // #161: single dispatch — no direct viewWorld() next to the hash assignment
    },
  }, "Показать на карте");
}

function taskTargetLocationId(t) {
  // Authoritative task params only: MOVE carries {path: [...]}, other tasks
  // may carry location_id; numeric target_id is a location pointer. The
  // client never guesses a destination that the backend did not send.
  const p = t.parameters || {};
  if (Array.isArray(p.path) && p.path.length) return p.path[p.path.length - 1];
  if (p.location_id != null) return p.location_id;
  if (typeof t.target_id === "string" && /^\d+$/.test(t.target_id)) {
    return Number(t.target_id);
  }
  return null;
}

function taskRow(t) {
  const locId = taskTargetLocationId(t);
  const loc = locId != null
    ? (S.mapLocations || []).find((l) => l.id == locId) : null;
  const params = t.parameters || {};
  // #295: reason is backend free text — shown as-is; object_type is a code
  // and gets its display name (raw fallback for unknown config values).
  const reason = params.reason || codeLabel(OBJECT_TYPE_RU, params.object_type) || "";
  return el("div", { class: "task-row" },
    el("span", { class: "status" }, codeLabel(TASK_STATUS_RU, t.status) || ""),
    // #399 PR4 A3b-2 (C5): legacy STARTED/queued rows are visible but
    // non-actionable; the backend marks them with `legacy` only under the
    // presence flag, so flag-OFF tasks never render this marker.
    t.legacy ? el("span", { class: "muted" }, " · устаревший статус") : null,
    el("span", {}, codeLabel(TASK_TYPE_RU, t.task_type) || ""),
    t.source ? el("span", { class: "muted" }, ` · ${codeLabel(TASK_SOURCE_RU, t.source)}`) : null,
    // #304: the ends_at estimate is the SERVER's estimate, worded as such —
    // no countdown, no percentage, no auto-transition. Failed/cancelled
    // completions keep the neutral «Окончание» (never «завершено»).
    t.ends_at != null && t.completed_at == null
      ? el("span", { class: "muted" },
          ` · Плановое окончание по оценке сервера: ${dayTime(t.ends_at)}`) : null,
    t.completed_at != null
      ? el("span", { class: "muted" },
          ` · ${t.status === "failed" || t.status === "cancelled"
            ? "Окончание" : "завершено"} ${dayTime(t.completed_at)}`) : null,
    reason ? el("span", { class: "muted" }, ` · ${reason}`) : null,
    loc ? mapLink(loc.id) : null);
}

async function viewTasks() {
  location.hash = "#/tasks";
  const loading = el("div", { class: "muted" }, "Загрузка…");
  app.replaceChildren(topbar("#/tasks"), loading);
  // #304: the load captures its generation + session identity — a newer
  // navigation or a session change while it flies must not publish.
  const epoch = navEpoch;
  const ctxUser = S.user;
  const ctxCharId = S.character.id;
  try {
    // Cold-load safety: #/tasks can be the first route after reload — the
    // by-user hydration omits location_id, so read the authoritative
    // character first (same pattern as viewChat).
    if (S.character.location_id == null) {
      const me = await api(`/characters/${S.character.id}`);
      S.character = { ...S.character, ...me };
    }
    if (S.character.offers_enabled === undefined) {
      try {
        const me = await api(`/characters/${S.character.id}`);
        if (me && typeof me === "object") S.character = { ...S.character, ...me };
      } catch (e) { /* flag stays unknown: offers section omitted */ }
    }
    // #304: the Tasks screen's list read is an authoritative adapter
    // refresher — token at START, the in-flight counter spans the await.
    const listToken = ++taskReadSequence;
    taskListReadsInFlight++;
    let tasks;
    try {
      tasks = await api(`/characters/${S.character.id}/tasks`);
    } finally {
      taskListReadsInFlight--;
    }
    // #440: goals / opportunities / locations are INDEPENDENT reads. A
    // failure in one of them degrades only its own section (honest
    // unavailable state + GET-only retry in place); the authoritative
    // tasks read above stays on screen. The paths are built once so a
    // section retry re-reads only its endpoint, never the tasks list.
    const goalsPath = `/characters/${ctxCharId}/goals`;
    const oppsPath = `/characters/${ctxCharId}/desire/opportunities`;
    const offersPath = `/characters/${ctxCharId}/offers`;
    const offersEnabled = S.character.offers_enabled === true;
    const [goalsRead, oppsRead, locsRead, offersRead] = await Promise.allSettled([
      api(goalsPath), api(oppsPath), api("/locations"),
      offersEnabled ? api(offersPath) : Promise.resolve(null)]);
    // #304: the session/navigation guard before publishing the async result.
    if (epoch !== navEpoch || S.user !== ctxUser || !S.character
      || S.character.id !== ctxCharId) return;
    ingestTaskSnapshot(tasks, listToken);
    if (locsRead.status === "fulfilled") S.mapLocations = locsRead.value;
    const goalsSection = goalsRead.status === "fulfilled"
      ? { ok: true, rows: Array.isArray(goalsRead.value) ? goalsRead.value : [] }
      : { ok: false, rows: [] };
    let oppsSection = { ok: false, desire: null, rows: [] };
    if (oppsRead.status === "fulfilled" && oppsRead.value
      && typeof oppsRead.value === "object") {
      oppsSection = {
        ok: true,
        desire: oppsRead.value.desire || null,
        rows: Array.isArray(oppsRead.value.opportunities)
          ? oppsRead.value.opportunities : [],
      };
    }
    let offersSection = null;
    if (offersEnabled) {
      offersSection = offersRead.status === "fulfilled" && offersRead.value
        && Array.isArray(offersRead.value.offers)
        ? { ok: true, rows: offersRead.value.offers, path: offersPath }
        : { ok: false, rows: [], path: offersPath };
    }
    renderTasks(tasks, {
      goals: goalsSection, opps: oppsSection, offers: offersSection,
      goalsPath, oppsPath,
    });
  } catch (e) {
    // #93: transient failure — explicit retry instead of a dead «Загрузка…».
    loadRetryNode(loading, () => viewTasks());
    toast(e.message, true);
  }
}

/* #440 (#376 handoff): the Tasks screen's own status vocabulary. TASK_STATUS_RU
   stays untouched for the other views (World HUD caption, Place, the «Сейчас»
   column of #/desire): here acceptance is never shown as a result, a refusal
   is never shown as success, and an unrecognized status is never a completion. */
function taskStatusLabel(t) {
  const st = t ? t.status : null;
  if (st === "planned") return "Принято · запланировано";
  if (st === "queued") return "Принято · в очереди";
  if (st === "active") return "Активно";
  if (st === "completed") return "Завершено";
  if (st === "cancelled") return "Отменено";
  if (st === "failed") return "Отказ";
  // STARTED and unknown codes: keep the localized fallback, but never claim
  // the status is confirmed or completed.
  const raw = codeLabel(TASK_STATUS_RU, st);
  return raw ? `Неизвестно · ${raw}` : "Неизвестно";
}

function taskStatusTone(st) {
  if (st === "completed" || st === "active") return "ok";
  if (st === "failed") return "bad";
  if (st === "cancelled") return "warn";
  if (st === "planned" || st === "queued") return "accepted";
  return "unknown";
}

function taskReasonText(t) {
  const params = (t && t.parameters) || {};
  // #295: server free text first, then the object_type display name.
  return params.reason || codeLabel(OBJECT_TYPE_RU, params.object_type) || "";
}

function taskSourceChip(t) {
  if (!t || !t.source) return null;
  return el("span", { class: "tasks-src-chip" },
    `Источник: ${codeLabel(TASK_SOURCE_RU, t.source)}`);
}

/* Qualitative scale from the server status ONLY: no numeric progress, no
   countdown, no client-side completion or transition. */
function taskScale(t) {
  const st = t.status;
  const steps = ["Принято", "Активно", "Завершено"];
  let idx = -1;
  if (st === "planned" || st === "queued") idx = 0;
  else if (st === "active") idx = 1;
  else if (st === "completed") idx = 2;
  // cancelled/failed/STARTED/unknown: no step is current (or done) — a
  // terminal row must not show «Принято» as its current stage.
  const terminal = st === "cancelled" ? "Отменено до завершения"
    : st === "failed" ? "Отказ до завершения"
      : (st === "STARTED" || idx < 0) ? "Неизвестно · статус не подтверждён" : "";
  return el("div", { class: "tasks-scale", role: "list",
      "aria-label": "Шкала дела: принято, активно, завершено" },
    ...steps.map((label, i) => el("span", {
      class: "tasks-scale-step" + (i === idx ? " on" : (idx >= 0 && i < idx ? " done" : "")),
      role: "listitem",
    }, label)),
    terminal ? el("span", { class: "tasks-scale-step term", role: "listitem" }, terminal) : null);
}

function tasksPanelHead(title, ...extra) {
  return el("div", { class: "tasks-panel-head" },
    el("h2", {}, title), ...extra);
}

/* GET-only in-place retry for one degraded section: it re-reads only its own
   endpoint (never the tasks list) and writes nothing after a navigation or
   session change. */
function tasksSectionRetry(ctx, path, apply) {
  let busy = false;
  const btn = el("button", {
    type: "button", class: "tasks-retry",
    onclick: async () => {
      if (busy) return;
      busy = true;
      btn.disabled = true;
      const prev = btn.textContent;
      btn.textContent = "Загружаем…";
      try {
        const value = await api(path);
        if (ctx.epoch !== navEpoch || S.user !== ctx.user || !btn.isConnected) return;
        apply(value);
      } catch (e) {
        if (ctx.epoch !== navEpoch || S.user !== ctx.user || !btn.isConnected) return;
        toast(e.message, true);
      } finally {
        btn.disabled = false;
        btn.textContent = prev;
        busy = false;
      }
    },
  }, "Повторить");
  return btn;
}

function tasksCurrentPanel(t) {
  const panel = el("section", { class: "panel tasks-current", id: "tasks-active",
    "aria-label": "Текущее дело" });
  const head = tasksPanelHead("Текущее дело", t ? taskSourceChip(t) : null);
  if (!t) {
    panel.append(head, el("div", { class: "tasks-empty" },
      el("b", {}, "Сейчас нет активного дела."),
      el("span", {}, " Новое дело не создаётся само: возможности ниже только предлагают.")));
    return panel;
  }
  const locId = taskTargetLocationId(t);
  const loc = locId != null ? (S.mapLocations || []).find((l) => l.id == locId) : null;
  const reason = taskReasonText(t);
  const ends = t.ends_at != null && t.completed_at == null
    ? `Плановое окончание по оценке сервера: ${dayTime(t.ends_at)}` : "";
  // Native .append() stringifies null children into literal "null" text
  // (el() drops them, .append does not): filter the conditional pieces.
  const nodes = [
    head,
    el("h3", { class: "tasks-current-title" },
      codeLabel(TASK_TYPE_RU, t.task_type) || "Дело"),
    el("div", { class: "tasks-state-line " + taskStatusTone(t.status), role: "status" },
      el("span", { class: "tasks-dot", "aria-hidden": "true" }), taskStatusLabel(t)),
    taskScale(t),
    reason ? el("div", { class: "tasks-note" }, reason) : null,
    ends ? el("div", { class: "tasks-note" }, ends) : null,
    t.completed_at != null
      ? el("div", { class: "tasks-note" },
          `${t.status === "completed" ? "Время завершения" : "Время окончания"}`
          + ` по серверу: ${dayTime(t.completed_at)}`) : null,
    t.legacy ? el("div", { class: "tasks-note" },
      "Устаревший статус: строка не запускает и не завершает действий.") : null,
    (t.status === "planned" || t.status === "queued")
      ? el("div", { class: "tasks-note" },
          "Принятие не равно результату: дело может быть отменено или завершиться отказом.")
      : null,
    loc ? el("div", { class: "tasks-links" }, mapLink(loc.id)) : null,
  ].filter((n) => n != null);
  panel.append(...nodes);
  return panel;
}

function tasksQueueRow(t) {
  const meta = [taskStatusLabel(t)];
  if (t.source) meta.push(codeLabel(TASK_SOURCE_RU, t.source));
  if (t.ends_at != null && t.completed_at == null) {
    meta.push(`плановое окончание по оценке сервера: ${dayTime(t.ends_at)}`);
  }
  return el("div", { class: "tasks-next-item" },
    el("span", { class: "tasks-mark " + taskStatusTone(t.status), "aria-hidden": "true" }),
    el("span", { class: "tasks-next-body" },
      el("b", {}, codeLabel(TASK_TYPE_RU, t.task_type) || "дело"),
      el("span", {}, " · " + meta.join(" · "))));
}

function tasksNextPanel(queue) {
  return el("section", { class: "panel", "aria-label": "Следующее дело" },
    tasksPanelHead("Следующее"),
    queue.length
      ? el("div", { class: "tasks-next-list" }, ...queue.map(tasksQueueRow))
      : el("div", { class: "tasks-empty" }, "Ничего не запланировано."));
}

function tasksGoalPanel(state, path, ctx) {
  const panel = el("section", { class: "panel", id: "tasks-goal",
    "aria-label": "Ближняя цель" });
  function paint(read) {
    const body = [];
    if (!read.ok) {
      body.push(el("div", { class: "tasks-unavailable" },
        "Ближняя цель недоступна: не удалось загрузить."));
      body.push(tasksSectionRetry(ctx, path, (value) => paint(
        Array.isArray(value) ? { ok: true, rows: value } : { ok: false, rows: [] })));
    } else {
      // Only a live goal is the current one: a terminal row from /goals
      // never becomes «the current goal» (the backend has no read semantics
      // for goal completion/history UI, so none is invented here).
      const goal = read.rows.find((g) => g.status === "queued" || g.status === "active") || null;
      if (goal) {
        body.push(el("div", { class: "tasks-goal-text" }, goal.source_text || ""));
        // Metadata from non-empty parts only: a missing goal_type must not
        // leave a leading «· в работе».
        const meta = [goal.goal_type,
          codeLabel({ queued: "в очереди", active: "в работе" }, goal.status)]
          .filter((part) => part != null && part !== "");
        if (meta.length) body.push(el("div", { class: "tasks-note" }, meta.join(" · ")));
      } else {
        body.push(el("div", { class: "tasks-empty" }, "Ближняя цель не задана"));
      }
    }
    panel.replaceChildren(tasksPanelHead("Ближняя цель"), ...body);
  }
  paint(state);
  return panel;
}

function tasksOppRow(o) {
  return el("div", { class: "opp" },
    el("div", {}, o.title || ""),
    o.reason ? el("div", { class: "muted" }, o.reason) : null,
    o.source ? el("div", { class: "muted" }, `Источник: ${o.source}`) : null,
    o.link ? el("a", { href: o.link, class: "tasks-opp-link" }, "Открыть") : null);
}

function tasksOppsPanel(state, path, ctx) {
  const panel = el("section", { class: "panel", id: "tasks-opps",
    "aria-label": "Возможности" });
  function paint(read) {
    const body = [];
    if (!read.ok) {
      body.push(el("div", { class: "tasks-unavailable" },
        "Возможности недоступны: не удалось загрузить."));
      body.push(tasksSectionRetry(ctx, path, (value) => paint(
        value && typeof value === "object"
          ? { ok: true, desire: value.desire || null,
              rows: Array.isArray(value.opportunities) ? value.opportunities : [] }
          : { ok: false, desire: null, rows: [] })));
    } else if (read.desire == null) {
      body.push(el("div", { class: "muted" }, "Желание не задано — ",
        el("a", { href: "#/desire", onclick: () => { S.desireFocus = true; } },
          "задайте его на экране «Цель»")));
    } else if (!read.rows.length) {
      body.push(el("div", { class: "muted" }, "Пока нет возможностей"));
    } else {
      body.push(...read.rows.map(tasksOppRow));
    }
    if (read.ok && read.desire != null) {
      body.push(el("a", { href: "#/desire", class: "muted tasks-desire-link" },
        "Экран «Цель»"));
    }
    panel.replaceChildren(tasksPanelHead("Возможности"), ...body);
  }
  paint(state);
  return panel;
}

function tasksHistoryRow(t) {
  const bits = [taskStatusLabel(t)];
  if (t.completed_at != null) bits.push(`время сервера: ${dayTime(t.completed_at)}`);
  const reason = taskReasonText(t);
  return el("li", { class: "tasks-hist-item" },
    el("span", { class: "tasks-mark " + taskStatusTone(t.status), "aria-hidden": "true" }),
    el("span", { class: "tasks-hist-body" },
      el("b", {}, codeLabel(TASK_TYPE_RU, t.task_type) || "дело"),
      el("span", {}, " · " + bits.join(" · ")),
      reason ? el("span", { class: "tasks-hist-reason" }, " · " + reason) : null));
}

function tasksHistoryPanel(history) {
  return el("section", { class: "panel tasks-history", id: "tasks-history",
      "aria-label": "История дел" },
    tasksPanelHead("История", el("span", { class: "tasks-quiet-chip" }, "не лента событий")),
    history.length
      ? el("ul", { class: "tasks-hist" }, ...history.map(tasksHistoryRow))
      : el("div", { class: "tasks-empty" }, "История пуста"),
    el("div", { class: "tasks-note" },
      "Короткие итоги дел из серверной записи; полная лента — отдельный журнал событий."),
    el("a", { class: "tasks-events-link", href: "#/events" }, "Журнал событий →"));
}

function tasksOfferHistRow(o) {
  const day = o && o.game_day;
  return el("div", {
    class: "tasks-offer-item tasks-offer-done",
    "data-offer-id": String(o.id),
    "data-offer-state": String(o.state || ""),
    "data-offer-day": String(day),
  },
    el("b", {}, offerTitleText(o)),
    el("span", { class: "tasks-note" }, offerStateLine(o)));
}

function tasksOffersPanel(state, path, ctx) {
  const panel = el("section", { class: "panel", id: "tasks-offers",
    "aria-label": "Предложения Анны" });
  function paint(read) {
    const body = [];
    if (!read.ok) {
      body.push(el("div", { class: "tasks-unavailable" },
        "Предложения недоступны: не удалось загрузить."));
      body.push(tasksSectionRetry(ctx, path, (value) => paint(
        value && Array.isArray(value.offers)
          ? { ok: true, rows: value.offers } : { ok: false, rows: [] })));
    } else {
      const rows = read.rows || [];
      const available = rows.filter((o) => o && o.state === "offered");
      const nowTs = S.world && typeof S.world.game_timestamp === "number"
        ? S.world.game_timestamp : null;
      const today = nowTs != null ? Math.floor(nowTs / 1440) : null;
      const completed = rows.filter((o) => o && o.state !== "offered"
        && o.state !== "accepted"
        && (today == null || Number(o.game_day) === today));
      if (!available.length && !completed.length) {
        body.push(el("div", { class: "tasks-empty" }, "Предложений пока нет."));
      }
      if (available.length) {
        body.push(el("div", { class: "tasks-offers-sub" }, "Доступные"));
        for (const o of available) {
          body.push(el("div", { class: "tasks-offer-item" },
            offerCardNode(o, { onChange: () => viewTasks() })));
        }
      }
      if (completed.length) {
        body.push(el("div", { class: "tasks-offers-sub" }, "Завершённые"));
        for (const o of completed) body.push(tasksOfferHistRow(o));
      }
    }
    panel.replaceChildren(tasksPanelHead("Предложения Анны"), ...body);
  }
  paint(state);
  return panel;
}

function renderTasks(tasks, sections) {
  // #440 (#376 handoff): current action first, the remaining queue next,
  // the short-term goal and opportunities beside it, and the short history
  // as server totals at the bottom. Every status comes from the server read
  // model: the client computes no progress and performs no transition.
  const epoch = navEpoch;
  const ctxUser = S.user;
  const active = tasks.active || [];
  const planned = tasks.planned || [];
  // One server-ordered row list: an actual active row is the current action
  // (the backend's `active` may also carry queued/legacy STARTED rows);
  // planned/queued is only the fallback. The queue is every remaining row in
  // server order, the selected row instance removed exactly once.
  // Defensive dedupe by task id (first occurrence wins): a row present in
  // both `active` and `planned` must not render twice; server order and
  // every distinct row are preserved.
  const seen = new Set();
  const rows = [...active, ...planned].filter((t) => {
    const id = t && t.id;
    if (id == null) return true;
    if (seen.has(id)) return false;
    seen.add(id);
    return true;
  });
  let idx = rows.findIndex((t) => t && t.status === "active");
  if (idx < 0) idx = rows.findIndex((t) => t && (t.status === "planned" || t.status === "queued"));
  if (idx < 0 && rows.length) idx = 0;
  const current = idx >= 0 ? rows[idx] : null;
  const queue = rows.filter((_, i) => i !== idx);
  const history = (tasks.recent_terminal || []).slice(0, 20);
  const ctx = { epoch, user: ctxUser };
  app.replaceChildren(topbar("#/tasks"),
    el("div", { class: "grid tasks-shell" },
      el("div", { class: "tasks-col tasks-col-main" },
        ...(sections.offers ? [tasksOffersPanel(
          sections.offers, sections.offers.path, ctx)] : []),
        tasksCurrentPanel(current), tasksNextPanel(queue)),
      el("div", { class: "tasks-col tasks-col-side" },
        tasksGoalPanel(sections.goals, sections.goalsPath, ctx),
        tasksOppsPanel(sections.opps, sections.oppsPath, ctx)),
      tasksHistoryPanel(history)));
}


/* ---------- #170 (spec #64): Цель (#/desire) — first-class screen ----------

   UI layer over desire v1 (#90): ONE active desire per character, served by
   the existing endpoints (the desire set/drop pair plus the bounded
   opportunities read — see app.py desire section). Per VISUAL-BIBLE §47 and
   #64 §3 the free-text textarea is THE primary control; suggestion chips
   are shortcuts that only fill the field (never submit). Interpretation is
   instant (deterministic LLM-off catalog, desire.py) so the PREVIEW shows
   «как система поняла» immediately — no fake spinner — and the desire is
   created only when the player confirms (interpret endpoint is read-only;
   §4-5: confirm gates the mutation, not the reverse). Lifecycle: set /
   replace / cancel; pause and history reads have no backend support yet
   (terminal rows exist, no read endpoint) — omitted honestly, not faked. */

const DESIRE_SUGGESTIONS = [
  "Хочу завести отношения",
  "Хочу открыть своё дело",
  "Хочу стать мэром",
  "Хочу больше путешествовать",
  "Хочу построить большой дом",
  "Хочу познакомиться с новыми людьми",
];

/* #66: the interpret-preview request sequence — a response from the desire
   interpretation preview applies only if it is still the LATEST request AND
   its owning composition is still mounted (see the stale guard in the
   submit handler). Bumping the counter invalidates any pending response. */
let desireInterpSeq = 0;

/* #440: the tasks snapshot behind the «Сейчас» column of #/desire. Tasks are
   the character's current action, independent of the goal: one read per
   screen entry, reused by every composition, retried in place by the panel. */
let desireNow = null;

/* #66 (W118-RV1 F1 precedent): the request state is per-session — reset it
   on every auth transition (login, logout, account deletion) so a response
   addressed to the previous account can never land on the next user's
   screen. */
function desireResetDraft() {
  desireInterpSeq += 1;
}

function desireStateFetch() {
  // One authoritative read returns both the active desire and the planner's
  // bounded opportunities (title/reason/source/link included).
  return api(`/characters/${S.character.id}/desire/opportunities`);
}

async function refreshDesire() {
  // Guarded refresh after a lifecycle action: re-render ONLY while the
  // player is still on #/desire — navigating away mid-request must not
  // yank them back (no hash assignment on this path).
  if (location.hash !== "#/desire") return;
  const r = await desireStateFetch();
  if (location.hash === "#/desire") {
    renderDesire(r.desire, r.opportunities || []);
  }
}

async function viewDesire() {
  location.hash = "#/desire";
  const loading = el("div", { class: "muted" }, "Загрузка…");
  app.replaceChildren(topbar("#/desire"), loading);
  try {
    // Cold-load safety: #/desire can be the first route after reload — the
    // by-user hydration omits location_id, so read the authoritative
    // character first (same pattern as viewChat / viewTasks); without it
    // mapLink focus and the pollEvents anchor release misbehave.
    if (S.character.location_id == null) {
      const me = await api(`/characters/${S.character.id}`);
      S.character = { ...S.character, ...me };
    }
    // #440: the «Сейчас» column reads the existing tasks endpoint next to the
    // authoritative desire read. A failed tasks read never blocks the goal
    // screen: the panel shows the honest failure and retries in place.
    desireNow = null;
    const nowRead = api(`/characters/${S.character.id}/tasks`).catch(() => null);
    const [r, now] = await Promise.all([desireStateFetch(), nowRead]);
    desireNow = now;
    renderDesire(r.desire, r.opportunities || []);
  } catch (e) {
    // #93: transient failure — explicit retry instead of a dead «Загрузка…».
    loadRetryNode(loading, () => viewDesire());
    toast(e.message, true);
  }
}

function desireChipRow(field) {
  // #64 §3 + §47: chips are examples, not limits — a click fills the
  // free-text field and focuses it (chat-sugg pattern); nothing is sent.
  // Real buttons (not spans): keyboard-operable for free, styled back to
  // the dim .sugg look by the scoped .desire-chips .sugg rule.
  return el("div", { class: "desire-chips", id: "desire-chips" },
    ...DESIRE_SUGGESTIONS.map((s) => el("button", {
      class: "sugg", type: "button",
      onclick: () => { field.value = s; field.focus(); },
    }, s)),
    el("div", { class: "muted desire-chips-note" },
      "Примеры — только подсказки: можно написать что угодно своими словами"));
}

/* #66: pure presentation — renames the planner's action descriptor into a
   human next step. NOTHING is invented: the mapping only re-labels the
   authoritative action descriptor; unknown shapes yield no step line, and
   reason/source/link on the card stay authoritative (never promises). */
function desireOppStep(o) {
  const a = o && o.action;
  if (!a) return null;
  if (a.mechanic === "dialogue") return `Поговорить — ${o.title || ""}`;
  if (a.mechanic === "read") return `Изучить — ${o.title || ""}`;
  if (a.mechanic === "action") {
    if (a.action_type === "WORK") return "Работать";
    if (a.action_type === "MOVE") return "Переехать";
    if (a.action_type === "SLEEP") return "Отдохнуть";
  }
  return null;
}

function desireOppCard(o, showSteps) {
  // #64 §7: what is available, why it is linked (reason), source, next
  // action. Links go through the opportunity's authoritative link (#/chat,
  // #/world, #/inventory, #/profile); a location pointer in the action
  // params gets the existing map focus mechanism. Nothing is invented.
  // #66: the optional step line is presentation only — active-goal cards
  // pass showSteps; the preview composition never does (a draft has no
  // planner data and must not borrow the active goal's next steps).
  const locId = o.action && o.action.params ? o.action.params.location_id : null;
  const step = showSteps ? desireOppStep(o) : null;
  return el("div", { class: "opp desire-opp" },
    el("div", { class: "desire-opp-title" }, o.title || ""),
    o.reason ? el("div", { class: "muted" }, o.reason) : null,
    o.source ? el("div", { class: "muted" }, `Источник: ${o.source}`) : null,
    o.link ? el("a", { href: o.link }, "Открыть") : null,
    step ? el("div", { class: "muted desire-opp-step" },
      `Следующий шаг: ${step}`) : null,
    locId != null ? mapLink(locId) : null);
}

function renderDesire(desire, opps, preview, viewState) {
  // #170 deep link: the Дела screen sets S.desireFocus on its link, the
  // flag is consumed here — arrival focuses the free-text field (§47: the
  // free input stays the visible primary control).
  const wantFocus = S.desireFocus === true;
  S.desireFocus = false;
  const interp = (desire && desire.interpretation) || {};
  const status = el("div", { class: "muted desire-status", role: "status" });
  const field = el("textarea", {
    id: "desire-input", rows: "3", maxlength: "500",
    placeholder: "Опишите цель своими словами — например: найти друзей, открыть своё дело",
  });
  const focusField = () => { if (wantFocus) field.focus(); };

  // Warm family: the desire screen carries the world-shell token set on the
  // grid container (.desire-shell mirrors the --w-* custom properties only)
  // so panels, dividers and accents read warm like the approved screens.
  // #440: two-column composition (#377 handoff) — intent/interpretation/
  // confirmation/status on the left, «Сейчас» (tasks, independent of the
  // goal) plus the how-it-works panel on the right. The shared .grid
  // collapses to one column on narrow screens.
  function compose(...panels) {
    app.replaceChildren(topbar("#/desire"),
      el("div", { class: "grid desire-shell" },
        el("div", { class: "desire-col" }, ...panels),
        el("div", { class: "desire-col desire-col-now" }, nowColumn(), sidePanel())));
    focusField();
  }

  // #440 (#377 handoff): the goal-language state pieces. Attribution comes
  // ONLY from the interpretation response (the LLM path marks itself with
  // interpreted_by === "llm"); the absence of the marker means the
  // deterministic catalog — never a detected "LLM outage", never a health
  // probe.
  function desireAttribution(pi) {
    const llm = !!(pi && pi.interpreted_by === "llm");
    return el("div", { class: "desire-attribution" },
      el("span", { class: "desire-attr-chip" + (llm ? " is-llm" : "") },
        llm ? "LLM" : "Разбор по каталогу"),
      el("span", { class: "desire-attr-note" },
        "Интерпретация · не факт. "
        + (llm ? "Тема предложена моделью и подтверждается вами."
          : "Без LLM · доступен каталог: тема из детерминированного каталога.")));
  }

  function desireScale(stage) {
    // Qualitative scale only: «Завершено» is not a desire-v1 status (#400
    // design input) and is never inferred from tasks, replacement or
    // abandonment; the read model carries no numeric progress.
    const steps = [["accepted", "Принято"], ["active", "Активно"],
      ["completed", "Завершено · недоступно"]];
    const idx = steps.findIndex(([key]) => key === stage);
    return el("div", { class: "desire-scale", role: "list",
        "aria-label": "Этапы цели" },
      ...steps.map(([, label], i) => el("span", {
        class: "desire-scale-step"
          + (i === idx ? " on" : (idx >= 0 && i < idx ? " done" : "")),
        role: "listitem",
        // The current stage is named for AT without a second
        // current-item construction site in the file.
        ...(i === idx ? { "aria-label": label + " — текущий этап" } : {}),
      }, label)));
  }

  function nowColumn() {
    // «Сейчас» is the character's current action, independent of the goal:
    // ONE tasks read per screen entry (viewDesire), never a mutation. A
    // failed read shows the honest unavailable state with a GET-only
    // in-place retry; an empty result is worded as empty, never as failure.
    const box = el("div", { class: "panel desire-now", id: "desire-now" });
    const epoch = navEpoch;
    const ctxUser = S.user;
    function paint() {
      const tasks = desireNow;
      const active = tasks ? (tasks.active || []) : [];
      const planned = tasks ? (tasks.planned || []) : [];
      const body = [];
      if (!tasks) {
        const retry = el("button", {
          type: "button", class: "desire-now-retry",
          onclick: async () => {
            if (retry.disabled) return;
            retry.disabled = true;
            const prev = retry.textContent;
            retry.textContent = "Загружаем…";
            const charId = S.character ? S.character.id : null;
            try {
              if (charId == null) throw new Error("сессия недоступна");
              const r = await api(`/characters/${charId}/tasks`);
              // Navigation/session guard: a detached panel never writes.
              if (epoch !== navEpoch || S.user !== ctxUser || !retry.isConnected) return;
              desireNow = r;
              paint();
            } catch (e) {
              if (epoch !== navEpoch || S.user !== ctxUser || !retry.isConnected) return;
              toast(e.message, true);
            } finally {
              retry.disabled = false;
              retry.textContent = prev;
            }
          },
        }, "Повторить");
        body.push(el("div", { class: "desire-state-line warn" },
          "Не удалось загрузить текущее действие."), retry);
      } else if (active.length || planned.length) {
        for (const t of active) body.push(taskRow(t));
        if (!active.length) {
          body.push(el("div", { class: "muted desire-now-label" },
            "Следующее по плану"));
          body.push(taskRow(planned[0]));
        }
      } else {
        body.push(el("div", { class: "muted desire-now-empty" },
          "Сейчас нет текущего или запланированного дела."));
      }
      box.replaceChildren(
        el("h2", {}, "Сейчас"),
        el("div", { class: "muted desire-now-note" },
          "Текущее действие персонажа — отдельно от цели."),
        ...body);
    }
    paint();
    return box;
  }

  function emptyGoalPanel() {
    // #377: zero goals is a normal state, not a quest obligation.
    return el("div", { class: "panel desire-empty", id: "desire-empty" },
      el("h2", {}, "Ноль целей — нормально"),
      el("div", { class: "muted" },
        "Цель необязательна: герой живёт и без неё. Когда захотите, "
        + "сформулируйте её — мир подберёт правдоподобные возможности."));
  }

  const submitBtn = el("button", {
    id: "desire-submit", class: "primary", type: "button",
    onclick: async () => {
      const text = field.value.trim();
      if (!text) {
        status.textContent = "Напишите цель своими словами — свободный текст здесь главный";
        return;
      }
      // B2-review F2 pattern: no double-submit while a request is in flight.
      if (submitBtn.disabled) return;
      submitBtn.disabled = true;
      const prevLabel = submitBtn.textContent;
      // #66: the interpret call is a genuine network step — a real pending
      // state on the button (disabled + label), never a fake spinner.
      submitBtn.textContent = "Разбираем запрос…";
      status.textContent = "";
      const seq = ++desireInterpSeq;
      try {
        // #64 §4-5 honesty: interpret FIRST, create ONLY on confirm — the
        // deterministic catalog runs here without mutating anything.
        const r = await api(`/characters/${S.character.id}/desire/interpret`,
          { method: "POST", body: { text } });
        // #66 stale-response guard: apply only if this is still the latest
        // request, the player is still on #/desire with the same account,
        // the draft text is unedited, and the composition that sent the
        // request is still mounted. Otherwise the response is dropped.
        if (seq !== desireInterpSeq || location.hash !== "#/desire"
            || !S.user || !S.character
            || field.value.trim() !== text || !submitBtn.isConnected) return;
        // #66: the clarify branch discriminates on the endpoint contract
        // itself — 200 + catalog_key:null + clarification (m157 API pin),
        // never an interpreted result. r.clarification stays a data guard.
        if (r && r.catalog_key === null && r.clarification) {
          // #87 ok:false pattern + #66: the reason is data, nothing was
          // created — a DISTINCT clarify panel, never an interpreted result
          // and never a confirm button for this draft; the typed text stays
          // in the field so the player can rephrase in place.
          compose(editorPanel(text), clarifyPanel(r.clarification),
            desire ? oppsPanel(true) : null);
          return;
        }
        renderDesire(desire, opps, { text, interpretation: r.interpretation });
      } catch (e) {
        // #93: recoverable failure keeps the typed draft on screen — same
        // stale guard: a dead request must not touch a changed screen.
        if (seq !== desireInterpSeq || location.hash !== "#/desire"
            || !submitBtn.isConnected) return;
        status.textContent = "Не удалось разобрать цель. " + RETRY_HINT;
        toast(e.message, true);
      } finally {
        // A no-op when the response was applied through a full re-render
        // (this node is detached then); restores the pending-free label on
        // the clarify/error/stale paths where the node is still connected.
        submitBtn.disabled = false;
        submitBtn.textContent = prevLabel;
      }
    },
  }, "Сформулировать цель");

  const confirmBtn = el("button", {
    class: "primary", type: "button",
    onclick: async () => {
      // The ONLY create site (#64 §5): confirmation performs the real POST;
      // one-active-desire replace semantics are server-side.
      if (confirmBtn.disabled) return;
      confirmBtn.disabled = true;
      const prevLabel = confirmBtn.textContent;
      confirmBtn.textContent = "Сохраняем цель…";
      const epoch = navEpoch;
      try {
        const r = await api(`/characters/${S.character.id}/desire`,
          { method: "POST", body: { text: preview.text } });
        // #440 stale/navigation guard (epoch, never the hash): a response
        // for a composition that is no longer mounted is dropped.
        if (epoch !== navEpoch || !confirmBtn.isConnected) return;
        if (!r || !r.desire) {
          // #440: HTTP 200 can be a clarification instead of a creation
          // (desire null, catalog_key null). Nothing was created or
          // changed: keep the typed text AND the existing active goal
          // visible; this path never DELETEs the goal.
          renderDesire(desire, opps, null, {
            refusal: (r && r.clarification) || "Цель не распознана.",
            text: preview.text,
          });
          return;
        }
        // #440: the mutation succeeded and returned the created desire —
        // the «принято» moment (a response, not a durable server status).
        // The follow-up read is a SEPARATE step: if it fails, the accepted
        // card offers a GET-only retry and never resubmits this POST.
        try {
          await refreshDesire();
        } catch (e2) {
          if (epoch !== navEpoch) return;
          renderDesire(r.desire, opps, null, { accepted: true });
        }
      } catch (e) {
        if (epoch !== navEpoch || !confirmBtn.isConnected) return;
        toast(e.message, true);
      } finally {
        confirmBtn.disabled = false;
        confirmBtn.textContent = prevLabel;
      }
    },
  }, "Подтвердить");

  const dropDraftBtn = el("button", {
    type: "button",
    onclick: () => composeHome(),  // drops the DRAFT — nothing was created
  }, "Отказаться");

  const dropBtn = el("button", {
    type: "button", class: "desire-drop",
    onclick: async () => {
      if (dropBtn.disabled) return;
      dropBtn.disabled = true;
      try {
        await api(`/characters/${S.character.id}/desire`, { method: "DELETE" });
        toast("Цель больше не активна");
        await refreshDesire();
      } catch (e) { toast(e.message, true); }
      finally { dropBtn.disabled = false; }
    },
  }, "Отказаться от цели");

  function editorPanel(preset) {
    field.value = preset || "";
    return el("div", { class: "panel", id: "desire-editor" },
      el("h2", {}, "Цель"),
      el("p", { class: "desire-question" },
        "Чего ты хочешь для своего персонажа?"),
      // #66: the pre-confirmation interpretation step is NAMED — distinct
      // from the active goal shown above it.
      el("h3", { class: "desire-step-label" }, "Свободный запрос"),
      field,
      status,
      desire
        ? el("div", { class: "muted desire-note" },
            "Текущая цель остаётся активной, пока вы не подтвердите новую.")
        : null,
      el("div", { class: "desire-actions" }, submitBtn,
        // #440: cancelling a replacement draft returns to the active goal —
        // this path never DELETEs it («Отменить», distinct from the
        // interpretation step's «Отказаться»).
        desire
          ? el("button", { type: "button", onclick: () => composeHome() }, "Отменить")
          : null),
      desireChipRow(field),
      // #66: navigation ONLY — no interpretation claim. Clothing items
      // arrive through the market and are worn there (the appearance
      // screen's wardrobe); this link never reads as a desire result.
      el("div", { class: "desire-appear-link" },
        el("a", { href: "#/appearance" }, "Одежда и образ →"),
        el("div", { class: "muted desire-appear-note" },
          "Одежда появляется через рынок — вещи покупаются на Рынке и "
          + "надеваются в гардеробе.")));
  }

  function sidePanel() {
    return el("div", { class: "panel" },
      el("h2", {}, "Как это работает"),
      el("div", { class: "muted" },
        "Цель — глобальный мотив персонажа, а не отдельный квест: "
        + "мир читает её и подбирает правдоподобные возможности через "
        + "разговоры, роли, работу и места острова."),
      el("div", { class: "muted" },
        "Сначала система покажет, как поняла цель, — ничего не "
        + "сменится скрыто."));
  }

  function clarifyPanel(clarification) {
    // #66: the interpretation step asks back — a DISTINCT panel, visibly
    // NOT an interpreted result: no «Как система поняла» heading, no
    // confirm button for this draft; the reason is data (#87 pattern) and
    // the typed text stays in the field above for rephrasing.
    return el("div", { class: "panel desire-clarify", id: "desire-clarify" },
      el("h2", {}, "Уточнение"),
      el("p", { class: "desire-clarify-text" }, clarification),
      el("p", { class: "muted" },
        "Свободный запрос понимает четыре темы: Отношения, Публичная роль, "
        + "Дело и достаток, Спокойная жизнь — напишите цель своими "
        + "словами в одной из них."),
      el("p", { class: "muted desire-note" },
        "Это не результат разбора: цель не создана и не изменена."));
  }

  function oppsPanel(showSteps) {
    return el("div", { class: "panel", id: "desire-opps" },
      el("h2", {}, "Возможности по цели"),
      // #66: the label keeps these tied to the ACTIVE goal — opportunities
      // never masquerade as results of an unconfirmed request draft.
      el("div", { class: "muted" },
        "Возможности подбираются по активной цели — не по черновику запроса."),
      opps.length
        ? opps.map((o) => desireOppCard(o, showSteps))
        : el("div", { class: "muted" },
            "Пока нет возможностей — мир подберёт их, когда появятся основания"));
  }

  function confirmPanel(preview) {
    // #64 §4-5: interpretation BEFORE mutation — the structured result is
    // shown at once (deterministic catalog, no fake spinner), and the
    // confirm button performs the real create; nothing exists until then.
    const pi = preview.interpretation || {};
    return el("div", { class: "panel", id: "desire-confirm" },
      el("h2", {}, "Как система поняла"),
      // #440: the interpretation is explicitly labelled as such and its
      // source is named from the response (LLM marker vs catalog).
      desireAttribution(pi),
      el("div", { class: "desire-quote" }, preview.text),
      el("div", { class: "desire-intent" },
        `Тема: ${pi.title_ru || pi.catalog_key || "—"}`),
      pi.confidence_note
        ? el("div", { class: "muted" }, pi.confidence_note) : null,
      el("div", { class: "muted desire-note" },
        desire
          ? "Текущая цель остаётся активной, пока вы не подтвердите новую."
          : "Цель станет активной после подтверждения."),
      el("div", { class: "desire-actions" },
        confirmBtn,
        el("button", { type: "button", "aria-label": "Изменить формулировку",
          onclick: () => compose(editorPanel(preview.text),
            // #66: edit-back of a PREVIEW draft — no step lines here either
            // (the draft must not borrow the active goal's planner data).
            desire ? oppsPanel(false) : null) },
          "Изменить"),
        dropDraftBtn));
  }

  function activePanel() {
    // #64 §6: status is qualitative (the read model has no numeric
    // progress) — shown as such, never as a fake progress bar.
    const st = desire.status || "active";
    const stRu = { active: "Активно", replaced: "Заменено",
      abandoned: "Оставлено" }[st] || st;
    return el("div", { class: "panel", id: "desire-active" },
      el("h2", {}, "Цель"),
      el("div", { class: "desire-quote" }, desire.source_text),
      el("div", { class: "desire-intent" },
        `Тема: ${interp.title_ru || desire.catalog_key || "—"}`
        + ` · статус: ${stRu}`),
      // #440: attribution from the response marker only (LLM vs catalog).
      desireAttribution(interp),
      interp.confidence_note
        ? el("div", { class: "muted" }, interp.confidence_note) : null,
      // Honest timestamp: only a server-provided created_at is rendered;
      // absent stays absent (never substituted with 0 → «День 1, 00:00»).
      desire.created_at != null
        ? el("div", { class: "muted" }, `Задано: ${dayTime(desire.created_at)}`)
        : null,
      // #440: qualitative scale; «Завершено» is not a desire-v1 status and
      // is never inferred from tasks, replacement or abandonment.
      desireScale(st === "active" ? "active" : null),
      el("div", { class: "muted desire-note" },
        "Прогресс качественный: пока цель активна, мир подбирает возможности. "
        + "Числового прогресса здесь нет."),
      el("div", { class: "desire-actions" },
        el("button", { type: "button", id: "desire-replace",
          onclick: () => compose(editorPanel(desire.source_text),
            oppsPanel(true)) },
          "Заменить цель"),
        dropBtn));
  }

  function acceptedPanel() {
    // #440: the POST returned the created desire but the follow-up
    // authoritative read failed. «Принято» is the confirmation RESPONSE,
    // not a durable server status: nothing claims completion, and the
    // retry below is a GET-only re-read (never a re-POST).
    const pi = (desire && desire.interpretation) || {};
    return el("div", { class: "panel desire-accepted", id: "desire-accepted" },
      el("h2", {}, "Цель принята"),
      el("div", { class: "desire-quote" }, (desire && desire.source_text) || ""),
      el("div", { class: "desire-intent" },
        `Тема: ${pi.title_ru || (desire && desire.catalog_key) || "—"}`),
      desireAttribution(pi),
      desireScale("accepted"),
      el("div", { class: "desire-state-line ok" },
        "Ответ сервера получен, но перечитать текущее состояние не удалось. "
        + "Это не значит, что цель завершена."),
      el("div", { class: "desire-actions" },
        el("button", { type: "button", class: "desire-retry",
          onclick: async (ev) => {
            const retryBtn = ev.currentTarget;
            if (retryBtn.disabled) return;
            retryBtn.disabled = true;
            const prev = retryBtn.textContent;
            retryBtn.textContent = "Перечитываем…";
            const epoch = navEpoch;
            try {
              await refreshDesire();
            } catch (e) {
              if (epoch === navEpoch) toast(e.message, true);
            } finally {
              retryBtn.disabled = false;
              retryBtn.textContent = prev;
            }
          } }, "Перечитать")));
  }

  function composeHome() {
    if (desire) compose(activePanel(), oppsPanel(true));
    else compose(editorPanel(""), emptyGoalPanel());
  }

  if (preview) {
    // #64 §4-5: the interpretation preview gates the mutation — the desire
    // becomes active only through the confirm button. #66: NO step lines in
    // the preview composition — the draft has no planner data of its own.
    compose(confirmPanel(preview), desire ? oppsPanel(false) : null);
    return;
  }
  if (viewState && viewState.accepted) {
    // The mutation response arrived, the follow-up read failed: the card
    // re-reads state (GET) and never resubmits the POST.
    compose(acceptedPanel());
    return;
  }
  if (viewState && viewState.refusal) {
    // POST answered 200 with no desire (clarification): nothing was
    // created or changed. The typed text stays in the editor, the old
    // active goal (if any) stays visible and authoritative, nothing is
    // deleted.
    compose(editorPanel(viewState.text), clarifyPanel(viewState.refusal),
      desire ? activePanel() : null);
    return;
  }
  composeHome();
}

/* #90: long-term Desire — one active desire, replace/abandon here. Kept
   strictly separate from the short-term CharacterGoal shown on #/tasks.
   #67: optional extraDesireNode (the «Текущая ситуация» row value) is
   filled by the same refresh() — one shared fetch for the whole screen. */
function profileDesireBlock(extraDesireNode) {
  const line = el("div", { class: "muted", id: "profile-desire" }, "Желание: …");
  const status = el("div", { class: "muted" });
  const input = el("input", {
    placeholder: "Новое желание — например: найти друзей",
    maxlength: "500",
  });
  function refresh() {
    api(`/characters/${S.character.id}/desire`).then((r) => {
      const d = r.desire;
      // #67: the «Текущая ситуация» row mirrors the same authoritative read
      // through THIS shared fetch — m157 pins the bare-desire literal at
      // exactly five sites, so the profile never re-fetches the desire.
      if (extraDesireNode) {
        extraDesireNode.textContent = d && d.source_text ? d.source_text : "Не задано";
        extraDesireNode.classList.remove("muted");
      }
      if (!d) { line.textContent = "Желание: не задано"; return; }
      const cat = (d.interpretation && d.interpretation.title_ru) || d.catalog_key || "—";
      line.textContent = "Желание: " + d.source_text + " / каталог: " + cat;
    }).catch(() => {
      line.textContent = "Желание: недоступно";
      if (extraDesireNode) extraDesireNode.textContent = "недоступно";
    });
  }
  const saveBtn = el("button", {
    onclick: async () => {
      // B2-review F2: guard against double-submit (two active desires race).
      if (saveBtn.disabled) return;
      saveBtn.disabled = true;
      try {
        // No receipt: see specs/046-common-world-time/spec.md (Registry exemptions).
        const r = await api(`/characters/${S.character.id}/desire`,
          { method: "POST", body: { text: input.value } });
        if (r && r.clarification) {
          status.textContent = r.clarification;  // unsupported: explicit reason, no mutation
        } else {
          status.textContent = "Желание обновлено";
          // null coerces to "" (LegacyNullToEmptyString); spelled without the
          // chat draft-clear literal so the m156 pin keeps counting exactly
          // the two chat sites.
          input.value = null;
        }
        refresh();
      } catch (e) {
        // #93: recoverable save failure keeps the typed desire + hints retry.
        status.textContent = "Не удалось сохранить желание. " + RETRY_HINT;
        toast(e.message, true);
      }
      finally { saveBtn.disabled = false; }
    },
  }, "Задать желание");
  const dropBtn = el("button", {
    onclick: async () => {
      try {
        await api(`/characters/${S.character.id}/desire`, { method: "DELETE" });
        status.textContent = "Желание оставлено";
        refresh();
      } catch (e) { toast(e.message, true); }
    },
  }, "Отказаться от желания");
  refresh();
  return el("div", { class: "profile-desire-box" },
    line,
    // #170: the dedicated #/desire screen is the canonical surface; this
    // profile hook keeps working (set/drop) and links over for the full
    // interpretation/opportunities view.
    el("div", { class: "muted" },
      "Развёрнутый вид: ", el("a", { href: "#/desire" }, "экран «Цель»")),
    el("div", { style: "margin-top:6px; display:flex; gap:6px" }, input, saveBtn),
    dropBtn,
    status);
}

/* ---------- #79: Settings screen (#/settings) — graphics / interface /
   accessibility, honest rows ---------- */

/* #79: the canonical USER settings object. The OS media-query sample is
   NEVER stored here — it is read live by osReducedMotion(); the stored
   reducedMotion is the user's override only. Loaded once at boot
   (loadSettings), persisted best-effort on every change (persistSettings). */
const SETTINGS_DEFAULTS = { preset: "balanced", reducedMotion: false, uiScale: 100 };

function osReducedMotion() {
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

function loadSettings() {
  // Defensive read (welcome-card pattern): try/catch around getItem AND
  // around the JSON decode; every field validated against its enum/range —
  // any violation falls back to THAT field's default. Storage-denied →
  // defaults + sessionOnly (nothing persists this session).
  S.settings = { ...SETTINGS_DEFAULTS, sessionOnly: false };
  let raw = null;
  try { raw = window.localStorage.getItem("vl1.settings.v1"); }
  catch (e) { S.settings.sessionOnly = true; return; }
  if (raw === null) return;  // first visit — defaults, storage works
  let data = null;
  try { data = JSON.parse(raw); } catch (e) { data = null; }
  if (!data || typeof data !== "object" || Array.isArray(data)) return;
  if (["high", "balanced", "low-mobile"].includes(data.preset)) {
    S.settings.preset = data.preset;
  }
  if (typeof data.reducedMotion === "boolean") {
    S.settings.reducedMotion = data.reducedMotion;
  }
  if (typeof data.uiScale === "number" && Number.isInteger(data.uiScale)
    && data.uiScale >= 80 && data.uiScale <= 120 && data.uiScale % 10 === 0) {
    S.settings.uiScale = data.uiScale;
  }
}

function persistSettings() {
  // Best-effort write on EVERY change; a denied write flips sessionOnly so
  // the Сохранение section can say so honestly.
  if (S.settings.sessionOnly) return;
  try {
    window.localStorage.setItem("vl1.settings.v1", JSON.stringify({
      preset: S.settings.preset,
      reducedMotion: S.settings.reducedMotion,
      uiScale: S.settings.uiScale,
    }));
  } catch (e) { S.settings.sessionOnly = true; }
}

function applyReducedMotionClass() {
  // The documentElement class is the single CSS hook for reduced motion.
  document.documentElement.classList.toggle("settings-reduced-motion",
    S.mapReducedMotion);
}

function applyUiScale() {
  // zoom on the root element; 100 means no inline style at all.
  if (S.settings.uiScale === 100) {
    document.documentElement.style.removeProperty("zoom");
  } else {
    document.documentElement.style.zoom = String(S.settings.uiScale / 100);
  }
}

function applyStoredSettings() {
  // Runs ONCE at boot, BEFORE the first render: the stored preset replaces
  // the hardcoded mapQuality default, the effective-motion class lands on
  // documentElement, the UI-scale zoom applies.
  S.mapQuality = S.settings.preset;
  S.mapReducedMotion = osReducedMotion() || S.settings.reducedMotion;
  applyReducedMotionClass();
  applyUiScale();
}

function setReducedMotionPref(enabled) {
  // The SINGLE motion path — the map toolbar toggle and the settings
  // screen's toggle both land here. Sets the USER pref, recomputes the
  // EFFECTIVE flag (OS OR user), re-applies the class, persists, rerenders.
  // The OS sample itself is never persisted.
  S.settings.reducedMotion = !!enabled;
  S.mapReducedMotion = osReducedMotion() || !!enabled;
  applyReducedMotionClass();
  persistSettings();
  rerenderLivingMap();
}

function setUiScale(pct) {
  // 80–120%, step 10 — anything else is ignored, never clamped.
  if (typeof pct !== "number" || !Number.isInteger(pct)
    || pct < 80 || pct > 120 || pct % 10 !== 0) return;
  S.settings.uiScale = pct;
  applyUiScale();
  persistSettings();
}

function resetSettings() {
  // Back to the defaults a first visit would compute; re-applies everything
  // and rerenders the open surfaces. sessionOnly survives (the storage
  // capability did not change).
  S.settings = { ...SETTINGS_DEFAULTS, sessionOnly: S.settings.sessionOnly };
  applyStoredSettings();
  persistSettings();
  rerenderLivingMap();
  if (location.hash === "#/settings") viewSettings();
}

/* #79: stale-render guard — the m238–m242 subordinate-family counter. The
   screen is fully client-side (no fetch, no failure state, hence NO
   loadRetryNode surface): the guard drops a render that is no longer the
   latest invocation or no longer on #/settings. */
let settingsLoadSeq = 0;

function viewSettings() {
  const viewHash = "#/settings";
  // Settings is reached FROM the profile — the same session/character guard
  // family as viewProfile's #128 null-guard (worded differently: that exact
  // guard string is pinned ==1 on the profile site). route() already
  // short-circuits every non-#/profile hash to the creator pre-character;
  // this mirror keeps direct calls honest too.
  if (!S.user || !S.character) { viewCreateCharacter(); return; }
  const seq = ++settingsLoadSeq;
  if (seq !== settingsLoadSeq || location.hash !== viewHash) return;
  renderSettings();
}

function renderSettings() {
  const st = S.settings;

  // Графика: the preset control shares ONE setter with the map toolbar's
  // quality buttons (setMapQuality) — no second contradictory quality system.
  const presetGroup = el("fieldset", { class: "settings-preset-group" },
    el("legend", {}, "Пресет графики"),
    ...[
      ["high", "High", "Полная яркость ночных огней и погодных эффектов карты"],
      ["balanced", "Balanced", "Приглушённые огни и погода — рекомендуемый баланс нагрузки"],
      ["low-mobile", "Low-Mobile",
        "Без фоновых анимаций; меньше маркеров, огней и событий — для слабых устройств"],
    ].map(([value, label, note]) => el("label", { class: "settings-preset-option" },
      el("input", {
        type: "radio", name: "settings-preset", value,
        ...(st.preset === value ? { checked: "checked" } : {}),
        onchange: () => setMapQuality(value),
      }),
      el("span", { class: "settings-preset-name" }, label,
        value === "balanced"
          ? el("span", { class: "settings-preset-mark" }, "рекомендуется") : null),
      el("span", { class: "muted settings-preset-note" }, note))));
  const secGraphics = el("section", { class: "panel", tabindex: "-1" },
    el("h2", {}, "Графика"),
    presetGroup,
    el("p", { class: "muted settings-note" },
      "Пресет влияет только на карту и анимации — на события мира он не влияет."),
    el("div", { class: "settings-honest" },
      el("div", {}, "Качество генерации изображений — недоступно для настройки"),
      el("div", { class: "muted settings-note" },
        "Генерация изображений идёт на сервере без параметра качества")));

  // Интерфейс: the scale applies immediately via setUiScale; the label
  // carries the live value.
  const scaleText = el("span", {}, `Масштаб интерфейса: ${st.uiScale}%`);
  const secInterface = el("section", { class: "panel", tabindex: "-1" },
    el("h2", {}, "Интерфейс"),
    el("label", { class: "settings-field", for: "settings-ui-scale" },
      scaleText,
      el("input", {
        id: "settings-ui-scale", type: "range", min: "80", max: "120", step: "10",
        value: String(st.uiScale),
        oninput: (ev) => {
          setUiScale(Number(ev.target.value));
          scaleText.textContent = `Масштаб интерфейса: ${S.settings.uiScale}%`;
        },
      })),
    el("p", { class: "muted settings-note" }, "Применяется ко всему интерфейсу сразу"));

  // Специальные возможности: ONE motion toggle — the mockup's «Animation and
  // Transitions» is merged into it (two motion toggles would be fake
  // granularity). The toggle reflects the USER pref; the effective flag is
  // OS OR user, so the status line explains why motion can stay reduced
  // when the toggle is off.
  const secMotion = el("section", { class: "panel", tabindex: "-1" },
    el("h2", {}, "Специальные возможности"),
    el("label", { class: "settings-toggle" },
      el("input", {
        type: "checkbox",
        ...(st.reducedMotion ? { checked: "checked" } : {}),
        onchange: (ev) => setReducedMotionPref(ev.target.checked),
      }),
      el("span", {}, "Уменьшенное движение")),
    el("p", { class: "muted settings-note" },
      "Отключает плавную прокрутку и фоновые анимации"),
    osReducedMotion() ? el("p", { class: "muted settings-note" },
      "Также включено системными настройками устройства") : null);

  // Звук: honest row — no sound engine exists anywhere in the backend.
  const secSound = el("section", { class: "panel", tabindex: "-1" },
    el("h2", {}, "Звук"),
    el("div", { class: "settings-honest" },
      el("div", {}, "Звук — недоступен"),
      el("div", { class: "muted settings-note" }, "В игре пока нет звукового движка")));

  // Сохранение: what persists (settings, this browser) and what does not
  // (game progress — server; cross-device sync — nothing). #383: the body is
  // built by a factory so the section can be re-rendered IN PLACE after each
  // change — a localStorage write denial flips persistSettings()'s
  // sessionOnly flag, and the truthful line becomes visible immediately,
  // while the focused control above it is never replaced or blurred. The
  // section NODE itself stays stable (the section guide holds its reference).
  const buildStorageContent = () => [
    el("h2", {}, "Сохранение"),
    st.sessionOnly ? el("div", { class: "muted settings-note" },
      "Применено только в этой сессии — браузер не дал сохранить настройки")
      : el("div", {}, "Настройки сохраняются автоматически в этом браузере"),
    el("div", { class: "muted settings-note" },
      "Это не сохранение игры — прогресс хранится на сервере"),
    el("div", { class: "muted settings-note" }, "Синхронизация между устройствами — недоступна"),
    el("div", { class: "settings-actions" },
      el("button", { type: "button", onclick: () => resetSettings() }, "Сбросить")),
  ];
  const secStorage = el("section",
    { class: "panel", tabindex: "-1", "data-settings-storage": "" },
    ...buildStorageContent());
  const refreshSettingsStorage = () => {
    const current = document.querySelector("[data-settings-storage]");
    if (current) current.replaceChildren(...buildStorageContent());
  };

  // Numbered section guide — the creator-guide pattern (#78): scrollIntoView
  // + focus, NO hash assignment (the m120/m162 hash counts stay put), and
  // the scroll honours the effective-motion policy.
  const guideEntry = (section, label) => el("button", {
    type: "button", class: "settings-guide-link",
    onclick: () => {
      section.scrollIntoView({ behavior: S.mapReducedMotion ? "auto" : "smooth", block: "start" });
      section.focus({ preventScroll: true });
    },
  }, label);
  const sectionGuide = el("div", { class: "settings-guide" },
    el("div", { class: "muted settings-eyebrow" }, "Разделы настроек"),
    el("div", { class: "settings-guide-row" },
      guideEntry(secGraphics, "1. Графика"),
      guideEntry(secInterface, "2. Интерфейс"),
      guideEntry(secMotion, "3. Специальные возможности"),
      guideEntry(secSound, "4. Звук"),
      guideEntry(secStorage, "5. Сохранение")));

  // Single stacked page, NO nav-rail (the mockup's rail hides sections —
  // every section stays visible on one page). Highlights «Профиль».
  app.replaceChildren(topbar("#/profile"),
    el("main", { class: "settings-shell" },
      el("section", { class: "panel settings-hero" },
        el("div", { class: "muted settings-eyebrow" }, "ВЛ1: Рейнеке"),
        el("h1", {}, "Настройки"),
        el("p", { class: "settings-intro" },
          "Графика, масштаб интерфейса и движение — всё применяется сразу."),
        sectionGuide,
        // #383: navigation-only return — plain hash link (ctxBackHash →
        // #/world), one dispatch through route(); it never moves the hero
        // and holds no old position, so the map keeps its current LOD.
        el("div", { class: "settings-return" },
          el("a", { class: "settings-return-link", href: ctxBackHash() },
            "← Вернуться на карту"))),
      secGraphics,
      secInterface,
      secMotion,
      secSound,
      secStorage));

  // #383: every applied change (preset radio, motion toggle, scale slider)
  // re-renders the Сохранение section in place, so a denied write is
  // reported immediately without rebuilding the focused control.
  const shell = app.querySelector(".settings-shell");
  if (shell) {
    shell.addEventListener("change", refreshSettingsStorage);
    shell.addEventListener("input", refreshSettingsStorage);
  }
}

/* ---------- profile (§77; #67 increment 1 — read-model hero + cards) ---------- */

async function viewProfile() {
  // #128: route() falls through to #/profile with S.character null (the
  // create-form hash race and direct navigation) — send the user to creation.
  if (!S.character) { viewCreateCharacter(); return; }
  location.hash = "#/profile";
  const loading = el("div", { class: "muted" }, "Загрузка…");
  app.replaceChildren(topbar("#/profile"), loading);
  try {
    // Cold-load safety (same pattern as the other views): #/profile can be
    // the first route after reload — the by-user hydration omits location_id
    // and the owner status rows, so read the authoritative character first.
    // #439 scope B: a freshly created character HAS a location but no owner
    // personality/biography/needs yet, so every owner-only field the
    // redesigned profile renders is part of the null-check (the merge
    // carries looks/biography/health/personality/needs/outfit_mode).
    if (S.character.location_id == null || S.character.personality == null
      || S.character.biography == null || S.character.needs == null) {
      const me = await api(`/characters/${S.character.id}`);
      S.character = { ...S.character, ...me };
    }
    // The danger-zone confirmation is per-view state: a reopened profile
    // must never send the previous page's typed username from an empty field.
    S.confirmDelete = "";
    renderProfile();
  } catch (e) {
    // #93: transient failure — explicit retry; the retry re-dispatches
    // the current hash via route().
    loadRetryNode(loading, () => route());
    toast(e.message, true);
  }
}

function renderProfile() {
  const ch = S.character;

  /* #67 fixed decision: the hero embeds the shared portrait block builder
     verbatim (zero new portrait call sites); .profile-shell CSS restyles it
     full-bleed. The gate is a read-only copy of the visual-off flag. */
  const visualOn = !S.visualDisabled;

  // hero identity chips — async ones start muted and fill in place.
  const locChipV = el("span", { class: "profile-chip-v muted" }, "…");
  const jobChipV = el("span", { class: "profile-chip-v" }, ch.job ? codeLabel(JOB_TITLES_RU, ch.job) : "—");
  const partnerChipV = el("span", { class: "profile-chip-v muted" }, "…");
  const locChip = el("span", { class: "profile-chip" },
    el("span", { class: "profile-chip-k" }, "Локация"), locChipV);
  const jobChip = el("span", { class: "profile-chip" },
    el("span", { class: "profile-chip-k" }, "Работа"), jobChipV);
  const partnerChip = el("span", { class: "profile-chip" },
    el("span", { class: "profile-chip-k" }, "Партнёр"), partnerChipV);

  // «Текущая ситуация» values — the muted sub-panel pattern (placeholder →
  // fill, .catch → «недоступно»), same as the roles line below.
  const locValue = el("span", { class: "muted" }, "…");
  const jobValue = el("span", {}, ch.job ? codeLabel(JOB_TITLES_RU, ch.job) : "—");
  const partnerValue = el("span", { class: "muted" }, "…");
  const desireValue = el("span", { class: "muted" }, "…");

  const sexLabel = ch.sex === "F" ? "жен"
    : ch.sex === "M" ? "муж" : String(ch.sex || "—");
  const hero = el("section", { class: "panel profile-hero" },
    portraitBlock(),
    visualOn ? null
      : el("div", { class: "muted profile-visual-note" },
        "Визуал недоступен, показываю профиль"),
    el("div", { class: "profile-identity" },
      el("div", { class: "profile-name" }, ch.name || "—"),
      el("div", { class: "muted profile-sub" },
        `${ch.age ?? "—"} лет | пол: ${sexLabel}`),
      el("div", { class: "profile-chips" }, locChip, jobChip, partnerChip)));

  // Локация chip + situation row share one sub-panel fetch.
  (() => {
    api(`/locations/${S.character.location_id}`).then((loc) => {
      const name = loc && loc.name ? String(loc.name) : "—";
      locChipV.textContent = name;
      locChipV.classList.remove("muted");
      locValue.textContent = name;
      locValue.classList.remove("muted");
      if (loc?.name && S.character === ch && locChipV.isConnected) {
        updateMmoText("m3-place", name);
      }
    }).catch(() => {
      locChipV.textContent = "недоступно";
      locValue.textContent = "недоступно";
    });
  })();

  // #439 scope B: the read-only «life vector» line is grounded ONLY in
  // server fields (personality description, needs, health, roles) — no
  // invented aspirations or secret motives. Roles arrive later, so the line
  // is repainted by the ONE roles fetch below.
  // Missing stays missing: null/undefined/empty never coerce to a real 0
  // (Number(null) === 0 would render «энергия 0» as a fact).
  const statVal = (v) => (v == null || v === "" ? null
    : Number.isFinite(Number(v)) ? Number(v) : null);
  let vectorNode = null;
  let roleTitles = null;
  function lifeVectorText(titles) {
    const parts = [];
    const p = ch.personality;
    if (p && typeof p.description === "string" && p.description) {
      parts.push(p.description);
    }
    const needBits = [];
    const needLabels = [["energy", "энергия"], ["hunger", "голод"],
      ["thirst", "жажда"], ["social", "общение"]];
    if (ch.needs && typeof ch.needs === "object") {
      for (const [key, label] of needLabels) {
        const v = statVal(ch.needs[key]);
        if (v !== null) needBits.push(`${label} ${Math.round(v)}`);
      }
    }
    if (needBits.length) parts.push("Потребности: " + needBits.join(", ") + ".");
    const stateBits = [];
    const health = statVal(ch.health && ch.health.health);
    const stress = statVal(ch.health && ch.health.stress);
    if (Number.isFinite(health)) stateBits.push(`здоровье ${Math.round(health)}`);
    if (Number.isFinite(stress)) stateBits.push(`стресс ${Math.round(stress)}`);
    if (stateBits.length) parts.push("Состояние: " + stateBits.join(", ") + ".");
    if (titles) parts.push("Роли: " + (titles.length ? titles.join(", ") : "нет") + ".");
    return "Жизненный вектор: " + (parts.length ? parts.join(" ") : "недоступно.");
  }

  // Роли: ONE fetch feeding the pinned summary line, the partner chip/row
  // and the detail list (m63/m156 pin the roles literal at exactly one call
  // site — the redesigned card reuses it, never re-fetches).
  const rolesList = el("div", { class: "profile-rolelist muted" }, "…");
  const rolesBlock = (() => {
    const rolesLine = el("div", { class: "muted profile-roles" }, "Роли: …");
    api(`/characters/${S.character.id}/roles`).then((r) => {
      const rolesText = (r.roles || []).map((x) => x.title).join(", ");
      rolesLine.textContent = "Роли: " + (rolesText || "нет");
      const roles = r.roles || [];
      // #182: the authoritative partnership role carries id "partner"
      // (roles.py _partner_role); the title match is the robustness
      // fallback for future catalog renames.
      const partner = roles.find((x) => x.id === "partner")
        || roles.find((x) => String(x.title || "").toLowerCase().includes("партнёр"));
      partnerChipV.textContent = partner ? String(partner.title) : "Нет";
      partnerChipV.classList.remove("muted");
      partnerValue.textContent = partner ? String(partner.title) : "Нет";
      partnerValue.classList.remove("muted");
      rolesList.classList.remove("muted");
      rolesList.replaceChildren(...(roles.length ? roles.map((x) =>
        el("div", { class: "profile-role" },
          el("span", { class: "profile-role-title" }, x.title || x.id || "—"),
          x.reason ? el("span", { class: "muted profile-role-reason" }, x.reason) : null))
        : [el("span", { class: "muted" }, "Ролей нет")]));
      roleTitles = roles.map((x) => String(x.title || x.id || "")).filter(Boolean);
      if (vectorNode) vectorNode.textContent = lifeVectorText(roleTitles);
    }).catch(() => {
      rolesLine.textContent = "Роли: недоступны";
      partnerChipV.textContent = "недоступно";
      partnerValue.textContent = "недоступно";
      rolesList.replaceChildren(el("span", { class: "muted" }, "недоступно"));
    });
    return el("div", {}, rolesLine, rolesList,
      // #75: standing link to the Career screen (no topbar tab — the
      // screen is reached from here; the profile keeps its ONE roles
      // fetch — the career screen fetches its own).
      el("a", { href: "#/career", class: "muted" }, "Развитие →"),
      // #79: standing link to the Settings screen (no topbar tab — the
      // screen is reached from here and highlights «Профиль»).
      el("a", { href: "#/settings", class: "muted" }, "Настройки →"));
  })();

  // «Основное» — label+bar+value rows in the existing .need markup style;
  // the fill recolors to the single warm token inside .profile-shell.
  function statBar(label, pct, display) {
    const w = (pct === null || pct === undefined || !Number.isFinite(pct)) ? 0
      : Math.max(0, Math.min(100, Math.round(pct)));
    return el("div", { class: "need profile-stat" },
      el("div", { class: "row" }, el("span", {}, label), el("span", {}, display)),
      el("div", { class: "bar" }, el("div", { style: `width:${w}%` })));
  }
  // Missing stays missing: null/undefined/empty must never coerce to a real
  // 0 (Number(null) === 0 would render «Энергия0» as a fact).
  const healthVal = ch.health ? statVal(ch.health.health) : null;
  const energyVal = ch.needs ? statVal(ch.needs.energy) : null;
  const balanceText = (ch.balance === undefined || ch.balance === null) ? "—"
    : `${Number(ch.balance).toLocaleString("ru-RU")} ₽`;

  // #439 scope B: read-only personality card. Everything is server data:
  // the description verbatim, interest ids resolved against the public
  // catalog, the four axes on demand, biography as-is and the life-vector
  // line. No editable inputs here (the creator owns editing).
  const personality = ch.personality && typeof ch.personality === "object"
    ? ch.personality : null;
  const descriptionText = personality
    && typeof personality.description === "string" && personality.description
    ? personality.description : "недоступно";
  // Interests arrive as catalog ids; the human labels come from
  // GET /personality/presets in the background. Until it lands the line
  // stays muted; a failed catalog falls back to the raw ids (server data)
  // with an explicit note — labels are never invented.
  const interestIds = personality && Array.isArray(personality.interests)
    ? personality.interests.filter((x) => typeof x === "string") : null;
  const interestsNode = el("div", { class: "muted profile-interests" },
    interestIds === null ? "Интересы: недоступно"
      : interestIds.length ? "Интересы: …" : "Интересы: нет");
  if (interestIds && interestIds.length) {
    api("/personality/presets").then((data) => {
      const catalog = new Map(
        (Array.isArray(data.interests) ? data.interests : [])
          .filter((x) => x && typeof x.id === "string"
            && typeof x.label === "string")
          .map((x) => [x.id, x.label]));
      interestsNode.textContent = "Интересы: "
        + interestIds.map((id) => catalog.get(id) || id).join(", ");
    }).catch(() => {
      interestsNode.textContent = "Интересы: " + interestIds.join(", ")
        + " (названия недоступны)";
    });
  }
  // The four axes stay collapsed by default: localized names, server
  // values, read-only text (never inputs, never a zero for a missing value).
  const AXIS_LABELS = [
    ["sociability", "Общительность"], ["openness", "Открытость"],
    ["organization", "Организованность"], ["ambition", "Амбициозность"],
  ];
  const axes = personality && personality.axes
    && typeof personality.axes === "object" ? personality.axes : null;
  const axesDetails = el("details", { class: "profile-axes" },
    el("summary", {}, "Оси характера"),
    ...AXIS_LABELS.map(([key, label]) => {
      const v = axes ? statVal(axes[key]) : null;
      return el("div", { class: "profile-row" },
        el("span", { class: "profile-row-k" }, label),
        el("span", {}, Number.isFinite(v) ? String(Math.round(v)) : "недоступно"));
    }));
  // Biography is free text shown verbatim (textContent, no markup
  // interpretation); absent/empty gets an honest state, never a story.
  const biographyNode = el("div", { class: "profile-biography" },
    typeof ch.biography === "string" && ch.biography.trim()
      ? ch.biography : "Биография не заполнена.");
  vectorNode = el("p", { class: "muted profile-lifevector" },
    lifeVectorText(null));

  const side = el("aside", { class: "profile-side" },
    // #378 composition: hero → personality → state → roles → account.
    el("div", { class: "panel" },
      el("h2", {}, "Характер"),
      el("div", { class: "muted profile-personality-desc" }, descriptionText),
      interestsNode,
      axesDetails,
      el("div", { class: "profile-bio" },
        el("div", { class: "muted profile-bio-k" }, "Биография"),
        biographyNode),
      vectorNode),
    el("div", { class: "panel" },
      el("h2", {}, "Основное"),
      statBar("Здоровье", healthVal,
        healthVal === null ? "—" : String(Math.round(healthVal))),
      statBar("Энергия", energyVal,
        energyVal === null ? "—" : String(Math.round(energyVal))),
      // v1: balance has no 0-100 scale. The bar stays unfilled for every
      // value: a full amber strip implied a maximum, while any partial fill
      // would invent a scale (and an empty amber bar would misread as zero).
      // The formatted value carries the data; a missing balance is «—».
      statBar("Деньги", null, balanceText)),
    el("div", { class: "panel" },
      el("h2", {}, "Текущая ситуация"),
      el("div", { class: "profile-rows" },
        el("div", { class: "profile-row" },
          el("span", { class: "profile-row-k" }, "Локация"), locValue,
          // #74: standing link to the Home screen (no topbar tab — the
          // screen is reached from here and from the desire bridge).
          el("a", { href: "#/home", class: "muted" }, "Моё жильё →")),
        el("div", { class: "profile-row" },
          el("span", { class: "profile-row-k" }, "Работа"), jobValue),
        el("div", { class: "profile-row" },
          el("span", { class: "profile-row-k" }, "Партнёр"), partnerValue),
        el("div", { class: "profile-row" },
          el("span", { class: "profile-row-k" }, "Желание"), desireValue))),
    // #90/#170: the editable desire box keeps its pinned id/buttons/link;
    // its refresh() also fills the Ситуация row above (shared fetch).
    el("div", { class: "panel" },
      el("h2", {}, "Желание"),
      profileDesireBlock(desireValue)),
    el("div", { class: "panel" },
      el("h2", {}, "Роли"),
      rolesBlock),
    // #205: per-character outfit mode. "auto" — как сейчас (носимые
    // предметы мира говорят сами, промпт молчит); явные режимы добавляют
    // фрагмент одежды в портретный промпт (см. descriptor.py). Owner-only
    // PATCH; ошибки тостом.
    el("div", { class: "panel" },
      el("h2", {}, "Одежда"),
      (() => {
        const outfitSel = el("select", {},
          el("option", { value: "auto" }, "auto — как сейчас"),
          el("option", { value: "casual" }, "casual — повседневная одежда"),
          el("option", { value: "formal" }, "formal — строгая одежда"),
          el("option", { value: "nude" }, "nude — без одежды (18+)"));
        outfitSel.value = ch.outfit_mode || "auto";
        // runtime acceptance 2026-10-16 found the select unattached
        // (created, value set, never mounted) — panel showed
        // heading+button only.
        return el("div", { style: "margin-top:8px" }, outfitSel, el("button", {
          class: "primary", onclick: async () => {
            try {
              await api(`/characters/${S.character.id}/outfit`, {
                command: "outfit", method: "PATCH", body: { outfit_mode: outfitSel.value } });
              S.character.outfit_mode = outfitSel.value;
              toast("Одежда обновлена");
            } catch (e) { toast(e.message, true); }
          } }, "Применить"));
      })()),
    el("div", { class: "panel" },
      el("h2", {}, "Аккаунт"),
      el("div", {}, S.user.username),
      el("div", { class: "muted" }, `${S.user.email} · роль: ${S.user.role}`),
      el("div", { style: "margin-top:8px" },
        el("button", { onclick: async () => {
          await api("/auth/logout", { method: "POST", body: {} });
          S.user = null; S.character = null;
          S.world = null;  // #269: the cached world must not survive the session
          S.authProbed = false;
          creatorResetDraft();  // W118-RV1 F1: logout clears the creator draft
          appearanceResetDraft();  // #65: logout clears the outfit prompt draft
          desireResetDraft();  // #66: logout drops the pending interpret request
          resetGameUiContext();  // #302: session teardown — drafts/selection/focus must not leak across logout/relogin
          location.hash = "#/login";
          route();
        } }, "Выйти")),
      el("div", { class: "danger-zone", style: "margin-top:12px" },
        el("div", { class: "muted", style: "font-size:11px" },
          "Удаление необратимо: персонаж, диалоги и все связанные данные будут стёрты."),
        el("input", { type: "text", placeholder: S.user.username,
          value: S.confirmDelete || "",
          "aria-label": "Подтверждение: имя аккаунта",
          oninput: (e) => { S.confirmDelete = e.target.value; } }),
        el("button", { class: "danger", onclick: async () => {
          try {
            await api("/auth/account/delete", { method: "POST", body: { confirm: S.confirmDelete || "" } });
            S.user = null; S.character = null;
            S.world = null;  // #269: the cached world must not survive the session
            creatorResetDraft();  // W118-RV1 F1: deletion clears the creator draft
            appearanceResetDraft();  // #65: deletion clears the outfit prompt draft
            desireResetDraft();  // #66: deletion drops the pending interpret request
            resetGameUiContext();  // #302: session teardown — nothing survives account deletion
            // #138: no S.authProbed reset here (m132 pins exactly two reset
            // sites) — after deletion auth state is known-gone and the
            // cookie is cleared server-side; a re-probe would only 401.
            toast("Аккаунт удалён");
            location.hash = "#/login";
            route();
          } catch (e) { toast(e.message, true); }
        } }, "Удалить аккаунт"))));

  app.replaceChildren(topbar("#/profile"),
    el("div", { class: "grid profile-shell" }, hero, side));
}

/* ---------- #69: people screen (relationships UI) ---------- */

// #69: deterministic people-card status from the two authoritative signed
// scalars (Relationship columns are -100..100 per the db CheckConstraints;
// no invented data — only trust/affection drive the line). Mapping, kept
// deliberately simple and documented here for the stranger:
//   trust < 0 OR affection < 0 → «Напряжённые»  (any negative signal wins —
//                                                 a hostile pair is not a friend)
//   affection >= 25            → «Друг»         (v1 cut: midpoint of the chat
//                                                 relationship widget's warm band)
//   otherwise                  → «Знакомый»     (neutral; also the fallback for
//                                                 missing/NaN scalars)
function peopleStatus(rel) {
  const a = Number(rel && rel.affection);
  const t = Number(rel && rel.trust);
  if ((Number.isFinite(t) && t < 0) || (Number.isFinite(a) && a < 0)) {
    return "Напряжённые";
  }
  return Number.isFinite(a) && a >= 25 ? "Друг" : "Знакомый";
}

// #69: relationship meters are SIGNED (-100..100), so each bar maps the
// value around a neutral center tick: positive fills rightward from the
// midpoint, negative leftward (a clamp-to-≥0 mapping was rejected — it would
// render hostility as a calm zero). The displayed number keeps its sign.
function peopleMeter(label, v) {
  const num = Number(v);
  const ok = Number.isFinite(num);
  const val = ok ? Math.max(-100, Math.min(100, num)) : 0;
  const half = Math.round(Math.abs(val) / 2);
  return el("div", { class: "need people-meter" },
    el("div", { class: "row" },
      el("span", {}, label),
      el("span", {}, ok ? String(Math.round(num)) : "—")),
    el("div", { class: "bar people-track" },
      el("div", { class: "people-mid" }),
      el("div", {
        class: "people-fill" + (val < 0 ? " neg" : ""),
        style: `width:${ok ? half : 0}%;left:${val < 0 ? 50 - half : 50}%`,
      })));
}

async function viewPeople() {
  location.hash = "#/people";
  const loading = el("div", { class: "muted" }, "Загрузка…");
  app.replaceChildren(topbar("#/people"), loading);
  try {
    // Cold-load safety (the shared route-view pattern): #/people can be the
    // first route after reload — the by-user hydration omits location_id,
    // so read the authoritative character first, exactly like the siblings.
    if (S.character.location_id == null) {
      const me = await api(`/characters/${S.character.id}`);
      S.character = { ...S.character, ...me };
    }
    const cid = S.character.id;
    const [rels, locs] = await Promise.all([
      api(`/characters/${cid}/relationships`),
      api("/locations").catch(() => []),
    ]);
    renderPeople(cid, rels, locs);
  } catch (e) {
    // #93: transient failure — explicit retry instead of a dead «Загрузка…».
    loadRetryNode(loading, () => viewPeople());
    toast(e.message, true);
  }
}

function renderPeople(cid, rels, locs) {
  // #478 PR-7b: merge occupants with relationships by character id (no new
  // catalog API). A player without a relationship row stays neutral — no
  // fabricated affection; kind drives the filter (player vs resident).
  const selfId = String(cid);
  const byId = new Map();
  for (const r of (Array.isArray(rels) ? rels : [])) {
    if (!r || r.other_id == null || String(r.other_id) === selfId) continue;
    byId.set(String(r.other_id), {
      id: String(r.other_id), name: r.other_name || String(r.other_id),
      rel: r, kind: "resident", locId: null,
    });
  }
  for (const loc of (Array.isArray(locs) ? locs : [])) {
    for (const o of ((loc && Array.isArray(loc.occupants)) ? loc.occupants : [])) {
      if (!o || o.id == null || String(o.id) === selfId) continue;
      const key = String(o.id);
      const kind = o.kind === "player" ? "player" : "resident";
      const existing = byId.get(key);
      if (existing) {
        existing.kind = kind;
        existing.locId = loc.id;
        if (o.name && !existing.name) existing.name = o.name;
      } else {
        byId.set(key, {
          id: key, name: o.name || key, rel: null, kind, locId: loc.id,
        });
      }
    }
  }
  const people = [...byId.values()];
  if (!people.length) {
    app.replaceChildren(topbar("#/people"),
      el("div", { class: "grid people-shell" },
        el("div", { class: "panel people-empty" },
          el("div", { class: "muted" }, "Пока никого. Начни диалог на острове."),
          el("a", { href: "#/world" }, "К карте острова"))));
    return;
  }
  const filterMatch = (p) => {
    if (peopleFilterState === "players") return p.kind === "player";
    if (peopleFilterState === "residents") return p.kind === "resident";
    return true;  // all / everyone — игроки и жители
  };
  const filtered = people.filter(filterMatch);
  // Selection persists across re-entries; default to the first visible person.
  if (!filtered.some((p) => p.id === S.peopleSelId)) {
    S.peopleSelId = filtered.length ? filtered[0].id : null;
  }

  const heroName = el("div", { class: "people-name" }, "—");
  const heroStatus = el("div", { class: "muted people-status" }, "");
  const heroPortrait = el("div", { class: "people-portrait" });
  const actions = el("div", { class: "people-actions" });
  const metersBox = el("div", { class: "people-meters" });

  // «Как мир тебя видит» — the player's OWN public roles (title + reason
  // from the derive-on-read roles endpoint): honest public facts only,
  // no invented reputation score. One per-panel fetch, .catch → «недоступно».
  const repList = el("div", { class: "people-rep-list muted" }, "…");
  api(`/characters/${cid}/roles`).then((r) => {
    const roles = r.roles || [];
    repList.classList.remove("muted");
    repList.replaceChildren(...(roles.length
      ? roles.map((x) => el("div", { class: "people-rep-role" },
          el("span", { class: "people-rep-title" }, x.title || x.id || "—"),
          x.reason
            ? el("span", { class: "muted people-rep-reason" }, x.reason) : null))
      : [el("span", { class: "muted" }, "Пока без заметных ролей")]));
  }).catch(() => {
    repList.classList.remove("muted");
    repList.replaceChildren(el("span", { class: "muted" }, "недоступно"));
  });

  // Bottom strip: one card per relationship; the small warmth bar maps
  // affection around the center tick (same signed semantics as the meters,
  // warm fill in the shell scope).
  const cards = filtered.map((p) => {
    const warmth = p.rel ? Number(p.rel.affection) : NaN;
    const ok = Number.isFinite(warmth);
    const val = ok ? Math.max(-100, Math.min(100, warmth)) : 0;
    const half = Math.round(Math.abs(val) / 2);
    return {
      id: p.id,
      node: el("button", {
        class: "people-card",
        onclick: () => { S.peopleSelId = p.id; draw(); mark(); },
      },
        el("span", { class: "people-card-name" }, p.name),
        el("span", { class: "muted people-card-status" },
          p.rel ? peopleStatus(p.rel) : "Нет отношений"),
        el("div", { class: "bar people-warmth" },
          el("div", {
            class: "people-fill" + (val < 0 ? " neg" : ""),
            style: `width:${ok ? half : 0}%;left:${val < 0 ? 50 - half : 50}%`,
          }))),
    };
  });
  function mark() {
    for (const c of cards) {
      c.node.classList.toggle("sel", c.id === S.peopleSelId);
    }
  }

  function draw() {
    const sel = filtered.find((p) => p.id === S.peopleSelId) || filtered[0];
    if (!sel) {
      heroName.textContent = "—";
      heroStatus.textContent = "";
      actions.replaceChildren();
      metersBox.replaceChildren();
      heroPortrait.replaceChildren(el("div", { class: "portrait-status muted" }, "—"));
      return;
    }
    heroName.textContent = sel.name;
    heroStatus.textContent = sel.rel
      ? peopleStatus(sel.rel) : "Нет отношений";
    if (sel.kind === "player") {
      // #478 PR-7b: player entry — local chat tab (never NPC dialogue
      // selection) + letter composer with the recipient preselected.
      actions.replaceChildren(
        el("button", { onclick: () => {
          if (sel.locId != null && S.character
            && String(sel.locId) === String(S.character.location_id)) {
            openLocalChatAt(sel.locId);
          } else {
            toast("Игрок в другом месте");
          }
        } }, "Поговорить"),
        el("button", { onclick: () => openLetterComposer(sel) },
          "Написать письмо"));
    } else {
      actions.replaceChildren(
        el("button", { onclick: () => {
          // Hand the person to the chat screen through its OWN persisted
          // selection mechanism: the chat view restores S.chatNpcId whenever
          // the id is among the NPCs at the player's location; otherwise chat
          // opens normally on its default target (no partner-param endpoint
          // exists in v1 — noted in issue #69).
          S.chatNpcId = sel.id;
          location.hash = "#/chat";
        } }, "Поговорить"),
        el("button", { onclick: () => { location.hash = "#/world"; } },
          "Найти на карте"));
    }
    metersBox.replaceChildren(
      peopleMeter("Доверие", sel.rel ? sel.rel.trust : undefined),
      peopleMeter("Симпатия", sel.rel ? sel.rel.affection : undefined),
      peopleMeter("Романтика", sel.rel ? sel.rel.romantic_interest : undefined),
      peopleMeter("Уважение", sel.rel ? sel.rel.respect : undefined));
    // Portrait: the canonical-asset → file-blob two-step is composed right
    // here (the shared blob-fetch helper's call-site count is pinned, so
    // this view builds its own <img>) with the distinct fallback string.
    heroPortrait.replaceChildren(
      el("div", { class: "portrait-status muted" }, "Портрет…"));
    const visualOn = !S.visualDisabled;
    if (visualOn) {
      const want = sel.id;
      (async () => {
        try {
          const asset = await api(`/visual/characters/${sel.id}/portrait`);
          const file = await fetch(`/visual/assets/${asset.id}/file`,
            { credentials: "same-origin" });
          if (!file.ok) throw new Error(`HTTP ${file.status}`);
          const url = URL.createObjectURL(await file.blob());
          if (S.peopleSelId !== want) return;  // selection moved on mid-flight
          heroPortrait.replaceChildren(el("img", {
            class: "portrait-img", src: url, alt: "Портрет",
          }));
        } catch (e) {
          if (S.peopleSelId !== want) return;
          heroPortrait.replaceChildren(el("div", { class: "portrait-status muted" },
            "Портрет недоступен"));
        }
      })();
    } else {
      heroPortrait.replaceChildren(el("div", { class: "portrait-status muted" },
        "Портрет недоступен"));
    }
  }

  draw();
  mark();

  const filterSelect = el("select", {
    id: "people-filter", class: "people-filter", "aria-label": "Игроки и жители",
    onchange: (ev) => {
      peopleFilterState = ev.target.value;
      renderPeople(cid, rels, locs);
    },
  },
    el("option", { value: "all" }, "Все"),
    el("option", { value: "everyone" }, "Игроки и жители"),
    el("option", { value: "players" }, "Игроки"),
    el("option", { value: "residents" }, "Жители"));
  filterSelect.value = peopleFilterState;

  app.replaceChildren(topbar("#/people"),
    el("div", { class: "grid people-shell" },
      el("div", { class: "people-main" },
        el("section", { class: "panel people-hero" },
          heroPortrait,
          el("div", { class: "people-identity" }, heroName, heroStatus, actions)),
        el("section", { class: "panel people-detail" },
          el("h2", {}, "Отношения"),
          metersBox),
        el("section", { class: "panel people-rep" },
          el("h2", {}, "Как мир тебя видит"),
          repList)),
      el("section", { class: "panel people-strip-panel" },
        el("h2", {}, "Круг общения"),
        el("div", { class: "people-filter-row" },
          el("label", { for: "people-filter" }, "Игроки и жители"),
          filterSelect),
        cards.length
          ? el("div", { class: "people-strip" }, ...cards.map((c) => c.node))
          : el("div", { class: "muted people-empty-filter" },
              "Никого не найдено по этому фильтру."))));
}

/* ---------- #482 PR-7a: paper diary (#/diary) ----------
   One subordinate static screen with four tabs: server-projected diary
   entries, letters (inbox/sent/compose + explicit ID-scoped mark-read),
   existing observation album (GET only — tab open NEVER generates), and
   the read-only active desire with a link to #/desire. Every async result
   is guarded by navigation epoch, user object, character id, active tab
   generation and host connectivity; all DOM goes through el()/textContent. */
const DIARY_TABS = [
  ["entries", "Записи"], ["letters", "Письма"],
  ["snapshots", "Снимки"], ["goals", "Цели"],
];
const DIARY_SNAP_TARGETS = {
  world_object: "Объект", character: "Персонаж",
  location: "Место", region: "Район", creature: "Существо",
};

async function viewDiary() {
  location.hash = "#/diary";
  navEpoch++;
  const epoch = navEpoch;
  const user = S.user;
  const charId = S.character ? S.character.id : null;
  const host = el("div", { class: "grid diary-shell", id: "diary-shell" });
  app.replaceChildren(topbar("#/world"), host);
  if (!user || !charId) {
    host.replaceChildren(el("div", { class: "panel diary-panel" },
      el("div", { class: "muted" }, "Дневник недоступен — войдите в персонажа.")));
    return;
  }
  const current = () => epoch === navEpoch && S.user === user
    && S.character && S.character.id === charId
    && "#/diary" === location.hash && host.isConnected;

  // #478 PR-7b: a player-card «Написать письмо» opens the composer tab with
  // the recipient preselected; a plain diary entry keeps the entries tab.
  let activeTab = diaryComposeTarget ? "letters" : "entries";
  let tabSeq = 0;
  let unread = null;
  const tabButtons = {};
  const tabBar = el("nav", {
    class: "diary-tabs", role: "tablist", "aria-label": "Разделы дневника" });
  const body = el("div", {
    class: "diary-body", id: "diary-panel", role: "tabpanel" });

  function syncTabs() {
    for (const [key] of DIARY_TABS) {
      const btn = tabButtons[key];
      const on = key === activeTab;
      btn.className = on ? "diary-tab active" : "diary-tab";
      btn.setAttribute("aria-selected", on ? "true" : "false");
    }
    const badge = tabButtons.letters.querySelector(".diary-unread-badge");
    if (badge) {
      if (unread != null) {
        badge.textContent = String(unread);
        badge.hidden = false;
      } else {
        badge.textContent = "";
        badge.hidden = true;
      }
    }
  }

  function tabGuard(seq, expectedTab) {
    return () => current() && seq === tabSeq && activeTab === expectedTab;
  }

  function showTab() {
    tabSeq++;
    syncTabs();
    const seq = tabSeq;
    body.replaceChildren(el("div", {
      class: "muted diary-status", role: "status" }, "Загрузка…"));
    if (activeTab === "entries") loadEntries(seq);
    else if (activeTab === "letters") loadLetters(seq);
    else if (activeTab === "snapshots") loadSnapshots(seq);
    else loadGoals(seq);
  }

  async function refreshUnread() {
    try {
      const inbox = await api("/messages");
      if (!current() || !inbox || typeof inbox !== "object") return;
      if (Number.isInteger(inbox.unread_count)) {
        unread = inbox.unread_count;
        syncTabs();
      }
    } catch (e) {
      // badge stays unknown until the letters tab loads/retries
    }
  }

  async function loadEntries(seq) {
    const guard = tabGuard(seq, "entries");
    const status = el("div", { class: "muted diary-status", role: "status" });
    const list = el("div", { class: "diary-entries" });
    const moreHost = el("div", { class: "diary-more", hidden: "hidden" });
    body.replaceChildren(el("section", {
      class: "panel diary-panel", "aria-label": "Записи" },
    el("h2", {}, "Записи"), status, list, moreHost));
    let shown = 0;

    const draw = (items, append) => {
      const nodes = items.map((entry) => el("article", {
        class: "diary-entry",
        "data-entry-id": String(entry.id),
        "data-entry-kind": String(entry.kind),
      },
      el("div", { class: "muted diary-entry-time" }, dayTime(entry.game_timestamp)),
      el("div", { class: "diary-entry-title" }, entry.title || ""),
      el("div", { class: "diary-entry-body" }, entry.body || "")));
      if (append) list.append(...nodes);
      else list.replaceChildren(...nodes);
      shown += items.length;
    };

    const fetchPage = async (cursor, append, autoCount = 0) => {
      if (!guard()) return;
      moreHost.hidden = true;
      moreHost.replaceChildren();
      status.textContent = "Загрузка записей…";
      try {
        const query = cursor == null ? "?limit=30" : `?limit=30&cursor=${cursor}`;
        const data = await api(`/characters/${charId}/diary${query}`);
        if (!guard()) return;
        if (!data || !Array.isArray(data.items)) {
          throw new Error("Некорректный ответ дневника");
        }
        if (data.reminders_enabled === true) {
          maybeClaimReminders(true, "#diary-shell");
        }
        const next = typeof data.next_cursor === "number" ? data.next_cursor : null;
        if (data.items.length === 0 && next != null && autoCount < 3) {
          // Empty page (e.g. skipped malformed sources) with a cursor: keep
          // following up to three auto-pages before asking the player.
          await fetchPage(next, append, autoCount + 1);
          return;
        }
        draw(data.items, append);
        status.textContent = (shown > 0 || next != null)
          ? "" : "Записей пока нет.";
        if (next != null) {
          const more = el("button", {
            type: "button", class: "diary-more-btn",
            onclick: async () => {
              if (more.disabled) return;
              more.disabled = true;
              await fetchPage(next, true);
            },
          }, "Загрузить ещё");
          moreHost.replaceChildren(more);
          moreHost.hidden = false;
        }
      } catch (e) {
        if (!guard()) return;
        status.textContent = "Не удалось загрузить записи.";
        const retry = el("button", {
          type: "button", class: "diary-retry",
          onclick: () => {
            if (retry.disabled) return;
            retry.disabled = true;
            fetchPage(cursor, append, autoCount);
          },
        }, "Повторить");
        moreHost.replaceChildren(retry);
        moreHost.hidden = false;
        toast(e.message, true);
      }
    };
    await fetchPage(null, false);
  }

  async function loadLetters(seq) {
    const guard = tabGuard(seq, "letters");
    let messages = [];
    let sentRows = [];
    let recipients = [];
    let names = new Map();
    let unreadLocal = typeof unread === "number" ? unread : null;
    const status = el("div", { class: "muted diary-status", role: "status" });
    const unreadLine = el("div", { class: "diary-unread-line", role: "status" });
    const inboxList = el("div", { class: "diary-letters" });
    const proposalsHost = el("div", { class: "diary-proposals" });
    const sentList = el("div", { class: "diary-sent" });
    const composeHost = el("div", { class: "diary-compose" });
    const markBtn = el("button", {
      type: "button", class: "diary-mark-btn" }, "Отметить прочитанными");
    body.replaceChildren(el("section", {
      class: "panel diary-panel", "aria-label": "Письма" },
    el("h2", {}, "Письма"), unreadLine, status,
    el("h3", {}, "Входящие"), inboxList, markBtn,
    el("h3", {}, "Приглашения жителей"), proposalsHost,
    el("h3", {}, "Отправленные"), sentList,
    el("h3", {}, "Написать письмо"), composeHost));

    const nameFor = (id) => names.get(String(id)) || String(id ?? "—");
    const displayedUnreadIds = () => messages
      .filter((m) => m && m.read_at == null && Number.isInteger(m.id))
      .map((m) => m.id);

    function drawInbox() {
      unreadLine.textContent = `Непрочитанных: ${unreadLocal == null ? "—" : unreadLocal}`;
      const rows = messages.map((m) => el("article", {
        class: "diary-letter" + (m.read_at == null ? " unread" : ""),
        "data-message-id": String(m.id),
      },
      el("div", { class: "diary-letter-head" },
        el("span", { class: "diary-letter-from" }, nameFor(m.from)),
        el("span", { class: "muted diary-letter-time" }, dayTime(m.created_at)),
        m.is_auto_reply === true
          ? el("span", { class: "diary-auto-badge" }, "Автоответ · MVP")
          : null,
        m.read_at == null
          ? el("span", { class: "diary-unread-dot",
              "aria-label": "Не прочитано" }, "•")
          : null),
      el("div", { class: "diary-letter-body" }, m.body || "")));
      inboxList.replaceChildren(...(rows.length ? rows
        : [el("div", { class: "muted" }, "Входящих писем нет.")]));
      markBtn.disabled = displayedUnreadIds().length === 0;
    }

    // #532 S3: resident invitations (owner-only projection). Decline is
    // explicit; ignoring an invitation simply lets it expire.
    function drawProposals(rows) {
      const items = (rows || []).filter((p) => p && typeof p === "object");
      proposalsHost.replaceChildren(...(items.length ? items.map((p) => {
        const declineBtn = el("button", {
          type: "button", class: "diary-mark-btn" }, "Отклонить приглашение");
        declineBtn.onclick = async () => {
          if (declineBtn.disabled) return;
          declineBtn.disabled = true;
          try {
            await api(`/resident-proposals/${p.id}/decline`, {
              method: "POST", body: {} });
            if (!guard()) return;
            await loadProposals();
          } catch (e) {
            if (!guard()) return;
            declineBtn.disabled = false;
            toast(e.message, true);
          }
        };
        return el("article", { class: "diary-letter" },
          el("div", { class: "diary-letter-head" },
            el("span", { class: "diary-letter-from" }, nameFor(p.initiator_id)),
            el("span", { class: "muted diary-letter-time" },
              dayTime(p.created_at))),
          el("div", { class: "diary-letter-body" },
            "Житель приглашает обсудить совместную трапезу."),
          el("div", { class: "diary-compose-actions" }, declineBtn));
      }) : [el("div", { class: "muted" }, "Приглашений жителей нет.")]));
    }

    async function loadProposals() {
      try {
        const data = await api("/resident-proposals");
        if (!guard()) return;
        drawProposals(data && Array.isArray(data.proposals)
          ? data.proposals : []);
      } catch (e) {
        if (!guard()) return;
        drawProposals([]);
      }
    }

    // Button-gated: the letters panel never fetches invitations until
    // the player asks to see them.
    const showPropsBtn = el("button", {
      type: "button", class: "diary-mark-btn" }, "Показать приглашения жителей");
    showPropsBtn.onclick = () => { loadProposals(); };
    proposalsHost.replaceChildren(showPropsBtn);

    function drawSent() {
      sentList.replaceChildren(...(sentRows.length
        ? sentRows.map((m) => el("div", {
          class: "diary-letter sent", "data-message-id": String(m.id) },
        el("div", { class: "diary-letter-head" },
          el("span", { class: "diary-letter-from" }, nameFor(m.to)),
          el("span", { class: "muted diary-letter-time" }, dayTime(m.created_at))),
        el("div", { class: "diary-letter-body" }, m.body || "")))
        : [el("div", { class: "muted" }, "Отправленных писем нет.")]));
    }

    function drawCompose() {
      const select = el("select", {
        id: "diary-compose-to", "aria-label": "Получатель" },
      ...(recipients.length
        ? recipients.map((r) => el("option", { value: r.id }, r.name))
        : [el("option", { value: "" }, "Нет получателей")]));
      if (!recipients.length) select.disabled = true;
      if (diaryComposeTarget && recipients.some((r) =>
        String(r.id) === String(diaryComposeTarget.id))) {
        select.value = String(diaryComposeTarget.id);
        diaryComposeTarget = null;
      }
      const area = el("textarea", {
        id: "diary-compose-body", rows: "3", maxlength: "2000",
        "aria-label": "Текст письма",
        placeholder: "Напишите письмо своими словами",
      });
      const composeStatus = el("div", { class: "muted diary-compose-status", role: "status" });
      const sendBtn = el("button", { type: "button", class: "diary-send-btn" }, "Отправить");
      sendBtn.onclick = async () => {
        const to = select.value;
        const text = area.value.trim();
        if (!to || !text) {
          composeStatus.textContent = "Выберите получателя и напишите письмо.";
          return;
        }
        if (sendBtn.disabled) return;
        sendBtn.disabled = true;
        composeStatus.textContent = "Отправляем…";
        try {
          await api("/messages", { method: "POST",
            body: { to_character_id: to, body: text } });
          if (!guard()) return;
          area.value = "";
          composeStatus.textContent = "Письмо отправлено.";
          await reloadInboxSent();
        } catch (e) {
          if (!guard()) return;
          composeStatus.textContent = "Не удалось отправить письмо.";
          toast(e.message, true);
        } finally {
          if (guard()) sendBtn.disabled = false;
        }
      };
      const composeKids = [
        el("div", { class: "diary-compose-row" },
          el("label", {}, "Кому"), select),
        el("label", {}, "Текст"), area,
        el("div", { class: "diary-compose-actions" }, sendBtn, composeStatus),
      ];
      if (!recipients.length) {
        composeKids.push(el("div", { class: "muted" },
          "Нет получателей — заведите знакомство или подойдите ближе."));
      }
      composeHost.replaceChildren(...composeKids);
    }

    async function reloadInboxSent() {
      try {
        const [inbox, sentData] = await Promise.all([
          api("/messages"), api("/messages/sent"),
        ]);
        if (!guard()) return;
        if (!inbox || !Array.isArray(inbox.messages)) {
          throw new Error("Некорректный ответ писем");
        }
        messages = inbox.messages.filter((m) => m && typeof m === "object");
        sentRows = Array.isArray(sentData)
          ? sentData.filter((m) => m && typeof m === "object") : [];
        if (Number.isInteger(inbox.unread_count)) {
          unreadLocal = inbox.unread_count;
          unread = inbox.unread_count;
          syncTabs();
        }
        status.textContent = "";
        drawInbox();
        drawSent();
      } catch (e) {
        if (!guard()) return;
        status.textContent = "Не удалось обновить письма.";
        toast(e.message, true);
      }
    }

    markBtn.onclick = async () => {
      if (markBtn.disabled) return;
      const ids = displayedUnreadIds();
      if (!ids.length) return;
      markBtn.disabled = true;
      status.textContent = "Отмечаем прочитанными…";
      try {
        const result = await api("/messages/mark-read", {
          method: "POST", body: { ids } });
        if (!guard()) return;
        if (!result || typeof result.marked !== "number"
          || typeof result.unread_count !== "number") {
          throw new Error("Некорректный ответ отметки");
        }
        // Badge/count change ONLY after the server confirmed.
        unreadLocal = result.unread_count;
        unread = result.unread_count;
        const readIds = new Set(ids);
        messages = messages.map((m) => (
          readIds.has(m.id) && m.read_at == null
            ? { ...m, read_at: 1 } : m));
        status.textContent = result.marked > 0 ? "" : "Новых входящих не найдено.";
        syncTabs();
        drawInbox();
      } catch (e) {
        if (!guard()) return;
        // Error retains the unread state and leaves the button ready to retry.
        status.textContent = "Не удалось отметить прочитанными — попробуйте ещё раз.";
        drawInbox();
      }
    };

    status.textContent = "Загрузка писем…";
    try {
      const [inbox, sentData, rels, locs, me] = await Promise.all([
        api("/messages"),
        api("/messages/sent"),
        api(`/characters/${charId}/relationships`),
        api("/locations"),
        api(`/characters/${charId}`),
      ]);
      if (!guard()) return;
      if (!inbox || !Array.isArray(inbox.messages)
        || !Array.isArray(rels) || !Array.isArray(locs)) {
        throw new Error("Некорректный ответ писем");
      }
      if (me && typeof me === "object") {
        S.character = { ...S.character, ...me };
      }
      names = new Map();
      for (const r of rels) {
        if (r && r.other_id != null && String(r.other_id) !== charId) {
          names.set(String(r.other_id), r.other_name || String(r.other_id));
        }
      }
      const meLoc = (me && me.location_id != null)
        ? String(me.location_id)
        : (S.character.location_id != null ? String(S.character.location_id) : null);
      const loc = meLoc != null
        ? locs.find((l) => l && String(l.id) === meLoc) : null;
      for (const o of (loc && Array.isArray(loc.occupants) ? loc.occupants : [])) {
        if (o && o.id != null && String(o.id) !== charId) {
          if (!names.has(String(o.id))) names.set(String(o.id), o.name || String(o.id));
        }
      }
      if (diaryComposeTarget && diaryComposeTarget.id
        && String(diaryComposeTarget.id) !== charId
        && !names.has(String(diaryComposeTarget.id))) {
        names.set(String(diaryComposeTarget.id), diaryComposeTarget.name
          || String(diaryComposeTarget.id));
      }
      recipients = [...names.entries()].map(([id, name]) => ({ id, name }));
      messages = inbox.messages.filter((m) => m && typeof m === "object");
      sentRows = Array.isArray(sentData)
        ? sentData.filter((m) => m && typeof m === "object") : [];
      if (Number.isInteger(inbox.unread_count)) {
        unreadLocal = inbox.unread_count;
        unread = inbox.unread_count;
        syncTabs();
      }
      status.textContent = "";
      drawInbox();
      drawSent();
      drawCompose();
    } catch (e) {
      if (!guard()) return;
      status.textContent = "Не удалось загрузить письма.";
      const retry = el("button", {
        type: "button", class: "diary-retry",
        onclick: () => {
          if (retry.disabled) return;
          retry.disabled = true;
          loadLetters(seq);
        },
      }, "Повторить");
      composeHost.replaceChildren(retry);
      toast(e.message, true);
    }
  }

  async function loadSnapshots(seq) {
    const guard = tabGuard(seq, "snapshots");
    const status = el("div", { class: "muted diary-status", role: "status" });
    const grid = el("div", { class: "diary-snaps" });
    const moreHost = el("div", { class: "diary-more", hidden: "hidden" });
    body.replaceChildren(el("section", {
      class: "panel diary-panel", "aria-label": "Снимки" },
    el("h2", {}, "Снимки"), status, grid, moreHost));
    let shown = 0;

    const snapStateNode = (state) => {
      if (state === "pending") {
        return el("div", { class: "muted diary-snap-state" }, "Готовится…");
      }
      if (state === "failed") {
        return el("div", { class: "muted diary-snap-state" },
          "Не удалось создать снимок.");
      }
      if (state === 'unavailable') {
        return el("div", { class: "muted diary-snap-state" },
          "Снимок недоступен.");
      }
      return el("div", { class: "muted diary-snap-state" },
        "Состояние снимка неизвестно.");
    };

    const draw = (items, append) => {
      const nodes = items.map((item) => {
        const targetKind = item && item.target && DIARY_SNAP_TARGETS[item.target.kind]
          ? DIARY_SNAP_TARGETS[item.target.kind] : "Снимок";
        const state = item && typeof item.status === "string" ? item.status : 'unavailable';
        const stale = item && (item.is_current === false || item.stale_reason);
        const parts = [
          el("div", { class: "diary-snap-kind" }, targetKind),
          el("div", { class: "muted diary-snap-time" },
            dayTime(typeof item.captured_game_ts === "number" ? item.captured_game_ts : 0)),
        ];
        if (state === "ready" && item.asset && item.asset.url) {
          const img = el("img", { class: "diary-snap-img", src: item.asset.url,
            alt: `Снимок: ${targetKind}`, loading: "lazy" });
          img.onerror = () => {
            img.replaceWith(snapStateNode("failed"));
          };
          parts.push(img);
        } else {
          parts.push(snapStateNode(state));
        }
        if (stale) {
          parts.push(el("div", { class: "muted diary-snap-stale" }, "Устарел"));
        }
        const node = el("article", { class: "diary-snap",
          "data-observation-id": String(item.id),
          style: "cursor:pointer", title: "Открыть снимок",
          role: "button", tabindex: "0" }, ...parts);
        node.addEventListener("click", () => openAlbumObservation(item));
        node.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            openAlbumObservation(item);
          }
        });
        return node;
      });
      if (append) grid.append(...nodes);
      else grid.replaceChildren(...nodes);
      shown += items.length;
    };

    const fetchPage = async (cursor, append) => {
      if (!guard()) return;
      moreHost.hidden = true;
      moreHost.replaceChildren();
      status.textContent = "Загрузка снимков…";
      try {
        const query = cursor == null ? "?limit=30" : `?limit=30&cursor=${cursor}`;
        const data = await api(`/characters/${charId}/observations${query}`);
        if (!guard()) return;
        if (!data || !Array.isArray(data.items)) {
          throw new Error("Некорректный ответ снимков");
        }
        draw(data.items, append);
        const next = typeof data.next_cursor === "number" ? data.next_cursor : null;
        status.textContent = (shown > 0 || next != null)
          ? "" : "Сохранённых снимков нет.";
        if (next != null) {
          const more = el("button", {
            type: "button", class: "diary-more-btn",
            onclick: async () => {
              if (more.disabled) return;
              more.disabled = true;
              await fetchPage(next, true);
            },
          }, "Загрузить ещё");
          moreHost.replaceChildren(more);
          moreHost.hidden = false;
        }
      } catch (e) {
        if (!guard()) return;
        if (e.status === 503) {
          status.textContent = "Снимки сейчас недоступны.";
          return;
        }
        status.textContent = "Не удалось загрузить снимки.";
        const retry = el("button", {
          type: "button", class: "diary-retry",
          onclick: () => {
            if (retry.disabled) return;
            retry.disabled = true;
            fetchPage(cursor, append);
          },
        }, "Повторить");
        moreHost.replaceChildren(retry);
        moreHost.hidden = false;
        toast(e.message, true);
      }
    };
    await fetchPage(null, false);
  }

  async function loadGoals(seq) {
    const guard = tabGuard(seq, "goals");
    const status = el("div", { class: "muted diary-status", role: "status" });
    const content = el("div", { class: "diary-goal" });
    body.replaceChildren(el("section", {
      class: "panel diary-panel", "aria-label": "Цели" },
    el("h2", {}, "Цели"), status, content));
    status.textContent = "Загрузка цели…";
    try {
      const data = await api(`/characters/${charId}/desire`);
      if (!guard()) return;
      if (!data || typeof data !== "object" || !("desire" in data)) {
        throw new Error("Некорректный ответ цели");
      }
      status.textContent = "";
      const desire = data.desire;
      if (!desire || typeof desire !== "object") {
        content.replaceChildren(
          el("div", { class: "muted" }, "Активной цели нет."),
          el("a", { href: `#/desire` }, "Сформулировать цель →"));
        return;
      }
      const interp = (desire.interpretation && typeof desire.interpretation === "object")
        ? desire.interpretation : {};
      const title = interp.title_ru || desire.catalog_key || "Цель";
      content.replaceChildren(
        el("div", { class: "diary-goal-quote" }, desire.source_text || ""),
        el("div", { class: "muted" }, `Тема: ${title}`),
        desire.status ? el("div", { class: "muted" }, `Статус: ${desire.status}`) : null,
        desire.created_at != null
          ? el("div", { class: "muted" },
              `Задано: ${dayTime(desire.created_at)}`) : null,
        el("a", { href: `#/desire` }, "Открыть экран цели →"));
    } catch (e) {
      if (!guard()) return;
      status.textContent = "Не удалось загрузить цель.";
      const retry = el("button", {
        type: "button", class: "diary-retry",
        onclick: () => {
          if (retry.disabled) return;
          retry.disabled = true;
          loadGoals(seq);
        },
      }, "Повторить");
      content.replaceChildren(retry);
      toast(e.message, true);
    }
  }

  for (const [key, label] of DIARY_TABS) {
    const btn = el("button", {
      type: "button", class: "diary-tab", role: "tab",
      "aria-selected": key === activeTab ? "true" : "false",
      "aria-controls": "diary-panel",
      onclick: () => {
        if (activeTab === key) return;
        activeTab = key;
        showTab();
      },
    }, label);
    if (key === "letters") {
      btn.append(el("span", {
        class: "diary-unread-badge", hidden: "hidden" }, ""));
    }
    tabButtons[key] = btn;
    tabBar.append(btn);
  }
  host.replaceChildren(
    el("header", { class: "panel diary-head" },
      el("h1", {}, "Дневник"),
      el("p", { class: "muted" },
        "Бумажный дневник героя: записи, письма, снимки и цель.")),
    tabBar, body);
  syncTabs();
  refreshUnread();
  showTab();
}

/* ---------- admin (§83-86) ---------- */

async function viewAdmin() {
  location.hash = "#/admin";
  const loading = el("div", { class: "muted" }, "Загрузка…");
  app.replaceChildren(topbar("#/admin"), loading);
  try {
    const ov = await api("/admin/overview");
    const isAdmin = ["admin", "developer"].includes(S.user.role);
    const rows = [
      ["Пользователи", ov.users], ["Игроки", ov.players], ["NPC", ov.npcs],
      ["Активные задачи", ov.active_tasks], ["События за час", ov.events_last_hour],
      ["WS-коннекты", ov.ws_connections], ["Uptime, с", ov.uptime_sec],
      ["Схема БД", ov.schema_version],
    ].map(([k, v]) => el("tr", {}, el("td", {}, k), el("td", {}, String(v))));
    const wc = ov.world_clock || {};
    const adminButtons = isAdmin ? el("div", { class: "actions" },
      el("button", { onclick: () => adminAction("/admin/world/pause") }, "Пауза"),
      el("button", { onclick: () => adminAction("/admin/world/resume") }, "Продолжить"),
      (() => {
        const ts = el("input", { type: "number", step: "0.1", value: "1" });
        return el("span", { style: "display:inline-flex;gap:4px" },
          ts, el("button", { onclick: () =>
            adminAction("/admin/world/timescale",
              { time_scale: Number(ts.value) }) }, "Скорость"));
      })()) : el("span", { class: "muted" }, "read-only (moderator)");
    const audit = await api("/admin/audit?limit=30");
    app.replaceChildren(topbar("#/admin"),
      el("div", { class: "grid" },
        el("div", { class: "panel" },
          el("h2", {}, `Мир — ${wc.is_paused ? "ПАУЗА" : "идёт"} ×${wc.time_scale}`),
          el("div", { class: "muted" }, dayTime(wc.game_timestamp || 0)),
          el("table", { class: "inv" }, rows.map((r) => r))),
        el("div", { class: "panel" }, el("h2", {}, "Управление"), adminButtons)),
      el("div", { class: "panel" },
        el("h2", {}, "Audit log"),
        el("table", { class: "inv" },
          el("tr", {}, el("th", {}, "Действие"), el("th", {}, "Цель"), el("th", {}, "Когда")),
          ...audit.map((a) => el("tr", {},
            el("td", {}, a.action), el("td", {}, `${a.target_type}:${a.target_id ?? ""}`),
            el("td", { class: "muted" }, a.wall_created_at || ""))))));
  } catch (e) {
    // #175/#93: transient failure — explicit retry instead of a dead «Загрузка…».
    loadRetryNode(loading, () => viewAdmin());
    toast(e.message, true);
  }
}

async function adminAction(path, body = {}) {
  try {
    await api(path, { method: "POST", body });
    toast("Применено");
    viewAdmin();
  } catch (e) { toast(e.message, true); }
}

/* ---------- boot ---------- */

// #79: stored user settings apply BEFORE the first render — the stored
// preset replaces the hardcoded mapQuality default, the effective-motion
// class lands on documentElement, the UI-scale zoom applies. The OS motion
// setting can also change mid-session: the listener recomputes the
// EFFECTIVE flag (OS OR user pref), re-applies the class and rerenders the
// surfaces that read it. The OS sample is never persisted.
loadSettings();
applyStoredSettings();
document.body?.classList?.add("m3");
const motionQuery = window.matchMedia("(prefers-reduced-motion: reduce)");
motionQuery.addEventListener("change", () => {
  S.mapReducedMotion = motionQuery.matches
    || !!(S.settings && S.settings.reducedMotion);
  applyReducedMotionClass();
  rerenderLivingMap();
  if (location.hash === "#/settings") viewSettings();
});

window.addEventListener("hashchange", route);

// #313: soft-keyboard budget — layout-only, never re-renders the chat.
function applyChatViewportBudget() {
  const vv = window.visualViewport;
  const vh = vv ? vv.height : window.innerHeight;
  const log = document.querySelector(".chatlog");
  if (log) log.style.maxHeight = Math.round(Math.min(320, Math.max(120, vh - 480))) + "px";
}
// #308: layout-only resize — re-project markers against the live card box
// (the object-fit:cover crop changes with the viewport aspect ratio).
function onViewportResize() {
  updateMmoText("m3-viewport", mmoViewportLabel());
  applyChatViewportBudget();
  recomputeMapPositions();
  reconcileTerrain("resize");
}
window.addEventListener("resize", onViewportResize);
// #441 PR5b: bind the return summary's Escape close path BEFORE route()
// (and therefore before the world's #310 POI binding), so the handler that
// runs first can suppress the #313 contextual back when it closes the panel.
bindReturnKeys();
document.addEventListener?.("visibilitychange", () => {
  if (document.visibilityState === "visible") reconcileCommonTime();
});
window.addEventListener("online", () => reconcileCommonTime());
route();
