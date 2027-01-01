"""R6 (#504) D10(a-c) — lens controller races in the Node-vm harness.

Server-simulation: the observation service is simulated at the fetch
boundary (``__setResponse``/``__hold``/``__release``); the production
app.js + lens-controller.js run for real inside the #307 journey harness.
Every assertion is on an observable fact (fetch log, frame state via the
production ``lensFrame()``, rendered card text, session identity).

@gherkin
Feature: Inspection flights never commit stale or foreign frames
  Scenario: Identical active input coalesces; a slow A never replaces B
  Scenario: Logout/character switch during POST, poll timer, GET or Back
    drops the late result without deauthenticating the new session
  Scenario: Poll id mismatch and the 60-GET timeout stop without a frame
  Scenario: Retry rules — retry:true only for failed renders, refused is a
    fresh POST, album DTOs are GET-only, concurrent retry is disabled
  Scenario: HTTP failures (403/404/429/503, Exila lesson) explain
    themselves and never submit a gameplay command
"""

import json

import pytest
from tests.m307.journey_harness import _base, facts, run_scenarios, unhandled

OBS = "/visual/observations"
NEW_USER = {"id": 2, "username": "u2", "email": "e2@x", "role": "player",
            "sessionTag": "B"}
CHAR2 = {"id": "2", "name": "P2", "location_id": 2, "needs": {},
         "control_mode": "DIRECT", "is_owner": True, "money": 50}

COMMON = r"""
const __posts = () => __net.log
  .filter(e => e.url === "/visual/observations" && e.opts && e.opts.method === "POST")
  .map(e => JSON.parse(e.opts.body));
const __gets = () => __net.log.filter(e => e.url.indexOf("/visual/observations/") === 0)
  .map(e => e.url);
const __frame = () => __call("lensFrame");
const __card = () => { const c = document.querySelector(".m3-lens-card");
  return c ? c.textContent : ""; };
const __obs = (id, status, extra) => ({observation: Object.assign({
  id, target: {kind: "location", id: "1"}, status, asset: null,
  fragment_url: null, error_code: null, retryable: false,
  is_current: true, stale_reason: null, captured_game_ts: 1500}, extra || {})});
const __ready = (id, url) => __obs(id, "ready", {asset: {url, mime: "image/jpeg"}});
const __start = (x, opts) => __call("startLensObservation",
  {kind: "location", id: "1"}, "Место",
  {kind: "point", x: x === undefined ? 5000 : x, y: 5000, w: 2000, h: 2000},
  "scene", opts || {});
const __open = () => { __call("toggleLens"); };
const __switchSession = () => {
  __S.user = """ + json.dumps(NEW_USER) + r""";
  __S.character = """ + json.dumps(CHAR2) + r""";
  __S.authProbed = false;
  __call("resetGameUiContext");
};
"""

COALESCE = COMMON + r"""
await __settle(); __open();
__hold("/visual/observations");
__start(5000); await __settle();
__start(5000); await __settle();
const heldBefore = __net.held.length;
__release("/visual/observations", {status: 200, body: __ready(71, "/a.jpg")});
await __settle();
const f = __frame();
globalThis.__result = {
  posts: __posts(), heldBefore,
  dtoId: f && f.dto && f.dto.id, pending: f && f.pending,
  actions: __net.log.filter(e => e.url === "/actions").length,
  cardHasImage: __card().indexOf("Снимок") >= 0,
};
"""

SLOW_AB = COMMON + r"""
await __settle(); __open();
__hold("/visual/observations");
__start(1000); await __settle();
__start(9000); await __settle();
const firstAborted = __net.log.filter(e => e.url === "/visual/observations")[0].aborted;
__release("/visual/observations", {status: 200, body: __ready(72, "/b.jpg")});
await __settle();
const f = __frame();
globalThis.__result = {
  posts: __posts(), firstAborted,
  dtoId: f && f.dto && f.dto.id,
  dtoUrl: f && f.dto && f.dto.asset && f.dto.asset.url,
};
"""

