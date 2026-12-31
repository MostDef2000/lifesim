/* R4 (#502): session-owned live-event session controller.
   Extracted from backend/app/web/app.js (#311 lineage): ONE owner of the
   live event transport (WS connect/hello/reconnect + 5s REST poll), the
   cursor, the boot replay gate, the in-flight poll flight and the committed
   event batches. The entry keeps only thin adapters — the worldFeedController
   binding, the pollEvents() adapter, and the app-level callbacks the factory
   receives (refreshSnapshot, onCommittedEvents, onConnectionChange,
   onReconnect). The controller never submits commands.
   Dependency direction (R2/R4): entry -> session; this module imports no
   DOM helper, reads no game UI and touches no DOM until an injected callback
   does. */
"use strict";

// Factory-bound runtime context (one controller per page document; the
// module is evaluated once per document/sandbox context).
let S = null;
let api = null;
let onConnectionChange = null;
let onReconnect = null;
let onCommittedEvents = null;
let refreshSnapshot = null;

export function createSessionController(options) {
  S = options.data;
  api = options.api;
  onConnectionChange = options.onConnectionChange || (() => {});
  onReconnect = options.onReconnect || (() => {});
  onCommittedEvents = options.onCommittedEvents || (() => {});
  refreshSnapshot = options.refreshSnapshot || (async () => {});
  worldFeedDisposed = false;
  worldFeedRunning = false;
  worldFeedToken = null;
  worldFeedNavGen = 0;
  worldFeedListeners = new Set();
  worldFeedViewDisposer = null;
  if (worldFeedReconnectTimer) { clearTimeout(worldFeedReconnectTimer); worldFeedReconnectTimer = null; }
  worldFeedPollFlight = null;
  worldFeedInitialPollDone = false;
  return {
    start: worldFeedStart,
    subscribe: worldFeedSubscribe,
    stop: worldFeedTeardown,
    teardown: worldFeedTeardown,
    onRoute: worldFeedOnRoute,
    attachView: worldFeedAttachView,
    initialPoll: worldFeedInitialPoll,
    poll: pollEvents,
    getSnapshot: () => S.world,
    getEvents: () => S.feed,
    isCurrent: worldFeedFlightCurrent,
    dispose: worldFeedDispose,
  };
}

// #311: module-local controller metadata.
let worldFeedRunning = false;
let worldFeedToken = null;  // { userRef, charId, generation } — user OBJECT identity
let worldFeedGeneration = 0;
let worldFeedNavGen = 0;  // advanced by onRoute(); stale-timer/flight checks
let worldFeedListeners = new Set();
let worldFeedViewDisposer = null;
let worldFeedReconnectTimer = null;
let worldFeedPollFlight = null;  // { controller, userRef, charId, navGen }
let worldFeedInitialPollDone = false;
let worldFeedDisposed = false;  // #502 D1: dispose() is final (no restart)

// #311: a poll flight may commit only while it is still the current one —
// the controller running, the same session token, the same navigation
// generation, and still the registered flight (a teardown aborts + clears).
// #502 D3: the currency check also pins the live session/character identity,
// so a stale poll flight's 401 can never deauthenticate the current session.
function worldFeedFlightCurrent(flight) {
  return worldFeedRunning && worldFeedToken
    && worldFeedPollFlight === flight
    && worldFeedToken.userRef === flight.userRef
    && worldFeedToken.charId === flight.charId
    && flight.navGen === worldFeedNavGen
    && S.user === flight.userRef
    && !!S.character && S.character.id === flight.charId;
}

// #311: publish a committed batch to the listeners. One bad listener must
// never break the feed — exceptions are isolated per listener.
function worldFeedPublishAll(fresh) {
  for (const listener of [...worldFeedListeners]) {
    try { listener(fresh); } catch (e) { /* isolated: the feed outlives it */ }
  }
}

function worldFeedSubscribe(listener) {
  if (!worldFeedRunning || typeof listener !== "function") return () => {};
  worldFeedListeners.add(listener);
  return () => { worldFeedListeners.delete(listener); };
}

function worldFeedDetachView() {
  if (worldFeedViewDisposer) { worldFeedViewDisposer(); worldFeedViewDisposer = null; }
}

function worldFeedAttachView(listener) {
  worldFeedDetachView();
  worldFeedViewDisposer = worldFeedSubscribe(listener);
}

