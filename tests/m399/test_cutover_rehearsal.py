"""#399 PR4 A4 (cutover rehearsal) — RED contract tests.

ON→OFF rehearsal on the REAL ``backend/app/web/app.js`` inside the m307 vm
harness (fake DOM / timers / controlled network boundary), plus focused
flag-OFF baseline pins. Expected RED until the client presence lands.

Pinned contract (the names below are part of the contract):

* Flag source: ``S.world.presence_authority_enabled`` from ``GET /world``.
* ON: the client joins, heartbeats every 10 s and the legacy command path
  keeps working alongside (one ``POST /actions`` for one move).
* Cutover: when ``/world`` flips to OFF (and the presence routes answer 404,
  as they are unmounted under the flag) the client stops presence traffic;
  the legacy command path keeps working; no user-facing
  AUTONOMOUS/GUIDED/DIRECT mode selector is introduced.
* OFF baseline: zero ``/presence/*`` traffic, no indicator, and app.js
  references the ``presence_authority_enabled`` gate.

No production code is changed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.m307.journey_harness import (
    CHAR1,
    TASK_30701,
    WORLD,
    _base,
    _journey_responses,
    _resp,
    _tasks_resp,
    facts,
    run_scenarios,
    unhandled,
)

ROOT = Path(__file__).resolve().parents[2]
APP_JS = (ROOT / "backend" / "app" / "web" / "app.js").read_text(encoding="utf-8")

WORLD_ON = {**WORLD, "presence_authority_enabled": True}
WORLD_OFF = {**WORLD, "presence_authority_enabled": False}
JOIN_OK = _resp(200, {"authority_epoch": 7, "state": "PRESENT"})
HEARTBEAT_OK = _resp(200, {"ok": True, "authority_epoch": 7})
HEARTBEAT_GONE = _resp(404, {"detail": "not found"})
CHAR_AT_2 = {**CHAR1, "location_id": 2}
TASKS_MOVE_DONE = _tasks_resp(recent=[TASK_30701])


def _journey_presence(world=WORLD_ON):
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
function snapshot() {
  return { presence: presenceFacts(), mutations: mutationFacts(),
           indicator: indicatorFacts() };
}
function modeSelectors() {
  const modes = { AUTONOMOUS: 1, GUIDED: 1, DIRECT: 1 };
  const hits = [];
  for (const sel of document.querySelectorAll("select")) {
    for (const opt of sel._children) {
      if (opt.nodeType !== 1) continue;
      for (const v of [String(opt.value || ""),
                       String(opt.getAttribute("value") || "")]) {
        if (modes[v]) hits.push("option:" + v);
      }
      const text = String(opt.textContent || "").trim();
      if (modes[text]) hits.push("option-text:" + text);
    }
  }
  for (const btn of document.querySelectorAll("button")) {
    const text = String(btn.textContent || "").trim();
    if (modes[text]) hits.push("button:" + text);
  }
  const ind = document.getElementById("presence-status");
  if (ind) {
    const text = String(ind.textContent || "");
    for (const mode of Object.keys(modes)) {
      if (text.indexOf(mode) >= 0) hits.push("indicator:" + mode);
    }
  }
  return hits;
}
"""

_TOKENS = {
    "__HB_OK__": json.dumps(HEARTBEAT_OK),
    "__WORLD_OFF__": json.dumps(WORLD_OFF),
    "__CHAR_AT_2__": json.dumps(CHAR_AT_2),
    "__TASKS_MOVE_DONE__": json.dumps(TASKS_MOVE_DONE),
}


def _driver(body):
    for token, value in _TOKENS.items():
        body = body.replace(token, value)
    return _JS + body


SCENARIOS = [
    # 5. ON -> OFF rehearsal: presence stops, legacy path keeps working.
    {
        "name": "ON_TO_OFF_REHEARSAL",
        "initialHash": "#/world",
        "responses": _journey_presence(),
        "driver": _driver(
            "await __settle(); "
            "__clickButton('Осмотреть окрестности'); await __settle(); "
            "__clickButton('Магазин'); await __settle(); "
            "__clickButton('Пойти сюда'); await __settle(); "
            "__advance(10000); await __settle(); "
            "const before = snapshot(); "
            "__setResponse('/characters/1', { status: 200, body: __CHAR_AT_2__ }); "
            "__setResponse('/characters/1/tasks', __TASKS_MOVE_DONE__); "
            "await __call('pollEvents'); await __settle(); "
            "__setResponse('/world', { status: 200, body: __WORLD_OFF__ }); "
            "__setResponse('/presence/heartbeat', "
            "{ status: 404, body: { detail: 'not found' } }); "
            "await __call('viewWorld'); await __settle(); "
            "__advance(10000); await __settle(); "
            "const flipped = snapshot(); "
            "__advance(20000); await __settle(); "
            "const quiet = snapshot(); "
            "__clickButton('Посёлок'); await __settle(); "
            "__clickButton('Пойти сюда'); await __settle(); "
            "const legacy = snapshot(); "
            "globalThis.__result = { before, flipped, quiet, legacy, "
            "modes: modeSelectors() };"
        ),
    },
    # 6. Flag OFF baseline: no presence routes/state in the client.
    {
        "name": "FLAG_OFF_BASELINE",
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


# ---------- 5. ON -> OFF rehearsal ----------

def test_on_to_off_cutover_rehearsal(results):
    r = _r(results, "ON_TO_OFF_REHEARSAL")
    assert r["before"]["presence"]["joins"] >= 1, "joined while the flag was ON"
    assert r["before"]["presence"]["heartbeats"] >= 1, "heartbeat while ON"
    assert r["before"]["mutations"] == ["/actions"], "one legacy move while ON"
    flipped = r["flipped"]["presence"]
    quiet = r["quiet"]["presence"]
    assert (quiet["joins"] + quiet["heartbeats"]
            == flipped["joins"] + flipped["heartbeats"]), (
        "after the flag flips OFF the client stops presence traffic")
    assert r["quiet"]["mutations"] == ["/actions"], (
        "no mutating request is replayed during the cutover")
    assert r["legacy"]["mutations"] == ["/actions", "/actions"], (
        "the legacy command path still works after the cutover")
    assert r["modes"] == [], (
        "no user-facing AUTONOMOUS/GUIDED/DIRECT mode selector appears")


# ---------- 6. flag OFF baseline ----------

def test_flag_off_baseline_no_presence(results):
    r = _r(results, "FLAG_OFF_BASELINE")
    assert r["presence"]["posts"] == [], "flag OFF: no presence traffic"
    assert r["indicator"] is None, "flag OFF: no presence indicator"
    assert r["hasWorldShell"] is True, "legacy world view still works"


def test_flag_gate_referenced_in_app_js():
    assert "presence_authority_enabled" in APP_JS, (
        "the client presence controller must be gated on "
        "presence_authority_enabled")