RESET_POST = COMMON + r"""
await __settle(); __open();
__hold("/visual/observations");
__start(5000); await __settle();
__switchSession(); await __settle();
__release("/visual/observations", {status: 200, body: __ready(71, "/a.jpg")});
await __settle();
globalThis.__result = {
  frameNull: __frame() === null,
  userId: __S.user && __S.user.id, charId: __S.character && __S.character.id,
  posts: __posts().length, card: __card(),
};
"""

RESET_TIMER = COMMON + r"""
await __settle(); __open();
__setResponse("/visual/observations", {status: 202, body: __obs(71, "pending")});
__start(5000); await __settle();
__switchSession(); await __settle();
__advance(10000); await __settle();
globalThis.__result = {
  frameNull: __frame() === null, gets: __gets(),
  userId: __S.user && __S.user.id, charId: __S.character && __S.character.id,
};
"""

RESET_GET = COMMON + r"""
await __settle(); __open();
__setResponse("/visual/observations", {status: 202, body: __obs(71, "pending")});
__hold("/visual/observations/71");
__start(5000); await __settle();
__advance(2000); await __settle();
__switchSession(); await __settle();
__release("/visual/observations/71", {status: 200, body: __ready(71, "/a.jpg")});
await __settle();
globalThis.__result = {
  frameNull: __frame() === null,
  userId: __S.user && __S.user.id, charId: __S.character && __S.character.id,
  gets: __gets(),
};
"""

NOABORT_RESET_401 = COMMON + r"""
globalThis.AbortController = undefined;
await __settle(); __open();
__hold("/visual/observations");
__start(5000); await __settle();
__switchSession(); await __settle();
__release("/visual/observations", {status: 401, body: {detail: "unauthorized"}});
await __settle();
globalThis.__result = {
  frameNull: __frame() === null,
  userId: __S.user && __S.user.id, userTag: __S.user && __S.user.sessionTag,
  charId: __S.character && __S.character.id,
};
"""

NOABORT_OK = COMMON + r"""
globalThis.AbortController = undefined;
await __settle(); __open();
__setResponse("/visual/observations", {status: 202, body: __obs(71, "pending")});
__setResponse("/visual/observations/71", {status: 200, body: __ready(71, "/a.jpg")});
__start(5000); await __settle();
__advance(2000); await __settle();
const f = __frame();
globalThis.__result = {dtoId: f && f.dto && f.dto.id, gets: __gets()};
"""

BACK_OK = COMMON + r"""
await __settle();
__setResponse("/visual/observations/71", {status: 200, body: __ready(71, "/p.jpg")});
__call("openAlbumObservation", {id: 72, target: {kind: "location", id: "1"},
  status: "ready", asset: {url: "/c.jpg"}, parent_observation_id: 71,
  area: {kind: "full", x: 0, y: 0, w: 10000, h: 10000}});
await __settle();
const clicked = __clickButton("Назад");
await __settle();
const f = __frame();
globalThis.__result = {
  clicked, dtoId: f && f.dto && f.dto.id, posts: __posts().length, gets: __gets(),
};
"""

BACK_RESET = COMMON + r"""
await __settle();
__hold("/visual/observations/71");
__call("openAlbumObservation", {id: 72, target: {kind: "location", id: "1"},
  status: "ready", asset: {url: "/c.jpg"}, parent_observation_id: 71,
  area: {kind: "full", x: 0, y: 0, w: 10000, h: 10000}});
await __settle();
__clickButton("Назад"); await __settle();
__switchSession(); await __settle();
__release("/visual/observations/71", {status: 200, body: __ready(71, "/p.jpg")});
await __settle();
globalThis.__result = {
  frameNull: __frame() === null,
  userId: __S.user && __S.user.id, charId: __S.character && __S.character.id,
};
"""

MISMATCH = COMMON + r"""
await __settle(); __open();
__setResponse("/visual/observations", {status: 202, body: __obs(71, "pending")});
__setResponse("/visual/observations/71", {status: 200, body: __ready(999, "/evil.jpg")});
__start(5000); await __settle();
__advance(2000); await __settle();
const f = __frame();
globalThis.__result = {
  dtoId: f && f.dto && f.dto.id, pending: f && f.pending,
  message: f && f.message, gets: __gets(), card: __card(),
};
"""

