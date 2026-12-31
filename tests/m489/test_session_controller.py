"""#502 (R4) — session-controller acceptance matrix.

Runs the REAL production ``backend/app/web/app.js`` + the R4 session module
(``backend/app/web/session-controller.js``) inside the shared #307 Node-vm
journey harness (boot included; no product logic mocked or reimplemented).
Every behavioral assertion is on an observable fact (fetch log, WS log, timer
map, rendered DOM, S / controller state); the census test pins the single
owner over the two source files.

Approved behaviour under test (work order + design-decisions.md D1-D11):

@gherkin
Feature: One session owner for transport, subscriptions and privacy
  Scenario: 20 navigation cycles keep the resource envelope bounded
    Given a booted world session
    When the player cycles map -> place -> chat (local tab) -> inventory -> map 20 times
    Then exactly one poll interval exists and its id never changes
    And at most one WebSocket was ever concurrently open
    And the resource envelope after the last cycle equals the first cycle

  Scenario: Logout tears everything down
    Given a booted session with an active local-chat channel
    When the session is torn down (resetGameUiContext)
    Then zero intervals remain, the socket is closed and null
    And advancing timers opens no new socket
    And the feed/cursor/replay gate are reset

  Scenario: An interrupted command after backend commit recovers with one record
    Given the action POST fails with 500 after the backend committed
    When the player retries the same action
    Then the client verifies the receipt by key (one GET) and reuses its result
    And exactly one POST was sent and one durable receipt row exists (kept after teardown)

  Scenario: Intra-batch duplicate event IDs publish once (REST + WS)
    Given a WS batch and a REST batch each carry duplicate IDs
    When they are committed
    Then each accepted ID is published exactly once and buffered once

  Scenario Outline: A late read response cannot mutate or deauth the new session
    Given a controller-owned <stage> GET is held
    When the session is replaced and the held response lands late with <status>
    Then the new session's identity/private state is not mutated (200)
    And the new session is not deauthenticated (401)

  Scenario: Hero switch clears private state
    Given hero 1 has chat/dialogue/local-chat drafts, a shop confirmation,
      sell drafts, a task registry and world/catalog state
    When the session resets for hero 2
    Then no old dialogue/draft/task/shop-confirm/world/catalog is stored
    And re-opening chat for hero 2 shows none of the old data

  Scenario: Open-menu time advances via the existing refresh
    Given the world view is mounted
    When the authoritative /world timestamp advances and the poll runs
    Then the clock updates without another interval; an older timestamp never regresses it

  Scenario: The token-only poll path works without AbortController
    Given AbortController is unavailable
    When a poll runs and a later stale response resolves after teardown
    Then the current poll commits and the stale response is discarded by the token

  Scenario: Presence authority is disabled (flags OFF)
    Given the default world snapshot
    When the player navigates and polls
    Then zero /presence/* requests and no heartbeat interval exist
"""

import json
from pathlib import Path

import pytest

from tests.m307.journey_harness import (
    LOC7,
    TASK_30701,
    TASK_30702,
    _base,
    _resp,
    _tasks_resp,
    facts,
    run_scenarios,
    unhandled,
)

ROOT = Path(__file__).resolve().parents[2]
APP_JS = ROOT / "backend/app/web/app.js"
SESSION_JS = ROOT / "backend/app/web/session-controller.js"

NEW_USER = {"id": 2, "username": "u2", "email": "e2@x", "role": "player",
            "sessionTag": "B"}
CHAR2 = {"id": "2", "name": "P2", "location_id": 2, "needs": {},
         "control_mode": "DIRECT", "is_owner": True, "money": 50}


def _base_extra(**extra):
    d = _base()
    d.update(extra)
    return d


COMMON = r"""
const __res = () => {
  const t = globalThis.__timers, w = globalThis.__wsLog, S = globalThis.__S;
  let open = 0, peak = 0;
  for (const ev of w.timeline) {
    if (ev.type === "connect") { open++; if (open > peak) peak = open; } else open--;
  }
  return {
    intervals: t.intervals.size,
    intervalIds: [...t.intervals.keys()].sort((a, b) => a - b),
    wsConnects: w.connects.length, wsCloses: w.closes.length,
    wsOpenNow: open, wsMaxConcurrent: peak,
    feedLen: (S.feed || []).length, cursor: S.cursor,
    bootCursor: S.bootCursor === Infinity ? null : S.bootCursor,
    feedInit: S.feedInit, wsNull: S.ws === null, pollTimerNull: S.pollTimer === null,
  };
};
const __clock = () => {
  const n = document.getElementById("clock");
  return n ? n.textContent : null;
};
"""