// #311: the tracked, token-checked reconnect timer (replaces the untracked
// setTimeout in ws.onclose). The callback re-checks the session token, the
// controller GENERATION, and the navigation generation — a timer armed
// before a teardown/restart cycle or a navigation must never open a socket
// for a newer context.
function armReconnect(delay) {
  if (worldFeedReconnectTimer) clearTimeout(worldFeedReconnectTimer);
  const armedNavGen = worldFeedNavGen;
  const armedGeneration = worldFeedGeneration;
  worldFeedReconnectTimer = setTimeout(() => {
    worldFeedReconnectTimer = null;
    if (!worldFeedRunning || !worldFeedToken) return;  // session torn down
    if (armedGeneration !== worldFeedGeneration) return;  // #311: a teardown/restart cycle invalidated this timer
    if (armedNavGen !== worldFeedNavGen) return;  // stale navigation — onRoute re-arms
    if (S.ws) return;  // a socket already exists
    connectWs();
  }, delay);
}

// #311: identity-reconciled, idempotent start — running for the same
// identity is a no-op (no second WS, no second interval, no poll re-arm);
// a different identity tears down destructively and starts fresh.
function worldFeedStart(sessionCtx) {
  if (worldFeedDisposed) return;
  const userRef = sessionCtx && sessionCtx.userRef ? sessionCtx.userRef : S.user;
  const charId = sessionCtx && sessionCtx.charId !== undefined
    ? sessionCtx.charId : (S.character ? S.character.id : null);
  if (!userRef) return;
  if (worldFeedRunning && worldFeedToken
    && worldFeedToken.userRef === userRef
    && worldFeedToken.charId === charId) return;
  if (worldFeedRunning) worldFeedTeardown();
  worldFeedRunning = true;
  worldFeedGeneration += 1;
  worldFeedToken = { userRef, charId, generation: worldFeedGeneration };
  connectWs();
  if (!S.pollTimer) S.pollTimer = setInterval(pollEvents, 5000);  // #161: never stack a second poll loop
}

// #311: the ONE-TIME session bootstrap poll — fired by the WORLD view only.
// A place/chat cold entry starts the transport (WS + interval) but must not
// add the poll's /world refresh on top of its own load (m269 S10: a place
// cold boot keeps its single /world fetch). Once per session — navigation
// never re-arms it; a teardown (logout/401/character switch) re-arms it for
// the next session.
function worldFeedInitialPoll() {
  if (worldFeedInitialPollDone) return;
  worldFeedInitialPollDone = true;
  pollEvents();
}

// #311: destructive teardown — invalidate the token and every listener,
// close the WS, cancel the reconnect + hello-deadline timers, abort the
// in-flight poll, reset the stream + liveness state (logout / 401 /
// character switch / resetGameUiContext all land here).
function worldFeedTeardown() {
  worldFeedRunning = false;
  worldFeedToken = null;
  worldFeedListeners.clear();
  worldFeedDetachView();
  if (worldFeedReconnectTimer) { clearTimeout(worldFeedReconnectTimer); worldFeedReconnectTimer = null; }
  if (worldFeedPollFlight) {
    if (worldFeedPollFlight.controller) {
      worldFeedPollFlight.controller.abort();  // a deferred poll must resolve into nothing
    }
    worldFeedPollFlight = null;
  }
  worldFeedReleasePollBusy();  // #502 D4: teardown clears the busy latch too
  if (S.pollTimer) { clearInterval(S.pollTimer); S.pollTimer = null; }
  if (S.helloDeadline) { clearTimeout(S.helloDeadline); S.helloDeadline = null; }  // #258: a stopped feed's hello deadline must never fire
  if (S.ws) {
    const w = S.ws;
    S.ws = null;
    w.onclose = null; w.onmessage = null; w.onopen = null;  // #161: detach BEFORE close — the old socket's async onclose must not stomp a newer socket's state
    S.wsCursorSent = false;  // #179: the #161 detach means onclose never fires for this socket — re-arm the handshake flag here so the next connection re-declares its cursor
    try { w.close(); } catch (e) { /* already closed */ }
  }
  S.feed = [];
  S.cursor = 0;
  S.feedInit = "pending";
  S.feedFetched = false;
  S.bootCursor = Infinity;  // #177: back to "no live events until proven"
  S.wsTries = 0;
  S.connLost = false;
  S.pollFails = 0;
  onConnectionChange("reset");
  worldFeedInitialPollDone = false;
}