TIMEOUT60 = COMMON + r"""
await __settle(); __open();
__setResponse("/visual/observations", {status: 202, body: __obs(71, "pending")});
__setResponse("/visual/observations/71", {status: 200, body: __obs(71, "pending")});
__start(5000); await __settle();
for (let i = 0; i < 65; i++) { __advance(2000); await __settle(); }
const f = __frame();
globalThis.__result = {
  getCount: __gets().length, pending: f && f.pending, message: f && f.message,
};
"""

RETRY_TRUE = COMMON + r"""
await __settle(); __open();
__setResponse("/visual/observations", {status: 200,
  body: __obs(71, "unavailable", {error_code: "render_failed", retryable: true})});
__start(5000); await __settle();
__setResponse("/visual/observations", {status: 200, body: __ready(71, "/a.jpg")});
const clicked = __clickButton("Повторить");
await __settle();
const f = __frame();
globalThis.__result = {
  clicked, posts: __posts(), dtoId: f && f.dto && f.dto.id,
};
"""

REFUSED_FRESH = COMMON + r"""
await __settle(); __open();
__setResponse("/visual/observations", {status: 403, body: {detail: "OUT_OF_REACH: far"}});
__start(5000); await __settle();
const refusedMsg = __frame() && __frame().message;
__setResponse("/visual/observations", {status: 200, body: __ready(71, "/a.jpg")});
await __call("requestLensObservation", __frame(), false);
await __settle();
const f = __frame();
globalThis.__result = {
  refusedMsg, posts: __posts(), dtoId: f && f.dto && f.dto.id,
};
"""

ALBUM_GET_ONLY = COMMON + r"""
await __settle();
__call("openAlbumObservation", {id: 73, target: {kind: "location", id: "1"},
  status: "unavailable", asset: null, error_code: "render_failed", retryable: true,
  area: {kind: "full", x: 0, y: 0, w: 10000, h: 10000}});
await __settle();
__setResponse("/visual/observations/73", {status: 200, body: __ready(73, "/a.jpg")});
await __call("requestLensObservation", __frame(), true);
await __settle();
const f = __frame();
globalThis.__result = {
  posts: __posts().length, gets: __gets(), dtoId: f && f.dto && f.dto.id,
  dtoStatus: f && f.dto && f.dto.status,
};
"""

PENDING_RETRY_DISABLED = COMMON + r"""
await __settle(); __open();
__setResponse("/visual/observations", {status: 202, body: __obs(71, "pending")});
__setResponse("/visual/observations/71", {status: 200, body: __ready(71, "/a.jpg")});
__start(5000); await __settle();
__call("requestLensObservation", __frame(), true);  // joins active flight; do not await
await __settle();
const midPosts = __posts().length;
__advance(2000); await __settle();
const f = __frame();
globalThis.__result = {
  midPosts, posts: __posts().length, dtoId: f && f.dto && f.dto.id, gets: __gets(),
};
"""


ALBUM_INVALIDATES = COMMON + r"""
await __settle(); __open();
__hold("/visual/observations");
__start(5000); await __settle();
__call("openAlbumObservation", {id: 88, target: {kind: "location", id: "1"},
  status: "ready", asset: {url: "/album.jpg"},
  area: {kind: "full", x: 0, y: 0, w: 10000, h: 10000}});
await __settle();
__release("/visual/observations", {status: 200, body: __ready(71, "/late.jpg")});
await __settle();
const f = __frame();
globalThis.__result = {
  dtoId: f && f.dto && f.dto.id, dtoUrl: f && f.dto && f.dto.asset && f.dto.asset.url,
  posts: __posts().length,
};
"""


BACK_RACE = COMMON + r"""
await __settle();
__call("openAlbumObservation", {id: 73, target: {kind: "location", id: "1"},
  status: "unavailable", asset: null, error_code: "render_failed",
  retryable: true, parent_observation_id: 71,
  area: {kind: "full", x: 0, y: 0, w: 10000, h: 10000}});
await __settle();
__setResponse("/visual/observations/73", {status: 202, body: __obs(73, "pending")});
__clickButton("Повторить"); await __settle();
__setResponse("/visual/observations/71", {status: 404, body: {detail: "not found"}});
__clickButton("Назад"); await __settle();
const f1 = __frame();
const mid = {dtoId: f1 && f1.dto && f1.dto.id, pending: f1 && f1.pending,
  message: f1 && f1.message};
__setResponse("/visual/observations/73", {status: 200, body: __ready(73, "/a.jpg")});
const clicked = __clickButton("Повторить"); await __settle();
const f2 = __frame();
globalThis.__result = {mid, clicked, dtoId: f2 && f2.dto && f2.dto.id,
  dtoStatus: f2 && f2.dto && f2.dto.status, pending: f2 && f2.pending,
  posts: __posts().length, gets: __gets()};
"""

