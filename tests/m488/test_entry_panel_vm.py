"""#488 — entry panel + segment walk via the real app.js (Node VM harness).

The entry panel is fed by world/locations/tasks/offers (GET-only). It never
creates offers. The station action opens the station place; each waypoint
(garden -> trail -> station -> pier) is walked through the existing UI
confirmation path (`Пойти сюда` -> POST /actions MOVE); the pier place
shows Anna as a real nearby NPC with «Поговорить».
"""

from __future__ import annotations

from tempfile import TemporaryDirectory

import pytest

from tests.m307 import journey_harness
from tests.m307.journey_harness import (
    CATALOG as BASE_CATALOG,
)
from tests.m307.journey_harness import (
    CHAR1,
    WEATHER_OFF,
    _base,
    _resp,
    facts,
    unhandled,
)

SETTLEMENT = BASE_CATALOG[0]
GARDEN = {"id": 2, "name": "Огород", "type": "garden", "x": 44, "y": 55,
          "parent_id": 1, "occupants": []}
TRAIL = {"id": 3, "name": "Тропа", "type": "trail", "x": 43, "y": 65,
         "parent_id": 1, "occupants": []}
STATION = {"id": 4, "name": "Станция", "type": "station", "x": 42, "y": 75,
           "parent_id": 1, "occupants": []}
PIER = {"id": 7, "name": "Причал", "type": "pier", "x": 46, "y": 91,
        "parent_id": None,
        "occupants": [{"id": "npc_anna_demo", "name": "Анна Ким",
                       "kind": "npc"}]}
# Keep the 7 keyed POI types so the Living Map mounts normally.
CATALOG = [SETTLEMENT, GARDEN, TRAIL, STATION, *BASE_CATALOG[1:6], PIER]
WORLD = {
    "id": 1, "seed": 42, "game_timestamp": 480, "day": 0,
    "creatures": [{"id": "exila_1", "kind": "exila", "name": "Эксила",
                   "location_id": 7, "state": "pier_greeting"}],
    "next_event": {"kind": "exila_schedule", "at_game_ts": 600,
                   "label": "Эксила: у причала"},
}
CHAR = {**CHAR1, "location_id": 1, "offers_enabled": True, "is_owner": True}
OFFERS = {"offers": [
    {"id": 11, "kind": "help_unload", "state": "offered",
     "npc_id": "npc_anna_demo", "npc_name": "Анна Ким",
     "expires_game_ts": 1080, "task_id": None, "gift_object_id": None,
     "observation_id": None, "game_day": 0},
]}

DRIVER = """
    await __settle();
    const node = selector => document.querySelector(selector);
    const all = selector => document.querySelectorAll(selector);
    const page = () => node('#app')?.textContent ?? '';
    const button = label => all('button').find(el => el.textContent === label);
    async function click(label) {
      const found = button(label);
      if (!found) throw Error('Missing control: ' + label);
      found.click();
      await __settle();
      await __settle();
    }
    const calls = (from = 0) => __net.log.slice(from).map(e => [
      (e.opts.method || 'GET').toUpperCase(), e.url,
      e.opts.body ? JSON.parse(e.opts.body) : null,
    ]);
    const writes = () => calls().filter(([m]) => m !== 'GET' && m !== 'HEAD');
    async function visit(hash) {
      __setHash(hash);
      for (let i = 0; i < 12; i++) { await __settle(); }
    }
    const panel = () => node('.m3-entry-activities');
"""


@pytest.fixture(autouse=True)
def isolate_harness_files(monkeypatch):
    with TemporaryDirectory(prefix="m488-vm-", dir="/tmp/opencode") as scratch:
        monkeypatch.setattr(journey_harness, "SCRATCH", scratch)
        yield


def _responses(catalog=CATALOG, char=CHAR, world=WORLD, offers=OFFERS):
    responses = {
        **_base(char=char, catalog=catalog, world=world, weather=WEATHER_OFF),
        "/characters/1/offers": _resp(200, offers),
        "/characters/1/tasks": _resp(200, {
            "active": [{"id": 77, "status": "active", "task_type": "EAT"}],
            "planned": [], "recent_terminal": []}),
        "/actions": _resp(201, {"task_id": 501, "task_type": "MOVE",
                                "task_label": "Перемещение",
                                "status": "planned"}),
        "/actions/501": _resp(200, {"id": 501, "status": "planned",
                                    "task_type": "MOVE"}),
        "/locations/1/objects": _resp(200, []),
        "/locations/2/objects": _resp(200, []),
        "/locations/3/objects": _resp(200, []),
        "/locations/4/objects": _resp(200, []),
        "/locations/7/objects": _resp(200, []),
        "/characters/1/return-summary": _resp(200, {
            "state": "first", "boundary": "acknowledged_snapshot", "through": 0,
            "next": 0, "has_more": False, "game_timestamp": 480,
            "hero": {"alive": True, "location": None},
            "tasks": {"active": [], "planned": [], "completed": []},
            "events": []}),
        "/characters/1/return-checkpoint": _resp(200, {
            "event_id": 0, "game_timestamp": 480}),
    }
    for loc in catalog:
        responses[f"/locations/{loc['id']}"] = _resp(200, loc)
    return responses


def _run(driver, *, responses=None, initial="#/world"):
    result = journey_harness.run_scenarios([{
        "name": "journey",
        "initialHash": initial,
        "responses": responses or _responses(),
        "driver": DRIVER + driver + "\n await __settle();",
    }])
    assert unhandled(result, "journey") == []
    return facts(result, "journey")