// #311: navigation dispatch — detach the view subscription, reconcile the
// identity (a session change tears down destructively), and keep the
// transport running across screens. A pending reconnect timer is stale
// after this dispatch (its callback is navGen-checked), so a fresh one is
// armed while the socket is down and tries remain.
function worldFeedOnRoute() {
  worldFeedNavGen += 1;
  worldFeedDetachView();
  const userRef = S.user;
  const charId = S.character ? S.character.id : null;
  if (worldFeedRunning && worldFeedToken
    && (worldFeedToken.userRef !== userRef || worldFeedToken.charId !== charId)) {
    worldFeedTeardown();
    return;
  }
  if (worldFeedRunning && !S.ws && S.wsTries >= 1 && S.wsTries <= 3) {
    armReconnect(2000 * S.wsTries);  // clears the stale timer first
  }
}

// #502 D4: the shared busy-latch release. Teardown forces it; the poll's
// finally calls it only while its own registered flight is still current.
function worldFeedReleasePollBusy() {
  S.pollBusy = false;
}

// #502 D1: final dispose — tear down and refuse any later start().
function worldFeedDispose() {
  worldFeedTeardown();
  worldFeedDisposed = true;
}

// #258: the 5s hello window — a fresh page session waits for the WS hello
// (snapshot tail) before trusting the socket; if it never arrives, the
// hello-less socket is retired FIRST and the REST fallback takes over for
// the rest of the page session. The timer is socket-scoped: the callback
// re-checks socket identity, so a stale timer can never close/clear a
// replacement socket or resurrect a stopped feed.
function armHelloDeadline(ws) {
  if (S.feedInit !== "pending") return;  // init settled — no deadline needed
  if (S.helloDeadline) clearTimeout(S.helloDeadline);
  S.helloDeadline = setTimeout(() => {
    S.helloDeadline = null;
    if (S.feedInit !== "pending" || S.ws !== ws) return;  // stale timer or init settled elsewhere
    // Retire the hello-less socket FIRST (detach before close, mirroring
    // stopFeed — its async onclose must not fire or schedule a reconnect),
    // then enable the REST fallback.
    ws.onclose = null; ws.onmessage = null; ws.onopen = null;
    if (S.ws === ws) S.ws = null;
    S.wsCursorSent = false;  // detached socket: onclose will not re-arm — do it here (same as stopFeed)
    try { ws.close(); } catch (e) { /* already closed */ }
    S.feedInit = "rest";  // permanent for this page session
  }, 5000);
}

async function pollEvents() {
  if (S.pollBusy) return;  // #161: a view re-render must not double-fire the poll
  S.pollBusy = true;
  // #311: the poll flight — the token every post-await guard re-checks, so
  // a tick deferred across a navigation or a session teardown commits
  // nothing; the AbortController lets the teardown cancel the held request.
  // The controller is defensive (same tolerance as the #312 scene flight):
  // an environment without AbortController still gets a fully working poll
  // — the token checks alone discard stale flights — and a constructor
  // failure here must never wedge the busy flag (the creation sits BEFORE
  // the try on purpose, so it cannot be mistaken for a poll failure).
  let controller = null;
  try { controller = new AbortController(); } catch (e) { controller = null; }
  const flight = {
    controller,
    userRef: S.user,
    charId: S.character ? S.character.id : null,
    navGen: worldFeedNavGen,
  };
  worldFeedPollFlight = flight;
  try {
    await pollEventsFeed();
    if (!worldFeedFlightCurrent(flight)) return;  // #311: stale flight — commit nothing
    // #502 D8: the authoritative refresh stays in app.js behind the
    // refreshSnapshot(flight, guardedRead) adapter — the same guarded-read
    // ordering and monotonic timestamps, no extra clock interval.
    await refreshSnapshot(flight, () => worldFeedFlightCurrent(flight));
    if (!worldFeedFlightCurrent(flight)) return;  // #311: stale flight
    // #175: a full refresh succeeded — the server is reachable again. Clear
    // the failure streak; if the banner was up, drop it and say so once.
    if (S.connLost) {
      S.connLost = false;
      onConnectionChange("recovered");
    }
    S.pollFails = 0;
  } catch (e) {
    // #175: consecutive poll failures are the liveness oracle (WS closes are
    // routine on navigation and never drive the banner) — the 2nd failure in
    // a row surfaces the persistent connection banner. Errors stay otherwise
    // unlogged (same quiet-catch semantics as before, now with a signal).
    // #311: a stale/aborted flight is not a liveness signal — no failure mark.
    if (!worldFeedFlightCurrent(flight)) return;
    S.pollFails += 1;
    if (S.pollFails >= 2 && !S.connLost) {
      S.connLost = true;
      onConnectionChange("lost");
    }
  } finally {
    if (worldFeedPollFlight === flight) {
      worldFeedPollFlight = null;
      worldFeedReleasePollBusy();
    }
  }
}