ALBUM_PENDING_RESUME = COMMON + r"""
await __settle();
__setResponse("/visual/observations/74", {status: 202, body: __obs(74, "pending")});
__call("openAlbumObservation", {id: 74, target: {kind: "location", id: "1"},
  status: "pending", asset: null,
  area: {kind: "full", x: 0, y: 0, w: 10000, h: 10000}});
await __settle();
__advance(2000); await __settle();
__setResponse("/visual/observations/74", {status: 200, body: __ready(74, "/a.jpg")});
__advance(2000); await __settle();
const f = __frame();
globalThis.__result = {dtoId: f && f.dto && f.dto.id,
  dtoStatus: f && f.dto && f.dto.status, pending: f && f.pending,
  posts: __posts().length, gets: __gets()};
"""

CANCEL_PENDING = COMMON + r"""
await __settle(); __open();
__hold("/visual/observations");
__start(5000); await __settle();
__call("cancelLensObservation"); await __settle();
const afterCancel = {pending: __frame().pending, message: __frame().message,
  dto: __frame().dto};
__release("/visual/observations", {status: 200, body: __ready(71, "/late.jpg")});
await __settle();
__advance(4000); await __settle();
const mid = {dto: __frame().dto, pending: __frame().pending, gets: __gets()};
__setResponse("/visual/observations", {status: 200, body: __ready(71, "/a.jpg")});
await __call("requestLensObservation", __frame(), false); await __settle();
const f = __frame();
__call("cancelLensObservation"); await __settle();
const f2 = __frame();
globalThis.__result = {afterCancel, mid, posts: __posts(),
  dtoId: f && f.dto && f.dto.id,
  afterReadyCancel: {dtoId: f2 && f2.dto && f2.dto.id, pending: f2 && f2.pending}};
"""

CANCEL_POLL = COMMON + r"""
await __settle(); __open();
__setResponse("/visual/observations", {status: 202, body: __obs(71, "pending")});
__start(5000); await __settle();
__call("cancelLensObservation"); await __settle();
__advance(4000); await __settle();
const midGets = __gets();
__setResponse("/visual/observations/71", {status: 200, body: __ready(71, "/a.jpg")});
await __call("requestLensObservation", __frame(), true); await __settle();
const f = __frame();
globalThis.__result = {midGets, posts: __posts().length,
  dtoId: f && f.dto && f.dto.id, gets: __gets()};
"""

DISCONNECT_RESUME = COMMON + r"""
await __settle(); __open();
__setResponse("/visual/observations", {status: 202, body: __obs(71, "pending")});
__setResponse("/visual/observations/71", {__networkFail: true});
__start(5000); await __settle();
__advance(2000); await __settle();
const mid = {pending: __frame().pending, message: __frame().message};
__setResponse("/visual/observations/71", {status: 200, body: __ready(71, "/a.jpg")});
await __call("requestLensObservation", __frame(), true); await __settle();
const f = __frame();
globalThis.__result = {mid, posts: __posts().length,
  dtoId: f && f.dto && f.dto.id, gets: __gets()};
"""

GEN_FAIL = COMMON + r"""
await __settle(); __open();
__setResponse("/visual/observations", {status: 200,
  body: __obs(71, "unavailable", {error_code: "generator_failed", retryable: true})});
__start(5000); await __settle();
const midMsg = __frame().message;
__setResponse("/visual/observations", {status: 200, body: __ready(71, "/a.jpg")});
const clicked = __clickButton("Повторить"); await __settle();
const f = __frame();
globalThis.__result = {midMsg, clicked, posts: __posts(),
  dtoId: f && f.dto && f.dto.id};
"""