def test_entry_panel_shows_activities_next_event_and_reads_only():
    r = _run("""
        const start = __net.log.length;
        const facts = {
          mounted: !!node('.world-shell'),
          panel: !!panel(),
          text: panel()?.textContent ?? '',
          next: node('#entry-next-event')?.textContent ?? '',
          station: !!node('.m3-entry-station'),
          inspect: !!node('.m3-entry-inspect'),
          reopen: !!node('.m3-entry-reopen'),
          exila: node('.m3-entry-exila')?.textContent ?? '',
          offers: all('.m3-entry-offer').map(n => n.textContent),
          task: node('.m3-entry-task')?.textContent ?? '',
          writes: writes(),
          calls: calls(0).map(([m, u]) => m + ' ' + u),
        };
        globalThis.__result = facts;
    """)
    assert r["mounted"] and r["panel"]
    assert "Дальше:" in r["next"]
    assert "Эксила: у причала" in r["next"]
    assert "Эксила сейчас: Причал" in r["exila"]
    assert r["station"] and r["inspect"] and r["reopen"]
    assert r["offers"] == ["Анна предлагает помочь"]
    assert "Сейчас:" in r["task"]
    # Entry never creates offers or tasks: the only write is the existing
    # common-time return checkpoint, never an offer/action/create POST.
    assert all("/offers" not in w[1] for w in r["writes"])
    assert all(w[1] != "/actions" for w in r["writes"])
    assert all(w[1] != "/characters" for w in r["writes"])
    assert all(
        w[1] in ("/characters/1/return-checkpoint",) for w in r["writes"]), r["writes"]
    assert "GET /characters/1/offers" in r["calls"]
    assert "GET /locations" in r["calls"]


def test_segment_walk_through_station_place_and_anna_at_pier():
    r = _run("""
        const start = __net.log.length;
        // Station action from the entry panel opens the station place.
        await click('К станции');
        const atStation = {
          hash: location.hash,
          shell: !!node('.place-shell'),
          text: node('.place-context')?.textContent ?? '',
          cta: !!node('.place-cta'),
        };
        // Walk each waypoint through the existing UI confirm (Пойти сюда).
        const moves = [];
        for (const [hash, locId] of [['#/location/2', 2], ['#/location/3', 3],
                                     ['#/location/4', 4], ['#/location/7', 7]]) {
          await visit(hash);
          const cta = all('.place-cta').find(b => b.textContent.trim() === 'Пойти сюда');
          cta.click();
          await __settle();
          await __settle();
          moves.push(locId);
        }
        // Anna is a real occupant at the pier with the dialogue affordance
        // (the current-place branch: the hero arrives at the pier).
        const arrived = { ...__S.character, location_id: 7 };
        __S.character = arrived;
        __setResponse('/characters/1', { status: 200, body: arrived });
        __setResponse('/characters/by-user/1', { status: 200, body: [arrived] });
        await visit('#/world');
        await visit('#/location/7');
        const atPier = {
          hash: location.hash,
          nearby: node('.place-nearby-row')?.textContent ?? '',
          talk: !!all('button').find(b => b.textContent === 'Поговорить'),
        };
        const actionWrites = writes().filter(([m, u]) => m === 'POST' && u === '/actions');
        globalThis.__result = {
          atStation, moves, atPier,
          moveLocations: actionWrites.map(([, , body]) => body.params.location_id),
          writes: actionWrites,
          allCalls: calls(start).filter(([m]) => m !== 'GET'),
        };
    """)
    assert r["atStation"]["hash"] == "#/location/4"
    assert r["atStation"]["shell"]
    assert "Станция" in r["atStation"]["text"]
    assert r["atStation"]["cta"]
    assert r["moves"] == [2, 3, 4, 7]
    assert r["moveLocations"] == [2, 3, 4, 7]
    assert all(w[2]["action_type"] == "MOVE" for w in r["writes"])
    assert all(w[2]["params"]["location_id"] in (2, 3, 4, 7) for w in r["writes"])
    assert "#/location/7" == r["atPier"]["hash"]
    assert "Анна Ким" in r["atPier"]["nearby"]
    assert r["atPier"]["talk"]


def test_panel_alternatives_when_exila_absent_and_no_inspect_without_target():
    world = {**WORLD, "creatures": []}
    catalog = [loc for loc in CATALOG if loc["id"] != 1]  # current loc missing
    responses = _responses(
        catalog=catalog, world=world,
        char={**CHAR, "location_id": 99},
        offers={"offers": []},
    )
    r = _run("""
        globalThis.__result = {
          exila: node('.m3-entry-exila')?.textContent ?? '',
          station: !!node('.m3-entry-station'),
          inspect: !!node('.m3-entry-inspect'),
          offers: all('.m3-entry-offer').length,
          reopen: !!node('.m3-entry-reopen'),
          worldShell: !!node('.world-shell'),
        };
    """, responses=responses)
    # Exila absent: honest alternatives line + station action retained.
    assert "Эксилы сейчас нет рядом" in r["exila"]
    assert r["station"] is True
    assert r["reopen"] is True
    # Inspect only for a real current-location target.
    assert r["inspect"] is False
    # No offered items -> no offer rows invented.
    assert r["offers"] == 0
    assert r["worldShell"] is True