// #502 D7: the ONE shared batch-commit helper. Every accepted event id is
// added to the seen set IMMEDIATELY (so intra-batch duplicates publish
// once); the REST/WS call sites keep their own cursor/replay distinctions.
function worldFeedCommitBatch(events, seen) {
  const fresh = [];
  for (const e of events) {
    if (seen.has(e.id)) continue;
    seen.add(e.id);
    fresh.push(e);
  }
  return fresh;
}

// #139: WS is the live channel while connected; the REST events fetch is
// the fallback for when the socket is down (resumes automatically next tick).
// The A2 world-state refresh above keeps running on every tick either way —
// only the events fetch is skipped while the socket is the live channel.
async function pollEventsFeed() {
  // #258: while the page session waits for the WS hello, suppress ONLY the
  // events REST fetch — the world/map/task refresh in pollEvents keeps
  // running every tick, and hello is never awaited here. The deadline in
  // armHelloDeadline settles the init (hello -> "done", expiry -> "rest").
  if (S.feedInit === "pending") return;
  if (S.ws && S.ws.readyState === 1) return;
  const requested = S.cursor;  // #258: snapshot the requested position — a WS batch may advance S.cursor while this fetch is in flight
  // #311: the feed-owned GET rides the poll flight — the abort signal lets a
  // teardown cancel the held request, and the feedPoll metadata (the flight
  // OBJECT itself: userRef + charId + navGen) lets api() exempt a STALE
  // flight's 401 from the global fail-closed deauth — stale by identity OR
  // by currency (superseded tick / teardown / navigation). The signal rides
  // only when the flight actually carries a controller (the defensive
  // creation may yield null — token checks still apply).
  const flight = worldFeedPollFlight;
  const feedPollOpts = flight ? { feedPoll: flight } : {};
  if (flight && flight.controller) feedPollOpts.signal = flight.controller.signal;
  const data = await api(`/world/events?since=${requested}`, feedPollOpts);
  // #311: a poll deferred across a navigation/session change commits nothing.
  if (flight && !worldFeedFlightCurrent(flight)) return;
  const events = Array.isArray(data) ? data : (data.events || []);
  if (events.length) {
    // #258: never lower a cursor the WS already advanced while we awaited.
    S.cursor = Math.max(S.cursor, events[events.length - 1].id);
    // #139: the REST cursor path can re-fetch on a missed ack — push and
    // render only events not already buffered (dedup by id).
    const seen = new Set(S.feed.map(e => e.id));
    const fresh = worldFeedCommitBatch(events, seen);
    if (fresh.length) {
      S.feed.push(...fresh);
      // #311: the feed-box render + island preview moved OUT of the
      // transport into the view listeners (worldFeedPublishAll) — the
      // transport is view-agnostic now.
      worldFeedPublishAll(fresh);
      // #502 D1: the transport commits the batch to S.feed and publishes it;
      // the app-level reactions (task rechecks + the ungated REST arrival
      // hook) live in app.js behind onCommittedEvents.
      onCommittedEvents(fresh, "rest");
    }
    // #177: the replay boundary is captured from the REST RESPONSE, not
    // from `fresh` — the first WS batch (same ids, server replays from
    // cursor 0) can win the race and empty the dedup set, but the response
    // still defines where replay ends. `events` is bounded by the server
    // limit (100), so the spread is safe.
    if (S.bootCursor === Infinity) {
      S.bootCursor = Math.max(...events.map((e) => e.id));
    }
  } else if (S.cursor === 0) {
    // #177: fresh world with no events yet — everything from id 1 on is
    // live; the boundary is zero.
    S.bootCursor = 0;
  }
  // #179: a completed REST fetch proves S.cursor is defined — arm the WS
  // cursor handshake (one per connection; re-armed in ws.onclose).
  // #258: a successful REST fill is ONE init source, not the only one —
  // the hello path (feedInit "done") settles the init before this runs.
  S.feedFetched = true;
  sendWsCursor();
}