CHAT_OK = _resp(200, {"messages": [], "next_cursor": None})
INV_OK = _resp(200, [])
OFFERS_OK = _resp(200, [])
CHAR2_ROUTES = {
    "/characters/2": _resp(200, CHAR2),
    "/characters/2/relationships": _resp(200, []),
    "/characters/2/roles": _resp(200, {"roles": []}),
    "/characters/2/tasks": _tasks_resp(),
    "/characters/2/goals": _resp(200, []),
    "/characters/2/desire/opportunities": _resp(200, {"desire": None, "opportunities": []}),
    "/visual/characters/2/portrait": _resp(404, {"detail": "not found"}),
}

# ---------- 1. 20-cycle resource envelope ----------
CYCLE_DRIVER = r"""
await __settle();
const first = __res();
const firstPoll = first.intervalIds;
for (let i = 0; i < 20; i++) {
  __setHash("#/location/2"); await __settle();
  __setHash("#/chat"); await __settle();
  if (i % 2 === 0) { __clickButton("Локация"); await __settle(); }
  __setHash("#/inventory"); await __settle();
  __setHash("#/world"); await __settle();
}
const last = __res();
globalThis.__result = {
  first, last, firstPoll,
  lastPoll: last.intervalIds,
  sameIntervals: JSON.stringify(firstPoll) === JSON.stringify(last.intervalIds),
  sameCounters: first.intervals === last.intervals
    && first.wsConnects === last.wsConnects
    && first.wsMaxConcurrent === last.wsMaxConcurrent,
};
"""

# ---------- 2. logout zero ----------
LOGOUT_DRIVER = r"""
await __settle();
__setHash("#/chat"); await __settle();
__clickButton("Локация"); await __settle();
const beforeTeardownIntervals = __timers.intervals.size;
__S.user = null; __S.character = null; __S.world = null; __S.authProbed = false;
__call("resetGameUiContext"); await __settle();
const after = __res();
const fc = __feedController();
let seen = 0;
const off = fc.subscribe(() => { seen++; });
off(); off();
const beforeAdvance = after.wsConnects;
for (const k of [...__timers.timeouts.keys()]) { /* leave cleared timers alone */ }
__advance(30000); await __settle();
const afterAdvance = __res();
globalThis.__result = {
  beforeTeardownIntervals, after, afterAdvance,
  noNewConnects: afterAdvance.wsConnects === beforeAdvance,
  noSubscriptionDelivery: seen === 0,
  subscribeUnsubOk: typeof off === "function",
};
"""

# ---------- 3. interrupted command after commit ----------
COMMAND_DRIVER = r"""
await __settle();
__setResponse("/actions", {status: 500, body: {detail: "boom"}});
await __call("doAction", "EAT", {});
await __settle();
const posts = __net.log.filter(e => e.url === "/actions");
const key = posts[0] && posts[0].opts.headers ? posts[0].opts.headers["Idempotency-Key"] : null;
const readStore = () => [...window.localStorage._m.entries()]
  .filter(([k]) => k.startsWith("vl1.command.v1:")).map(([k, v]) => JSON.parse(v));
const afterFail = readStore();
__setResponse("/characters/1/commands/" + encodeURIComponent(key), {
  status: 200,
  body: {state: "committed", http_status: 200,
         result: {task_id: 30701, task_type: "MOVE", task_label: "Перемещение", status: "planned"}},
});
await __call("doAction", "EAT", {});
await __settle();
const afterRetry = readStore();
const postCount = __net.log.filter(e => e.url === "/actions"
  && (e.opts.method || "GET").toUpperCase() === "POST").length;
const receiptGets = __net.log.filter(e => e.url.indexOf("/characters/1/commands/") === 0).length;
const taskId = __currentTaskId();
__call("resetGameUiContext"); await __settle();
const durableAfterReset = readStore().length;
globalThis.__result = {
  key,
  keyLooksUuid: /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
    .test(key || ""),
  statesAfterFail: afterFail.map(r => r.state),
  statesAfterRetry: afterRetry.map(r => r.state),
  rows: afterRetry.length, postCount, receiptGets, taskId, durableAfterReset,
};
"""