FETCH_HELD = COMMON + r"""
await __settle(); __open();
__setResponse("/visual/observations", {status: 202, body: __obs(71, "pending")});
__hold("/visual/observations/71");
__start(5000); await __settle();
__advance(2000); await __settle();
__advance(10000); await __settle();
const heldGets = __gets().length;
__release("/visual/observations/71", {status: 200, body: __ready(71, "/a.jpg")});
await __settle();
const f = __frame();
globalThis.__result = {heldGets, dtoId: f && f.dto && f.dto.id,
  gets: __gets().length, posts: __posts().length};
"""

SNAPSHOT_COPY = COMMON + r"""
await __settle(); __open();
__setResponse("/visual/observations", {status: 200, body: __ready(71, "/a.jpg")});
__start(5000); await __settle();
const f1 = __frame();
f1.message = "HACKED"; f1.pending = "HACKED"; f1.activityStale = true;
const f2 = __frame();
globalThis.__result = {message: f2.message, pending: f2.pending,
  activityStale: f2.activityStale === true, dtoId: f2.dto && f2.dto.id};
"""


def _error_driver(status, detail, opts_json="{}"):
    return COMMON + r"""
await __settle(); __open();
__setResponse("/visual/observations", {status: """ + str(status) + r""",
  body: {detail: """ + json.dumps(detail) + r"""}});
__start(5000, """ + opts_json + r""");
await __settle();
const f = __frame();
globalThis.__result = {
  message: f && f.message, pending: f && f.pending,
  frameNull: f === null, posts: __posts().length,
  actions: __net.log.filter(e => e.url === "/actions").length,
  toastText: __facts().toastText, card: __card(),
};
"""


SCENARIOS = [
    {"name": n, "initialHash": "#/world", "responses": _base(), "driver": d}
    for n, d in [
        ("COALESCE", COALESCE), ("SLOW_AB", SLOW_AB),
        ("RESET_POST", RESET_POST), ("RESET_TIMER", RESET_TIMER),
        ("RESET_GET", RESET_GET), ("NOABORT_RESET_401", NOABORT_RESET_401),
        ("NOABORT_OK", NOABORT_OK), ("BACK_OK", BACK_OK),
        ("BACK_RESET", BACK_RESET), ("MISMATCH", MISMATCH),
        ("TIMEOUT60", TIMEOUT60), ("RETRY_TRUE", RETRY_TRUE),
        ("REFUSED_FRESH", REFUSED_FRESH), ("ALBUM_GET_ONLY", ALBUM_GET_ONLY),
        ("PENDING_RETRY_DISABLED", PENDING_RETRY_DISABLED),
        ("ALBUM_INVALIDATES", ALBUM_INVALIDATES),
        ("BACK_RACE", BACK_RACE), ("ALBUM_PENDING_RESUME", ALBUM_PENDING_RESUME),
        ("CANCEL_PENDING", CANCEL_PENDING), ("CANCEL_POLL", CANCEL_POLL),
        ("DISCONNECT_RESUME", DISCONNECT_RESUME), ("GEN_FAIL", GEN_FAIL),
        ("FETCH_HELD", FETCH_HELD), ("SNAPSHOT_COPY", SNAPSHOT_COPY),
        ("ERR_403", _error_driver(403, "forbidden")),
        ("ERR_404", _error_driver(404, "missing")),
        ("ERR_429", _error_driver(429, "slow down")),
        ("ERR_503", _error_driver(503, "down")),
        ("ERR_503_LESSON", _error_driver(503, "down", '{"lesson": true}')),
    ]
]


@pytest.fixture(scope="module")
def results():
    return run_scenarios(SCENARIOS)


def _f(results, name):
    return facts(results, name)


def test_identical_active_input_coalesces_to_one_post(results):
    r = _f(results, "COALESCE")
    assert r["heldBefore"] == 1, r
    assert len(r["posts"]) == 1, r
    assert r["posts"][0] == {
        "observer_character_id": "1", "target": {"kind": "location", "id": "1"},
        "area": {"kind": "point", "x": 5000, "y": 5000, "w": 2000, "h": 2000},
        "camera": {"view": "scene", "yaw": 0, "pitch": 0, "zoom": 1}}, r
    assert r["dtoId"] == 71 and r["pending"] is False, r
    assert r["actions"] == 0, r
    assert unhandled(results, "COALESCE") == []