// #179/#258: tell the server where our event stream should start — the
// hello already gives a fresh boot a bounded window at the snapshot tail
// (tail-100); this declaration re-anchors RECONNECTS at the live cursor.
// One handshake per connection: re-armed in ws.onclose, armed once init
// has defined S.cursor (hello tail or first REST events fetch).
function sendWsCursor() {
  if (!S.feedFetched || S.wsCursorSent) return;
  if (!S.ws || S.ws.readyState !== 1) return;
  try { S.ws.send(JSON.stringify({ type: "cursor", id: S.cursor })); S.wsCursorSent = true; } catch (e) { /* closing */ }
}

function parseJsonOrNull(raw) {
  try { return JSON.parse(raw); } catch (e) { return null; }
}

function connectWs() {
  if (!S.user || S.ws) return;
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.onmessage = (msg) => {
    try {
      const data = parseJsonOrNull(msg.data);
      if (!data) return;
      // #258: the hello carries the per-world snapshot tail — handle it
      // BEFORE any events frame, only while init is still pending. The
      // stream starts 100 events below the tail; the boot replay marker is
      // the TAIL itself. A late hello (init already settled) or one with a
      // garbage cursor is ignored — reconnect handshake semantics (#179).
      if (data.type === "hello" && S.feedInit === "pending"
          && Number.isSafeInteger(data.cursor) && data.cursor >= 0) {
        S.cursor = Math.max(0, data.cursor - 100);
        S.bootCursor = data.cursor;  // the TAIL, not the window start
        S.feedFetched = true;
        S.feedInit = "done";
        if (S.helloDeadline) { clearTimeout(S.helloDeadline); S.helloDeadline = null; }
        sendWsCursor();
      }
      if (data.type === "events" && data.events) {
        for (const ev of data.events) {
          if (ev.id > S.cursor) S.cursor = ev.id;
        }
        // #139: WS can re-deliver around a reconnect — push and render only
        // events not already buffered (dedup by id).
        const seen = new Set(S.feed.map(e => e.id));
        const fresh = worldFeedCommitBatch(data.events, seen);
        if (fresh.length) {
          S.feed.push(...fresh);
          // #311: the feed-box render + island preview moved OUT of the
          // transport into the view listeners (worldFeedPublishAll) — the
          // frame handler is view-agnostic now.
          worldFeedPublishAll(fresh);
          // #502 D1: the transport commits the batch to S.feed and publishes
          // it; the app-level WS reactions (#304 rechecks + the #262 live
          // gate) live in app.js behind onCommittedEvents.
          onCommittedEvents(fresh, "ws");
        }
      }
    } catch (e) { /* ignore malformed */ }
  };
  ws.onclose = () => {
    S.wsTries += 1;
    if (S.ws === ws) S.ws = null;  // #161: only clear the reference while this socket is still the current one (no stomp)
    S.wsCursorSent = false;  // #179: the next connection re-handshakes with the current S.cursor
    // #258: socket-scoped deadline cleanup — this socket died without a
    // hello, so its deadline timer is dead weight. Clearing the slot is
    // safe: a replacement socket can only exist after this handler (or
    // stopFeed) removed THIS one, and the deadline callback re-checks
    // socket identity anyway — a stale timer never closes/clears a
    // replacement socket.
    if (S.helloDeadline) { clearTimeout(S.helloDeadline); S.helloDeadline = null; }
    if (S.feedInit === "pending") {
      // #258: connect failure before hello — the REST fallback is
      // permanent for this page session (never reset by navigation).
      S.feedInit = "rest";
    }
    if (S.wsTries <= 3) armReconnect(2000 * S.wsTries);  // #311: tracked, token+navGen-checked reconnect
    /* иначе остаётся polling */
  };
  ws.onopen = () => { S.wsTries = 0; sendWsCursor(); };
  if (S.wsTries > 0) ws.addEventListener?.("open", () => {
    if (S.ws === ws) onReconnect();
  });
  S.ws = ws;
  armHelloDeadline(ws);  // #258: the 5s hello window starts when the connect is initiated
}