# ---------- 4. intra-batch duplicates publish once ----------
DUP_DRIVER = r"""
await __settle();
const fc = __feedController();
const published = [];
const unsub = fc.subscribe((fresh) => published.push(fresh.map(e => e.id)));
__wsOpen();
__wsMessage({type: "hello", cursor: 500});
const afterHello = {cursor: __S.cursor, bootCursor: __S.bootCursor, feedInit: __S.feedInit};
const ev = (id) => ({id, event_type: "SALARY_PAID", actor_id: "x", location_id: 1,
  game_timestamp: 1500, text: "e" + id});
__wsMessage({type: "events", events: [ev(501), ev(501), ev(502)]});
const afterWs = {published: published.map(b => b.slice()), feedIds: __S.feed.map(e => e.id),
  cursor: __S.cursor};
__wsClose(); await __settle();
__setResponse("/world/events?since=" + __S.cursor,
  {status: 200, body: [ev(502), ev(503), ev(503), ev(504)]});
await __call("pollEvents"); await __settle();
const afterRest = {published: published.map(b => b.slice()),
  feedIds: __S.feed.map(e => e.id), cursor: __S.cursor, bootCursor: __S.bootCursor};
unsub();
globalThis.__result = {afterHello, afterWs, afterRest};
"""

# ---------- 5. late 200/401 per read stage ----------
LATE_STAGES = {
    "characters": ("/characters/1",
                   {"id": "1", "name": "P", "location_id": 7, "needs": {},
                    "control_mode": "DIRECT", "is_owner": True, "money": 100}),
    "world": ("/world", {"id": 1, "seed": 42, "game_timestamp": 7777, "day": 9}),
    "locations": ("/locations", [LOC7]),
    "weather": ("/weather", {"enabled": True}),
    "tasks": ("/characters/1/tasks",
              _tasks_resp(active=[TASK_30702])["body"]),
}


def _late_driver(url, body_json, status):
    return COMMON + r'''
globalThis.AbortController = undefined;  // token-only path: teardown cannot abort
await __settle();
__hold("''' + url + r'''");
const p = __call("pollEvents");
await __settle();
__S.user = ''' + json.dumps(NEW_USER) + r''';
__S.character = ''' + json.dumps(CHAR2) + r''';
__S.authProbed = false;
__call("resetGameUiContext");
await __settle();
__release("''' + url + r'''", {status: ''' + str(status) + r''', body: ''' + body_json + r'''});
await __settle();
await p.catch(() => {});
await __settle();
const f = __facts();
globalThis.__result = {
  userId: __S.user && __S.user.id,
  userTag: __S.user && __S.user.sessionTag,
  charId: __S.character && __S.character.id,
  charLocId: __S.character && __S.character.location_id,
  world: __S.world,
  mapLocs: (__S.mapLocations || []).length,
  weather: __S.weather,
  taskRegistry: Object.keys(f.taskRegistry).length,
  currentTaskId: f.currentTaskId,
  hash: location.hash,
  ...__res(),
};
'''


def _late_responses(stage):
    extra = {
        "/locations/1/chat?limit=50": CHAT_OK,
        "/characters/1/inventory": INV_OK,
        "/market/offers?status=active": OFFERS_OK,
    }
    if stage == "weather":
        extra["/world"] = _resp(200, {"id": 1, "seed": 42,
                                      "game_timestamp": 1560, "day": 3})
    return _base_extra(**extra)


