"""#179 — client-side WS cursor handshake byte-pins (m162/m176 house style).

The client half of #179: after the first successful REST events fetch has
defined S.cursor (feedFetched), the client declares that cursor to the server
right after the WS opens — sendWsCursor(), one handshake per connection,
re-armed in ws.onclose so every new connection re-declares its position.
Server side: /ws honors the declared cursor as the poll START (see
test_ws_cursor_handshake.py).

The #177/#178 defense-in-depth literals (bootCursor replay gate, the
CONTROL_CHANGED liveness gate) are re-asserted here byte-identically —
tests/m176 is the owning pin file and stays untouched; the two key literals
are duplicated below per the work order.
"""

import os

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
APP_JS = os.path.join(ROOT, "backend/app/web/app.js")
WS_PY = os.path.join(ROOT, "backend/app/api/ws.py")

JS = ""
MOD = ""
WS_PY_TEXT = ""

HELPER_DEF = (
    "// #179/#258: tell the server where our event stream should start — the\n"
    "// hello already gives a fresh boot a bounded window at the snapshot tail\n"
    "// (tail-100); this declaration re-anchors RECONNECTS at the live cursor.\n"
    "// One handshake per connection: re-armed in ws.onclose, armed once init\n"
    "// has defined S.cursor (hello tail or first REST events fetch).\n"
    "function sendWsCursor() {"
)

ONOPEN_LINE = "ws.onopen = () => { S.wsTries = 0; sendWsCursor(); };"

# Mirrored verbatim from tests/m176 (#262 updated the shape): the #178
# CONTROL_CHANGED liveness gate — now one OR-clause inside the #262 combined
# gate — must survive this lane byte-identically.
CONTROL_CHANGED_GATE_BLOCK = (
    "          if (fresh.some((e) =>\n"
    '              (e.event_type === "CONTROL_CHANGED"\n'
    "                && e.id > S.bootCursor\n"
    '                && S.world && typeof e.game_timestamp === "number"\n'
    "                && e.game_timestamp >= S.world.game_timestamp - 15)\n"
    "              || (S.character && e.actor_id === S.character.id\n"
    "                && e.id > S.bootCursor\n"
    '                && ["TASK_COMPLETED", "ITEM_CONSUMED", "CHARACTER_MOVED"]\n'
    "                  .includes(e.event_type)))\n"
    '            && location.hash === "#/world"\n'
    "            && !liveOwnArrival) {\n"
    "            viewWorld();\n"
    "          }"
)


SESSION_JS = os.path.join(ROOT, "backend/app/web/session-controller.js")


def setup_module(module):
    global JS, MOD, WS_PY_TEXT
    with open(APP_JS, "r", encoding="utf-8") as f:
        JS = f.read()
    # R4 (#502): the WS transport moved to session-controller.js; moved
    # literals are re-anchored there with identical counts/order.
    with open(SESSION_JS, "r", encoding="utf-8") as f:
        MOD = f.read()
    with open(WS_PY, "r", encoding="utf-8") as f:
        WS_PY_TEXT = f.read()


# ---------- the handshake helper ----------

def test_send_ws_cursor_helper_pins():
    # R4 (#502): sendWsCursor/connectWs moved to session-controller.js.
    # single definition, with the #179 rationale comment attached
    assert MOD.count("function sendWsCursor()") == 1
    assert MOD.count(HELPER_DEF) == 1
    # the whole handshake is this one declared frame
    assert MOD.count('{ type: "cursor", id: S.cursor }') == 1
    # helper sits before its callers (immediately before connectWs)
    helper = MOD.index("function sendWsCursor() {")
    connect_ws = MOD.index("function connectWs() {")
    assert helper < connect_ws
    # guard shape: armed only after the first REST fetch, once per connection,
    # and only while the socket is actually open
    assert MOD.count("if (!S.feedFetched || S.wsCursorSent) return;") == 1
    assert MOD.count("if (!S.ws || S.ws.readyState !== 1) return;") == 1


# ---------- exactly three call sites ----------

def test_handshake_call_sites():
    # one in ws.onopen, one at the end of the pollEventsFeed success path,
    # one in the #258 hello handler (fresh boot declares the tail-100 window)
    assert MOD.count("sendWsCursor();") == 3
    assert MOD.count(ONOPEN_LINE) == 1
    # the pollEventsFeed tail runs on EVERY successful fetch completion:
    # it sits after the #177 boot capture, at the end of the function body
    # (before connectWs), and the two statements are adjacent
    poll_def = MOD.index("async function pollEventsFeed() {")
    capture = MOD.index("if (S.bootCursor === Infinity) {")
    feed_fetched = MOD.index("S.feedFetched = true;")
    connect_ws = MOD.index("function connectWs() {")
    assert poll_def < capture < feed_fetched < connect_ws
    # #258: the hello handler also sets feedFetched (a second init source),
    # so the module census is 2 — but the pollEventsFeed adjacency
    # (feedFetched immediately followed by sendWsCursor) stays unique.
    assert MOD.count("S.feedFetched = true;") == 2
    assert MOD.count("S.feedFetched = true;\n  sendWsCursor();") == 1