def test_slow_a_never_replaces_b(results):
    r = _f(results, "SLOW_AB")
    assert len(r["posts"]) == 2, r
    assert r["firstAborted"] is True, r
    assert r["dtoId"] == 72 and r["dtoUrl"] == "/b.jpg", r
    assert unhandled(results, "SLOW_AB") == []


@pytest.mark.parametrize("name", ["RESET_POST", "RESET_TIMER", "RESET_GET",
                                  "NOABORT_RESET_401", "BACK_RESET"])
def test_session_switch_drops_late_lens_results(results, name):
    r = _f(results, name)
    assert r["frameNull"] is True, r
    assert r["userId"] == 2 and r["charId"] == "2", r  # new session intact
    if name == "RESET_TIMER":
        assert r["gets"] == [], r  # cancelled wait: no leftover poll
    if name == "NOABORT_RESET_401":
        assert r["userTag"] == "B", r  # stale 401 did not deauth
    assert unhandled(results, name) == []


def test_no_abort_controller_token_path_still_polls(results):
    r = _f(results, "NOABORT_OK")
    assert r["dtoId"] == 71, r
    assert r["gets"] == ["/visual/observations/71"], r
    assert unhandled(results, "NOABORT_OK") == []


def test_lazy_back_get_only_and_guarded(results):
    r = _f(results, "BACK_OK")
    assert r["clicked"] is True, r
    assert r["dtoId"] == 71, r
    assert r["posts"] == 0 and r["gets"] == ["/visual/observations/71"], r
    assert unhandled(results, "BACK_OK") == []


def test_poll_id_mismatch_commits_no_substituted_frame(results):
    r = _f(results, "MISMATCH")
    assert r["dtoId"] is None, r
    assert r["pending"] is False, r
    assert "/evil.jpg" not in r["card"], r
    assert unhandled(results, "MISMATCH") == []


def test_poll_timeout_stops_after_60_gets(results):
    r = _f(results, "TIMEOUT60")
    assert r["getCount"] == 60, r
    assert r["pending"] is False, r
    assert "Ожидание остановлено" in r["message"], r
    assert unhandled(results, "TIMEOUT60") == []


def test_retry_true_only_for_failed_render(results):
    r = _f(results, "RETRY_TRUE")
    assert r["clicked"] is True, r
    assert len(r["posts"]) == 2, r
    assert r["posts"][1] == {**r["posts"][0], "retry": True}, r
    assert r["dtoId"] == 71, r
    assert unhandled(results, "RETRY_TRUE") == []


def test_refused_retry_is_fresh_post_without_retry_flag(results):
    r = _f(results, "REFUSED_FRESH")
    assert "вне досягаемости" in r["refusedMsg"], r
    assert len(r["posts"]) == 2, r
    assert r["posts"][1] == r["posts"][0], r
    assert "retry" not in r["posts"][1], r
    assert r["dtoId"] == 71, r
    assert unhandled(results, "REFUSED_FRESH") == []


def test_album_retry_is_get_only_never_post(results):
    r = _f(results, "ALBUM_GET_ONLY")
    assert r["posts"] == 0, r
    assert r["gets"] == ["/visual/observations/73"], r
    assert r["dtoId"] == 73 and r["dtoStatus"] == "ready", r
    assert unhandled(results, "ALBUM_GET_ONLY") == []


def test_concurrent_retry_disabled_while_pending(results):
    r = _f(results, "PENDING_RETRY_DISABLED")
    assert r["midPosts"] == 1 and r["posts"] == 1, r
    assert r["dtoId"] == 71, r
    assert unhandled(results, "PENDING_RETRY_DISABLED") == []


@pytest.mark.parametrize("name,needle", [
    ("ERR_403", "Наблюдение недоступно"),
    ("ERR_404", "Место или объект недоступны"),
    ("ERR_429", "Лимит осмотров"),
    ("ERR_503", "Сервис осмотра недоступен"),
])
def test_http_errors_explain_and_submit_no_command(results, name, needle):
    r = _f(results, name)
    assert needle in r["message"], r
    assert r["pending"] is False and r["posts"] == 1, r
    assert r["actions"] == 0, r
    assert unhandled(results, name) == []