# ---------- 6. hero-switch privacy ----------
HERO_DRIVER = COMMON + r"""
await __settle();
__setHash("#/chat"); await __settle();
__clickButton("Локация"); await __settle();
__type("local-chat-input", "секрет-локации");
__type("chat-msg-input", "секрет-диалога");
__S.chatNpcId = "101";
__S.chatSessionId = "30703";
__S.shopConfirm = 7;
__S.invSellPrice = {"9": "12"};
const g0 = __guc();
g0.npcId = "101";
g0.draftByNpc["101"] = "черновик";
const tp = __taskPresentation();
tp.set("999", {taskId: 999, serverStatus: "active", readState: "ok"});
const before = {intervals: __res().intervals, chatDraft: __S.chatDraft,
  chatSessionId: __S.chatSessionId, chatNpcId: __S.chatNpcId,
  registry: Object.keys(__facts().taskRegistry).length};
__S.character = """ + json.dumps(CHAR2) + r""";
__call("resetGameUiContext"); await __settle();
const afterReset = {
  chatNpcId: __S.chatNpcId, chatSessionId: __S.chatSessionId,
  chatDraft: __S.chatDraft,
  draftByNpc: Object.keys(__guc().draftByNpc).length,
  gucNpcId: __guc().npcId,
  taskRegistry: Object.keys(__facts().taskRegistry).length,
  currentTaskId: __facts().currentTaskId,
  shopConfirm: __S.shopConfirm == null ? null : __S.shopConfirm,
  hasShopKey: "shopConfirm" in __S,
  invSell: Object.keys(__S.invSellPrice || {}).length,
  world: __S.world,
  mapLocs: (__S.mapLocations || []).length,
  chatNpcs: (__S.chatNpcs || []).length,
  intervals: __res().intervals,
};
__setHash("#/world"); await __settle();
__setHash("#/chat"); await __settle();
const afterUi = {
  hash: location.hash,
  chatNpcSelectValue: __facts().chatNpcSelectValue,
  chatInputValue: __facts().chatInputValue,
  chatLogText: __facts().chatLogText,
  chatNpcId: __S.chatNpcId,
  chatSessionId: __S.chatSessionId,
};
globalThis.__result = {before, afterReset, afterUi};
"""

# ---------- 7. open-menu time advance ----------
TIME_DRIVER = COMMON + r"""
await __settle();
const clock0 = __clock();
const res0 = __res();
__setResponse("/world", {status: 200, body: {id: 1, seed: 42,
  game_timestamp: 1560, day: 2}});
await __call("pollEvents"); await __settle();
const clock1 = __clock();
const res1 = __res();
__setResponse("/world", {status: 200, body: {id: 1, seed: 42,
  game_timestamp: 1499, day: 2}});
await __call("pollEvents"); await __settle();
const clock2 = __clock();
globalThis.__result = {clock0, clock1, clock2, res0, res1,
  worldTs: __S.world && __S.world.game_timestamp};
"""

# ---------- 8. no-AbortController token path ----------
NOABORT_DRIVER = COMMON + r"""
globalThis.AbortController = undefined;
await __settle();
__setResponse("/world", {status: 200, body: {id: 1, seed: 42,
  game_timestamp: 1560, day: 2}});
await __call("pollEvents"); await __settle();
const advanced = __S.world && __S.world.game_timestamp;
const clockAdvanced = __clock();
__setResponse("/world", {status: 200, body: {id: 1, seed: 42,
  game_timestamp: 1400, day: 1}});
await __call("pollEvents"); await __settle();
const afterOlder = __S.world && __S.world.game_timestamp;
__hold("/characters/1");
const p = __call("pollEvents");
await __settle();
__call("resetGameUiContext");
__S.user = """ + json.dumps(NEW_USER) + r""";
__S.character = """ + json.dumps(CHAR2) + r""";
__release("/characters/1", {status: 200, body:
  {id: "1", name: "P", location_id: 7, needs: {}, control_mode: "DIRECT",
   is_owner: true, money: 100}});
await __settle();
await p.catch(() => {});
await __settle();
globalThis.__result = {advanced, clockAdvanced, afterOlder,
  charId: __S.character && __S.character.id,
  charLoc: __S.character && __S.character.location_id,
  world: __S.world, ...__res()};
"""

