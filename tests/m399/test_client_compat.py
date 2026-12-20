"""#399 PR4 A4 (client compatibility) — RED contract tests.

These tests pin the CLIENT side of presence (``backend/app/web/app.js`` +
``style.css``), executed for real inside the m307 vm harness (real app.js,
fake DOM / timers / controlled network boundary). They intentionally fail
against the pre-A4 tree and are expected RED until the client lands.

Pinned contract (the names below are part of the contract):

* Flag source: the client reads ``S.world.presence_authority_enabled`` from
  the ``GET /world`` payload (additive boolean). With the flag OFF the client
  sends ZERO ``/presence/*`` traffic and renders no indicator.
* Heartbeat: ``PRESENCE_HEARTBEAT_MS = 10000`` (spec §4.1: heartbeat 10 s,
  lease TTL 45 s). While PRESENT the client POSTs ``/presence/heartbeat``
  every 10 s with ``{character_id, client_instance_id, authority_epoch}``;
  the epoch is the one issued by ``POST /presence/join``. The first heartbeat
  is at the 10 s tick (never earlier).
* Reconnect: recovering a lost connection never replays a mutating request
  (no duplicate ``POST /actions`` / ``POST /scene/act``); only
  ``/presence/join`` + ``/presence/heartbeat`` resume. A retry starts within
  one heartbeat interval.
* Connection status: ``#presence-status`` (base class ``presence-status``)
  with one state class at a time: ``presence-connected`` (joined, last
  heartbeat accepted), ``presence-disconnected`` (transport just failed, no
  retry in flight yet), ``presence-reconnecting`` (a retry is in flight).

No production code is changed.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from tests.helpers import auth_client
from tests.m307.journey_harness import (
    CHAR1,
    WORLD,
    _base,
    _journey_responses,
    _resp,
    facts,
    run_scenarios,
    unhandled,
)
from tests.m399.test_arbiter import arbiter_env

from app.api.app import create_app

# Re-export the imported fixture so ruff treats it as a re-export (not an
# unused import) — same pattern as test_presence_api.py.
__all__ = ["arbiter_env"]

ROOT = Path(__file__).resolve().parents[2]
APP_JS = (ROOT / "backend" / "app" / "web" / "app.js").read_text(encoding="utf-8")
CSS = (ROOT / "backend" / "app" / "web" / "style.css").read_text(encoding="utf-8")

WORLD_ON = {**WORLD, "presence_authority_enabled": True}
WORLD_OFF = {**WORLD, "presence_authority_enabled": False}
JOIN_OK = _resp(200, {"authority_epoch": 7, "state": "PRESENT"})
HEARTBEAT_OK = _resp(200, {"ok": True, "authority_epoch": 7})
EPOCH = JOIN_OK["body"]["authority_epoch"]


def _presence_responses(world=WORLD_ON):
    """Boot map with the flag ON and the presence actor routes answered."""
    d = _base(world=world)
    d["/presence/join"] = JOIN_OK
    d["/presence/heartbeat"] = HEARTBEAT_OK
    return d


def _journey_presence(world=WORLD_ON):
    """The canonical journey map (mutations included) + presence routes."""
    d = _journey_responses()
    d["/world"] = _resp(200, world)
    d["/presence/join"] = JOIN_OK
    d["/presence/heartbeat"] = HEARTBEAT_OK
    return d


# ---------- vm driver helpers ----------

_JS = r"""
function postsMatching(prefix) {
  return globalThis.__net.log
    .filter((e) => String(e.url).indexOf(prefix) === 0)
    .map((e) => {
      let body = e.opts.body;
      try { body = JSON.parse(body); } catch (err) { /* keep raw */ }
      return { url: e.url, method: (e.opts.method || "GET").toUpperCase(), body };
    });
}
function presenceFacts() {
  const posts = postsMatching("/presence/");
  return {
    posts,
    joins: posts.filter((p) => p.url === "/presence/join").length,
    heartbeats: posts.filter((p) => p.url === "/presence/heartbeat").length,
  };
}
function mutationFacts() {
  return globalThis.__net.log.filter((e) => {
    const m = (e.opts.method || "GET").toUpperCase();
    return m === "POST" && (e.url === "/actions" || e.url === "/scene/act");
  }).map((e) => e.url);
}
function indicatorFacts() {
  const node = document.getElementById("presence-status");
  if (!node) return null;
  return { className: node.className, text: node.textContent };
}
"""

_TOKENS = {"__HB_OK__": json.dumps(HEARTBEAT_OK)}


def _driver(body):
    for token, value in _TOKENS.items():
        body = body.replace(token, value)
    return _JS + body


SCENARIOS = [
    # 1. Heartbeat cadence while PRESENT (10 s, never earlier).
    {
        "name": "HEARTBEAT_CADENCE",
        "initialHash": "#/world",
        "responses": _presence_responses(),
        "driver": _driver(
            "await __settle(); const boot = presenceFacts(); "
            "__advance(9999); await __settle(); const before = presenceFacts(); "
            "__advance(1); await __settle(); const first = presenceFacts(); "
            "__advance(10000); await __settle(); const second = presenceFacts(); "
            "globalThis.__result = { boot, before, first, second, "
            "indicator: indicatorFacts() };"
        ),
    },
    # 2. Reconnect: no mutating request is replayed, only presence resumes.
    {
        "name": "RECONNECT_NO_REPLAY",
        "initialHash": "#/world",
        "responses": _journey_presence(),
        "driver": _driver(
            "await __settle(); "
            "__clickButton('Осмотреть окрестности'); await __settle(); "
            "__clickButton('Магазин'); await __settle(); "
            "__clickButton('Пойти сюда'); await __settle(); "
            "const before = { presence: presenceFacts(), "
            "mutations: mutationFacts() }; "
            "__wsClose(); "
            "__setResponse('/presence/heartbeat', { __networkFail: true }); "
            "__advance(10000); await __settle(); "
            "const failed = { presence: presenceFacts(), "
            "mutations: mutationFacts(), indicator: indicatorFacts() }; "
            "__setResponse('/presence/heartbeat', __HB_OK__); "
            "__advance(20000); await __settle(); "
            "const recovered = { presence: presenceFacts(), "
            "mutations: mutationFacts(), indicator: indicatorFacts() }; "
            "globalThis.__result = { before, failed, recovered };"
        ),
    },
    # 3. Connection status: connected -> disconnected -> reconnecting -> connected.
    {
        "name": "INDICATOR_LIFECYCLE",
        "initialHash": "#/world",
        "responses": _presence_responses(),
        "driver": _driver(
            "await __settle(); const connected = indicatorFacts(); "
            "__setResponse('/presence/heartbeat', { __networkFail: true }); "
            "__advance(10000); await __settle(); "
            "const disconnected = indicatorFacts(); "
            "__setResponse('/presence/heartbeat', __HB_OK__); "
            "__hold('/presence/heartbeat'); "
            "__advance(10000); await __settle(); "
            "const reconnecting = indicatorFacts(); "
            "__release('/presence/heartbeat', __HB_OK__); await __settle(); "
            "const recovered = indicatorFacts(); "
            "globalThis.__result = { connected, disconnected, reconnecting, "
            "recovered };"
        ),
    },
    # 4. Flag OFF: legacy control, zero presence traffic, no indicator.
    {
        "name": "FLAG_OFF_QUIET",
        "initialHash": "#/world",
        "responses": _base(world=WORLD_OFF),
        "driver": _driver(
            "await __settle(); __advance(10000); await __settle(); "
            "globalThis.__result = { presence: presenceFacts(), "
            "indicator: indicatorFacts(), "
            "hasWorldShell: !!document.querySelector('.world-shell') };"
        ),
    },
]


@pytest.fixture(scope="module")
def results():
    return run_scenarios(SCENARIOS)


def _r(results, name):
    data = facts(results, name)
    assert unhandled(results, name) == [], (
        f"{name}: no unhandled errors may escape: {unhandled(results, name)}")
    return data


# ---------- 1. heartbeat ----------

def test_heartbeat_interval_constant_pinned():
    """Spec §4.1: client heartbeat 10 s (lease TTL 45 s)."""
    assert re.search(r"\bPRESENCE_HEARTBEAT_MS\s*=\s*10000\b", APP_JS), (
        "app.js must pin the client heartbeat interval as "
        "PRESENCE_HEARTBEAT_MS = 10000 (spec §4.1: heartbeat 10 s)")


def test_heartbeat_every_10s_while_present(results):
    r = _r(results, "HEARTBEAT_CADENCE")
    assert r["boot"]["joins"] == 1, "join exactly once on entering the game"
    assert r["boot"]["heartbeats"] == 0, "no heartbeat before the first tick"
    assert r["before"]["heartbeats"] == 0, "no heartbeat at 9 999 ms"
    assert r["first"]["heartbeats"] == 1, "first heartbeat at the 10 s tick"
    assert r["second"]["heartbeats"] == 2, "second heartbeat at 20 s"
    beats = [p for p in r["second"]["posts"] if p["url"] == "/presence/heartbeat"]
    for beat in beats:
        assert beat["method"] == "POST"
        body = beat["body"]
        assert body["character_id"] == CHAR1["id"]
        assert body["authority_epoch"] == EPOCH
        assert isinstance(body["client_instance_id"], str) and body["client_instance_id"]
    assert len({b["body"]["client_instance_id"] for b in beats}) == 1, (
        "one stable client instance id per tab")


# ---------- 2. reconnect ----------

def test_reconnect_does_not_replay_mutating_requests(results):
    r = _r(results, "RECONNECT_NO_REPLAY")
    assert r["before"]["mutations"] == ["/actions"], "one move command, one POST"
    assert r["failed"]["presence"]["heartbeats"] >= 1, (
        "a heartbeat failed on the lost link")
    assert r["recovered"]["mutations"] == ["/actions"], (
        "reconnect must not replay the mutating request")
    failed = r["failed"]["presence"]
    recovered = r["recovered"]["presence"]
    assert (recovered["joins"] + recovered["heartbeats"]
            > failed["joins"] + failed["heartbeats"]), (
        "presence traffic resumes after recovery")
    assert {p["url"] for p in recovered["posts"]} <= {
        "/presence/join", "/presence/heartbeat"}, "only presence traffic resumes"


# ---------- 3. connection status indicator ----------

_STATES = {"presence-connected", "presence-disconnected", "presence-reconnecting"}


def _state(ind):
    assert ind is not None, "the #presence-status indicator must be rendered"
    return {c for c in ind["className"].split() if c in _STATES}


def test_connection_status_indicator_states(results):
    r = _r(results, "INDICATOR_LIFECYCLE")
    assert _state(r["connected"]) == {"presence-connected"}
    assert _state(r["disconnected"]) == {"presence-disconnected"}
    assert _state(r["reconnecting"]) == {"presence-reconnecting"}
    assert _state(r["recovered"]) == {"presence-connected"}


def test_connection_indicator_css_declared():
    for cls in ("presence-status", "presence-connected",
                "presence-disconnected", "presence-reconnecting"):
        assert f".{cls}" in CSS, f"style.css must declare .{cls}"


# ---------- 4. flag OFF ----------

def test_flag_off_sends_zero_presence_traffic(results):
    r = _r(results, "FLAG_OFF_QUIET")
    assert r["presence"]["posts"] == [], "flag OFF: no join/heartbeat traffic"
    assert r["indicator"] is None, "flag OFF: no presence indicator"
    assert r["hasWorldShell"] is True, "legacy world view still works"


# ---------- 5. server /world contract (real app boot) ----------

def _flag_off_settings(env):
    return env.settings.model_copy(update={
        "world": env.settings.world.model_copy(
            update={"presence_authority_enabled": False}
        ),
    })


def _world_payload(env, settings):
    app = create_app(settings, env.factory)
    client = auth_client(app, settings, env.owner)
    try:
        response = client.get("/world")
    finally:
        client.close()
    assert response.status_code == 200, response.text
    return response.json()


def test_world_response_exposes_presence_flag(arbiter_env):
    """GET /world must expose the additive flag the client gates presence on.

    app.js reads ``S.world.presence_authority_enabled``; a payload without the
    key means the client can never learn the flag from the real response.
    """
    env = arbiter_env
    on = _world_payload(env, env.settings)
    off = _world_payload(env, _flag_off_settings(env))
    assert on["presence_authority_enabled"] is True
    assert off["presence_authority_enabled"] is False