def test_album_open_invalidates_outstanding_flight(results):
    r = _f(results, "ALBUM_INVALIDATES")
    assert r["dtoId"] == 88 and r["dtoUrl"] == "/album.jpg", r
    assert r["posts"] == 1, r
    assert unhandled(results, "ALBUM_INVALIDATES") == []


def test_back_race_failure_is_terminal_and_retry_works(results):
    r = _f(results, "BACK_RACE")
    assert r["mid"]["dtoId"] == 73, r
    assert r["mid"]["pending"] is False, r
    assert "Не удалось открыть исходный снимок" in r["mid"]["message"], r
    assert r["clicked"] is True, r
    assert r["dtoId"] == 73 and r["dtoStatus"] == "ready", r
    assert r["pending"] is False and r["posts"] == 0, r
    assert unhandled(results, "BACK_RACE") == []


def test_album_pending_resumes_by_get_only(results):
    r = _f(results, "ALBUM_PENDING_RESUME")
    assert r["dtoId"] == 74 and r["dtoStatus"] == "ready", r
    assert r["pending"] is False and r["posts"] == 0, r
    assert r["gets"] == ["/visual/observations/74"] * 3, r
    assert unhandled(results, "ALBUM_PENDING_RESUME") == []


def test_cancel_pending_aborts_and_retry_is_fresh_post(results):
    r = _f(results, "CANCEL_PENDING")
    assert r["afterCancel"]["pending"] is False, r
    assert "Ожидание остановлено" in r["afterCancel"]["message"], r
    assert r["mid"]["dto"] is None and r["mid"]["gets"] == [], r
    assert len(r["posts"]) == 2 and r["posts"][1] == r["posts"][0], r
    assert r["dtoId"] == 71, r
    # Cancel after ready is a no-op (does not force stopped).
    assert r["afterReadyCancel"] == {"dtoId": 71, "pending": False}, r
    assert unhandled(results, "CANCEL_PENDING") == []


def test_cancel_during_poll_wait_then_get_resume(results):
    r = _f(results, "CANCEL_POLL")
    assert r["midGets"] == [], r
    assert r["posts"] == 1 and r["dtoId"] == 71, r
    assert r["gets"] == ["/visual/observations/71"], r
    assert unhandled(results, "CANCEL_POLL") == []


def test_disconnect_get_failure_then_reconnect_resume_no_replay(results):
    r = _f(results, "DISCONNECT_RESUME")
    assert r["mid"]["pending"] is False, r
    assert r["posts"] == 1 and r["dtoId"] == 71, r
    assert unhandled(results, "DISCONNECT_RESUME") == []


def test_generator_failure_retry_true(results):
    r = _f(results, "GEN_FAIL")
    assert "generator_failed" in r["midMsg"], r
    assert r["clicked"] is True, r
    assert r["posts"][1] == {**r["posts"][0], "retry": True}, r
    assert r["dtoId"] == 71, r
    assert unhandled(results, "GEN_FAIL") == []


def test_held_fetch_never_duplicates_poll_gets(results):
    r = _f(results, "FETCH_HELD")
    assert r["heldGets"] == 1 and r["gets"] == 1, r
    assert r["dtoId"] == 71 and r["posts"] == 1, r
    assert unhandled(results, "FETCH_HELD") == []


def test_snapshot_frames_are_copies_view_cannot_mutate(results):
    r = _f(results, "SNAPSHOT_COPY")
    assert r["message"] != "HACKED" and r["pending"] is False, r
    assert r["activityStale"] is False and r["dtoId"] == 71, r
    assert unhandled(results, "SNAPSHOT_COPY") == []


def test_exila_lesson_503_fallback_closes_card(results):
    r = _f(results, "ERR_503_LESSON")
    assert r["frameNull"] is True, r
    assert "ключ у лап Эксилы" in (r["toastText"] or ""), r
    assert r["actions"] == 0, r
    assert unhandled(results, "ERR_503_LESSON") == []
