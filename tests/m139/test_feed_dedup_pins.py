"""Issue #139 pins — event feed dedup (WS + REST channel coordination).

RED-first pins for the two app.js changes that stop every event arriving
twice in S.feed now that the WebSocket is live on prod (#131/#137) while the
5 s REST poll keeps running:

- Change (a): pollEvents() delegates the REST events fetch to
  pollEventsFeed(), which early-returns while the WS is the live channel
  (readyState === 1). The interval keeps running and the A2 world-state
  refresh (clock/weather/map/tasks) still runs on EVERY tick — only the
  events fetch is skipped while the socket is the live channel; REST
  polling is the self-healing fallback for when the socket is down.
- Change (b): id-dedup at BOTH push sites. WS can re-deliver around a
  reconnect and the REST cursor path can re-fetch on a missed ack, so each
  site builds a Set of already-buffered ids, pushes/renders only fresh
  events, and skips the DOM re-render when nothing is fresh.

Regression guards pin the untouched invariants: the m124 byte-exact
WebSocket handshake line, the #132 console-quiet flags (S.authProbed /
S.visualDisabled set/clear counts), and the single S.feed declaration.
"""
import os
import subprocess

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
APP_JS = os.path.join(ROOT, "backend/app/web/app.js")
# R4 (#502): the live-event transport (WS + REST events fetch, cursor,
# dedupe) moved to the session-controller ES module; the moved literals are
# re-anchored there with IDENTICAL counts/patterns.
SESSION_JS = os.path.join(ROOT, "backend/app/web/session-controller.js")


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def test_feed_dedup_pins():
    """Issue #139: WS/REST channel coordination — no duplicate feed rows."""
    js = _read(APP_JS)
    mod = _read(SESSION_JS)

    # ---------- change (a): channel coordination in pollEvents ----------
    # R4 (#502): the transport moved to session-controller.js — the entry
    # keeps the callable pollEvents() adapter; the moved literals are pinned
    # in the module with identical counts/order.
    early = "if (S.ws && S.ws.readyState === 1) return;"
    assert mod.count(early) == 1
    assert "async function pollEvents() {" in js
    assert "async function pollEvents() {" in mod
    # pollEvents delegates the events fetch; the gate lives in the delegated
    # fetch, ahead of the REST fetch it short-circuits.
    assert mod.count("await pollEventsFeed();") == 1
    assert mod.index("async function pollEvents() {") < mod.index("await pollEventsFeed();")
    assert mod.index("async function pollEvents() {") < mod.index(early)
    assert mod.index(early) < mod.index("const data = await api(`/world/events?since=")
    # The documented fallback contract rides on a #139 comment marker, and the
    # A2 refresh is NOT skipped while WS is live (no frozen clock/weather):
    # the gate must live in the delegated fetch, AFTER the call site.
    assert "#139: WS is the live channel while connected" in mod
    assert mod.index("await pollEventsFeed();") < mod.index(early)

    # ---------- change (b): id-dedup at both push sites ----------
    # REST poll site and WS onmessage site each build the seen-set (#502 D7:
    # both feed the one shared batch-commit helper).
    assert mod.count("new Set(S.feed.map(e => e.id))") == 2

    # ---------- regression guards (counts unchanged vs base) ----------
    # m124: byte-exact WebSocket handshake line survives untouched (moved to
    # the session module).
    assert (
        mod.count("  const ws = new WebSocket(`${proto}://${location.host}/ws`);") == 1
    )
    # #132 console-quiet flags: api() 401 deauth marks the session probed-dead
    # (#311) so the reroute cannot resurrect it from a stale /auth/me 200.
    assert js.count("S.authProbed = true") == 2
    # #439: creator back-to-login joins popup confirm and logout.
    assert js.count("S.authProbed = false") == 3
    assert js.count("S.visualDisabled = true") == 1
    assert js.count("S.visualDisabled = false") == 1
    # S.feed is declared exactly once in the S init line.
    assert js.count("feed: [],") == 1

    # ---------- syntax gate (m121 subprocess style) ----------
    result = subprocess.run(
        ["node", "--check", APP_JS],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    result = subprocess.run(
        ["node", "--check", SESSION_JS],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