# ---------- 9. presence disabled ----------
PRESENCE_DRIVER = COMMON + r"""
await __settle();
__setHash("#/location/2"); await __settle();
__setHash("#/chat"); await __settle();
__setHash("#/world"); await __settle();
await __call("pollEvents"); await __settle();
const urls = __net.log.map(e => e.url);
globalThis.__result = {
  presenceCalls: urls.filter(u => u.indexOf("/presence") === 0).length,
  presenceAnywhere: urls.filter(u => u.indexOf("presence") >= 0).length,
  intervals: __res().intervals,
  worldPresenceFlag: __S.world && __S.world.presence_authority_enabled === true,
};
"""

SCENARIOS = [
    {
        "name": "CYCLE20",
        "initialHash": "#/world",
        "responses": _base_extra(**{
            "/locations/1/chat?limit=50": CHAT_OK,
            "/characters/1/inventory": INV_OK,
            "/market/offers?status=active": OFFERS_OK,
        }),
        "driver": COMMON + CYCLE_DRIVER,
    },
    {
        "name": "LOGOUT_ZERO",
        "initialHash": "#/world",
        "responses": _base_extra(**{
            "/locations/1/chat?limit=50": CHAT_OK,
        }),
        "driver": COMMON + LOGOUT_DRIVER,
    },
    {
        "name": "COMMAND_INTERRUPTED",
        "initialHash": "#/world",
        "responses": _base_extra(**{
            "/actions/30701": _resp(200, {**TASK_30701, "status": "planned"}),
        }),
        "driver": COMMON + COMMAND_DRIVER,
    },
    {
        "name": "DUP_IDS",
        "initialHash": "#/world",
        "responses": _base_extra(**{
            "/world/events?since=0": _resp(200, []),
        }),
        "driver": COMMON + DUP_DRIVER,
    },
    {
        "name": "HERO_PRIVACY",
        "initialHash": "#/world",
        "responses": _base_extra(**{
            "/locations/1/chat?limit=50": CHAT_OK,
            "/characters/1/inventory": INV_OK,
            "/market/offers?status=active": OFFERS_OK,
            **CHAR2_ROUTES,
        }),
        "driver": HERO_DRIVER,
    },
    {
        "name": "OPEN_MENU_TIME",
        "initialHash": "#/world",
        "responses": _base_extra(),
        "driver": TIME_DRIVER,
    },
    {
        "name": "NO_ABORT",
        "initialHash": "#/world",
        "responses": _base_extra(),
        "driver": NOABORT_DRIVER,
    },
    {
        "name": "PRESENCE_OFF",
        "initialHash": "#/world",
        "responses": _base_extra(),
        "driver": PRESENCE_DRIVER,
    },
]
for _stage, (_url, _body) in LATE_STAGES.items():
    for _status in (200, 401):
        SCENARIOS.append({
            "name": f"LATE_{_stage.upper()}_{_status}",
            "initialHash": "#/world",
            "responses": _late_responses(_stage),
            "driver": _late_driver(_url, json.dumps(_body), _status),
        })


@pytest.fixture(scope="module")
def results():
    return run_scenarios(SCENARIOS)


def _f(results, name):
    return facts(results, name)


# ---------- 1. 20-cycle counters ----------

def test_cycle20_resource_envelope_bounded(results):
    r = _f(results, "CYCLE20")
    first, last = r["first"], r["last"]
    assert first["intervals"] == 1, first
    assert last["intervals"] == 1, last
    assert r["sameIntervals"] is True, (r["firstPoll"], r["lastPoll"])
    assert last["wsConnects"] <= 1 and last["wsMaxConcurrent"] <= 1, last
    assert last["wsOpenNow"] <= 1, last
    assert r["sameCounters"] is True, (first, last)
    assert unhandled(results, "CYCLE20") == []


# ---------- 2. logout zero ----------

def test_logout_leaves_zero_resources(results):
    r = _f(results, "LOGOUT_ZERO")
    after, adv = r["after"], r["afterAdvance"]
    assert after["intervals"] == 0, after
    assert after["wsNull"] is True and after["wsOpenNow"] == 0, after
    assert after["pollTimerNull"] is True, after
    assert after["feedLen"] == 0 and after["cursor"] == 0, after
    assert after["bootCursor"] is None and after["feedInit"] == "pending", after
    assert r["noNewConnects"] is True, (after["wsConnects"], adv["wsConnects"])
    assert r["noSubscriptionDelivery"] is True
    assert unhandled(results, "LOGOUT_ZERO") == []