# ---------- state + once-per-connection re-arm ----------

def test_ws_cursor_state_and_rearm_pins():
    # S-init fields exist exactly once. Placement note: they ride BEFORE
    # shopConfirm/chatDraft so the #175/#177 init tail (pinned byte-exact by
    # m173/m175/m176 — m175/m176 frozen) keeps bootCursor as the LAST property.
    assert JS.count("wsCursorSent: false") == 1
    assert JS.count("feedFetched: false") == 1
    # the re-arm occurs EXACTLY three times, once per close/retire path:
    #   (a) stopFeed() — the #161 detach (w.onclose = null BEFORE close) means
    #       onclose never fires for detached sockets, so the flag re-arms there;
    #   (b) ws.onclose — regular remote closes / reconnect churn;
    #   (c) #258 hello-deadline retire — a hello-less socket is detached
    #       (onclose nulled) before close, so the flag re-arms there too.
    assert MOD.count("S.wsCursorSent = false;") == 3
    # (a) the controller teardown: inside the `if (S.ws)` branch, strictly
    # BETWEEN the #161 detach line and the close call (detach order itself
    # untouched). #311: stopFeed() was renamed worldFeedTeardown() (the
    # session-owned feed controller) — the WS-detach branch body is
    # byte-identical to the old stopFeed body.
    sf_start = MOD.index("function worldFeedTeardown() {")  # #311: was "function stopFeed() {"
    sf_branch = MOD.index("if (S.ws) {", sf_start)
    sf_end = MOD.index("\n  }\n", sf_branch)
    stopfeed_body = MOD[sf_branch:sf_end]
    assert "S.wsCursorSent = false;" in stopfeed_body
    detach = MOD.index("w.onclose = null;", sf_branch)
    rearm_sf = MOD.index("S.wsCursorSent = false;", sf_branch)
    close_call = MOD.index("w.close()", sf_branch)
    assert detach < rearm_sf < close_call
    # (b) onclose: inside the onclose body (m175 slices this block for the
    # banner negatives — the added line touches none of those literals)...
    oc_start = MOD.index("ws.onclose = () => {")
    oc_end = MOD.index("\n  };", oc_start)
    assert "S.wsCursorSent = false;" in MOD[oc_start:oc_end]
    # ...and precedes the reconnect scheduling inside onclose
    # (#311: the raw setTimeout(connectWs, ...) became the tracked,
    # token+navGen-checked armReconnect(delay) — same scheduling position).
    rearm_oc = MOD.index("S.wsCursorSent = false;", oc_start)
    assert rearm_oc < MOD.index("armReconnect(", oc_start)  # #311: was "setTimeout(connectWs"


# ---------- server-side #179 pins (backend/app/api/ws.py) ----------

def test_179_ws_py_handshake_pins():
    # F2: the handshake clamp must catch OverflowError (JSON 1e400 -> inf) —
    # garbage input clamps to 0, it must never kill the connection.
    assert WS_PY_TEXT.count("except (TypeError, ValueError, OverflowError):") == 1
    # the handshake window constant is declared exactly once (tests patch it)
    assert WS_PY_TEXT.count("WS_CURSOR_HANDSHAKE_TIMEOUT_S = None") == 1


# ---------- #177/#178 defense-in-depth literals unchanged ----------

def test_178_defense_in_depth_literals_unchanged():
    # bootCursor census identical to m176 (#262 recount; #311 recount):
    # 1 init field + 9 S. sites (#258 adds the hello-handler assign
    # S.bootCursor = data.cursor; #262 splits the old own-arrival gate site
    # into liveOwnArrival + the own-actor completion clause; #311 adds the
    # worldFeedHasLive gate read + the teardown reset)
    # #502: the census splits across app.js (init field + live-gate reads)
    # and session-controller.js (transport writes/reads); exact per-file
    # counts, same totals (10 / 9) as before the split.
    assert JS.count("bootCursor") == 5
    assert MOD.count("bootCursor") == 5
    assert JS.count("bootCursor") + MOD.count("bootCursor") == 10
    assert JS.count("S.bootCursor") == 4
    assert MOD.count("S.bootCursor") == 5
    assert JS.count("S.bootCursor") + MOD.count("S.bootCursor") == 9
    assert JS.count("bootCursor: Infinity") == 1
    # the CONTROL_CHANGED liveness gate keeps its exact bytes inside the
    # #262 combined gate (m176 owns it; the app-level gate stays in app.js)
    assert JS.count(CONTROL_CHANGED_GATE_BLOCK) == 1
    assert JS.count('e.event_type === "CONTROL_CHANGED"') == 1
    assert JS.count('location.hash === "#/world"') == 1