# ---------- 3. interrupted command -> one receipt/record ----------

def test_interrupted_command_recovers_once(results):
    r = _f(results, "COMMAND_INTERRUPTED")
    assert r["keyLooksUuid"] is True, r["key"]
    assert r["statesAfterFail"] == ["uncertain"], r
    assert r["postCount"] == 1, r
    assert r["receiptGets"] == 1, r
    assert r["rows"] == 1, r
    assert r["statesAfterRetry"] == ["confirmed"], r
    assert r["taskId"] == 30701, r
    assert r["durableAfterReset"] == 1, r
    assert unhandled(results, "COMMAND_INTERRUPTED") == []


# ---------- 4. duplicate IDs intra-batch publish once ----------

def test_duplicate_ids_publish_once_rest_and_ws(results):
    r = _f(results, "DUP_IDS")
    assert r["afterHello"] == {"cursor": 400, "bootCursor": 500, "feedInit": "done"}, r
    assert r["afterWs"]["published"] == [[501, 502]], r["afterWs"]
    assert r["afterWs"]["feedIds"] == [501, 502], r["afterWs"]
    assert r["afterRest"]["published"] == [[501, 502], [503, 504]], r["afterRest"]
    assert r["afterRest"]["feedIds"] == [501, 502, 503, 504], r["afterRest"]
    assert r["afterRest"]["cursor"] == 504, r["afterRest"]
    assert unhandled(results, "DUP_IDS") == []


# ---------- 5. late 200/401 per read stage ----------

@pytest.mark.parametrize("stage", list(LATE_STAGES))
def test_late_200_cannot_mutate_new_session(results, stage):
    r = _f(results, f"LATE_{stage.upper()}_200")
    assert r["userId"] == 2 and r["userTag"] == "B", r
    assert r["charId"] == "2" and r["charLocId"] == 2, r
    assert r["world"] is None, r
    assert r["mapLocs"] == 0, r
    assert r["taskRegistry"] == 0 and r["currentTaskId"] is None, r
    assert r["intervals"] == 0, r
    assert unhandled(results, f"LATE_{stage.upper()}_200") == []


@pytest.mark.parametrize("stage", list(LATE_STAGES))
def test_late_401_cannot_deauth_new_session(results, stage):
    r = _f(results, f"LATE_{stage.upper()}_401")
    assert r["userId"] == 2 and r["userTag"] == "B", r
    assert r["charId"] == "2", r
    assert r["hash"] == "#/world", r
    assert r["world"] is None, r
    assert r["intervals"] == 0, r
    assert unhandled(results, f"LATE_{stage.upper()}_401") == []


# ---------- 6. hero-switch privacy ----------

def test_hero_switch_privacy(results):
    r = _f(results, "HERO_PRIVACY")
    before, after = r["before"], r["afterReset"]
    assert before["registry"] == 1, before
    assert after["chatNpcId"] is None and after["chatSessionId"] is None, after
    assert after["chatDraft"] == "", after
    assert after["draftByNpc"] == 0, after
    assert after["gucNpcId"] is None, after
    assert after["taskRegistry"] == 0 and after["currentTaskId"] is None, after
    assert after["shopConfirm"] is None and after["hasShopKey"] is False, after
    assert after["invSell"] == 0, after
    assert after["world"] is None, after
    assert after["mapLocs"] == 0, after
    assert after["chatNpcs"] == 0, after
    assert after["intervals"] == 0, after
    ui = r["afterUi"]
    assert ui["hash"] == "#/chat", ui
    assert ui["chatNpcSelectValue"] == "2", ui
    assert ui["chatNpcId"] == "2", ui
    assert ui["chatInputValue"] == "", ui
    assert ui["chatLogText"] == "", ui
    assert unhandled(results, "HERO_PRIVACY") == []


# ---------- 7. open-menu time advance ----------

def test_open_menu_time_advances_via_existing_refresh(results):
    r = _f(results, "OPEN_MENU_TIME")
    assert r["clock0"] != r["clock1"], r
    assert r["clock2"] == r["clock1"], r
    assert r["worldTs"] == 1560, r
    assert r["res0"]["intervals"] == r["res1"]["intervals"] == 1, r
    assert r["res0"]["intervalIds"] == r["res1"]["intervalIds"], r
    assert unhandled(results, "OPEN_MENU_TIME") == []


# ---------- 8. no-AbortController token path ----------

def test_no_abort_controller_token_path(results):
    r = _f(results, "NO_ABORT")
    assert r["advanced"] == 1560, r
    assert r["afterOlder"] == 1560, r
    assert r["charId"] == "2" and r["charLoc"] == 2, r
    assert r["world"] is None, r
    assert unhandled(results, "NO_ABORT") == []


# ---------- 9. presence disabled ----------

def test_presence_disabled_no_traffic(results):
    r = _f(results, "PRESENCE_OFF")
    assert r["presenceCalls"] == 0 and r["presenceAnywhere"] == 0, r
    assert r["worldPresenceFlag"] is False, r
    assert r["intervals"] == 1, r
    assert unhandled(results, "PRESENCE_OFF") == []


# ---------- 10. census: single owner in the session module ----------

def test_census_single_owner_in_session_module():
    app = APP_JS.read_text(encoding="utf-8")
    mod = SESSION_JS.read_text(encoding="utf-8")
    # Transport mechanics live ONLY in session-controller.js.
    for token in ("new WebSocket", "sendWsCursor", "connectWs",
                  "worldFeedPollFlight", "worldFeedReconnectTimer",
                  "setInterval(pollEvents", "S.cursor =", "S.bootCursor =",
                  "S.feedInit =", "S.wsCursorSent =", "S.feedFetched =",
                  "S.feed = []", "S.pollTimer", "S.pollBusy",
                  "S.connLost =", "S.pollFails =", "S.ws = ", "S.wsTries"):
        assert app.count(token) == 0, f"app.js must not own {token!r}"
        assert mod.count(token) > 0, f"module must own {token!r}"
    assert mod.count("new WebSocket") == 1
    assert mod.count("setInterval(pollEvents, 5000)") == 1
    # A single socket construction + a single reconnect timer + poll flight.
    assert mod.count("worldFeedReconnectTimer =") >= 2
    assert mod.count("function connectWs() {") == 1
    assert mod.count("function sendWsCursor() {") == 1
    # Cursor writes: 3 S.cursor writes (REST monotonic, hello, WS events)
    # and 2 S.bootCursor writes (REST capture, zero fallback) — none in app.
    # (4 assignments each: teardown reset, REST path, hello/zero-evidence)
    assert mod.count("S.cursor = ") == 4
    assert mod.count("S.bootCursor = ") == 4
    # D1 interface: the factory exposes the pinned surface and no cursor setter.
    assert "export function createSessionController(options) {" in mod
    for method in ("start: worldFeedStart", "subscribe: worldFeedSubscribe",
                   "stop: worldFeedTeardown", "teardown: worldFeedTeardown",
                   "onRoute: worldFeedOnRoute", "attachView: worldFeedAttachView",
                   "initialPoll: worldFeedInitialPoll", "poll: pollEvents",
                   "getSnapshot:", "getEvents:", "isCurrent: worldFeedFlightCurrent",
                   "dispose: worldFeedDispose"):
        assert method in mod, method
    assert "setCursor" not in mod and "cursorSet" not in mod
    # D10: the controller never submits commands (no POST path, no sendCommand).
    assert 'method: "POST"' not in mod
    assert "sendCommand" not in mod
    assert "/actions" not in mod
    assert app.count("async function sendCommand(kind, path, opts) {") == 1
    # Entry adapters preserved.
    assert app.count("const worldFeedController = {") == 1
    assert app.count("async function pollEvents() {") == 1
    assert 'import { createSessionController } from "./session-controller.js";' in app
    # Permanent app-level bindings installed once at boot.
    assert app.count('window.addEventListener("hashchange", route)') == 1
    assert app.count('window.addEventListener("resize"') == 1
    assert app.count('document.addEventListener?.("visibilitychange"') == 1
    assert app.count('window.addEventListener("online"') == 1
    # Both files parse cleanly.
    import subprocess
    for path in (APP_JS, SESSION_JS):
        proc = subprocess.run(["node", "--check", str(path)],
                              capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
