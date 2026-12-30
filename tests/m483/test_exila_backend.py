"""#477 PR-6 — Exila concierge cat: schema, schedule, phase, projection, interact.

Real file SQLite fixtures (the concurrency test needs separate connections).
Backend contract under test:
- world_creatures singleton per world for kind='exila' (partial unique index);
- stateless schedule derivation (hours → state/location role) and the
  session-gated engine phase emitting CREATURE_MOVED only on change;
- GET /world top-level additive `creatures` + GET /creatures projection
  `{id, kind, name, location_id, state}`; GET /locations stays a bare array
  with the unchanged occupant shape (m22 pins intact);
- POST /creatures/{id}/interact: pet/call/gaze, NOT_HERE / EXILA_ABSENT,
  foreign character denied, receipt replay yields one effect.
"""

import pathlib
import threading
import uuid

import pytest
from sqlalchemy import inspect as sqla_inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.api.app import create_app
from app.config.config import load_config
from app.db.models import (
    Character,
    CharacterCommandReceipt,
    CharacterGoal,
    CharacterPresence,
    CharacterTask,
    CommandReceipt,
    Location,
    WorldClock,
    WorldCreature,
    WorldEvent,
    bootstrap,
    create_engine_factory,
)
from app.events.events import EventType, log_event
from app.presence import lease as lease_module
from app.simulation import engine as engine_module
from app.simulation.engine import (
    EXILA_DESCRIPTOR,
    EXILA_NAME,
    PET_COOLDOWN_MINUTES,
    derived_state,
    ensure_exila,
    run_creatures_phase,
    schedule_window_start,
)
from app.world.seed_world import seed_world
from tests.helpers import auth_client, make_user

CONFIG_PATH = pathlib.Path(__file__).resolve().parents[2] / "config" / "default.yaml"
SETTINGS = load_config(str(CONFIG_PATH))
PIER_TS = 6 * 60       # hour 6 → pier_greeting at the pier
ROAM_TS = 10 * 60      # hour 10 → roaming at the settlement
HOME_TS = 20 * 60      # hour 20 → resting_home at the first house
AWAY_TS = 23 * 60      # hour 23 → boat_away (location_id NULL)


def _make_world(tmp_path, timestamp=PIER_TS, *, seed_phase=True, flag_on=False):
    tmp_path = pathlib.Path(tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)
    settings = SETTINGS.model_copy(update={
        "persistence": SETTINGS.persistence.model_copy(
            update={"db_path": str(tmp_path / "exila.db")}
        ),
        "world": SETTINGS.world.model_copy(update={
            "presence_authority_enabled": flag_on,
            "live_tick_enabled": False,
        }),
    })
    engine = create_engine_factory(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    wid = settings.world.world_id
    with factory() as s:
        bootstrap(engine, settings, seed=42)
        seed_world(s, settings, wid)
        clock = s.query(WorldClock).filter_by(world_id=wid).first()
        clock.game_timestamp = timestamp
        s.commit()
    with factory() as s:
        pier = s.query(Location).filter_by(world_id=wid, type="pier").order_by(Location.id).first()
        settlement = (
            s.query(Location).filter_by(world_id=wid, type="settlement")
            .order_by(Location.id).first()
        )
        house = (
            s.query(Location).filter_by(world_id=wid, type="house")
            .order_by(Location.id).first()
        )
        locs = {"pier": pier.id, "settlement": settlement.id, "house": house.id}
    app = create_app(settings, factory)
    with factory() as s:
        owner = make_user(s, "exila_owner", "exila_owner@x.com")
        stranger = make_user(s, "exila_stranger", "exila_stranger@x.com")
    client = auth_client(app, settings, owner)
    created = client.post("/characters", json={"name": "Мария Кошкина", "sex": "F", "age": 25})
    assert created.status_code == 201, created.text
    cid = created.json()["id"]
    with factory() as s:
        char = s.get(Character, cid)
        char.location_id = locs["pier"]
        char.home_location_id = None
        s.commit()
        if seed_phase:
            run_creatures_phase(s, wid, timestamp, settings)
            s.commit()
    return {
        "settings": settings, "engine": engine, "factory": factory, "app": app,
        "wid": wid, "locs": locs, "client": client, "cid": cid,
        "owner": owner, "stranger": stranger,
    }


def _set_clock(factory, wid, timestamp):
    with factory() as s:
        clock = s.query(WorldClock).filter_by(world_id=wid).first()
        clock.game_timestamp = timestamp
        s.commit()


def _creature_row(factory, wid):
    with factory() as s:
        return s.query(WorldCreature).filter_by(world_id=wid, kind="exila").first()


def _creature_id(client):
    response = client.get("/creatures")
    assert response.status_code == 200, response.text
    return response.json()["creatures"][0]["id"]


@pytest.fixture()
def world(tmp_path):
    return _make_world(tmp_path)


# ---------- 1. schedule derivation (pure, deterministic) ----------

@pytest.mark.parametrize("ts,state,role", [
    (6 * 60, "pier_greeting", "pier"),
    (9 * 60 + 59, "pier_greeting", "pier"),
    (10 * 60, "roaming", "settlement"),
    (15 * 60 + 59, "roaming", "settlement"),
    (16 * 60, "pier_greeting", "pier"),
    (19 * 60 + 59, "pier_greeting", "pier"),
    (20 * 60, "resting_home", "home"),
    (22 * 60 + 59, "resting_home", "home"),
    (23 * 60, "boat_away", None),
    (0, "boat_away", None),
    (5 * 60 + 59, "boat_away", None),
    (1440 + 6 * 60, "pier_greeting", "pier"),
])
def test_derived_state_schedule_table(ts, state, role):
    assert derived_state(ts, 42) == (state, role)
    assert derived_state(ts) == (state, role)


# ---------- 2. singleton seeding (idempotent + concurrent race) ----------

def test_ensure_exila_idempotent_and_partial_unique_index(world):
    with world["factory"]() as s:
        first = ensure_exila(s, world["wid"], timestamp=PIER_TS)
        s.commit()
        assert first.id == f"exila_{world['wid']}"
        assert first.kind == "exila" and first.name == EXILA_NAME
        assert first.descriptor_text == EXILA_DESCRIPTOR
        assert first.location_id == world["locs"]["pier"]
        assert first.state == "pier_greeting"
        assert first.interactions_count == 0
    with world["factory"]() as s:
        again = ensure_exila(s, world["wid"], timestamp=PIER_TS)
        s.commit()
        assert again.id == first.id
        assert s.query(WorldCreature).filter_by(world_id=world["wid"]).count() == 1

    indexes = sqla_inspect(world["engine"]).get_indexes("world_creatures")
    assert any(i["name"] == "uq_world_creatures_exila_world" and i["unique"]
               for i in indexes), indexes
    # The partial unique index blocks a second exila row.
    with world["factory"]() as s:
        s.add(WorldCreature(
            id="exila_dup", world_id=world["wid"], kind="exila", name="Дубль",
            state="boat_away", location_id=None, descriptor_text="",
        ))
        with pytest.raises(IntegrityError):
            s.flush()
        s.rollback()


def test_ensure_exila_concurrent_yields_one_row(tmp_path):
    settings = SETTINGS.model_copy(update={
        "persistence": SETTINGS.persistence.model_copy(
            update={"db_path": str(tmp_path / "race.db")}
        ),
    })
    engine = create_engine_factory(settings)
    wid = settings.world.world_id
    bootstrap(engine, settings, seed=42)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    barrier = threading.Barrier(4)
    ids, errors = [], []

    def worker():
        try:
            barrier.wait(timeout=10)
            with SessionFactory() as s:
                row = ensure_exila(s, wid, timestamp=PIER_TS)
                s.commit()
                ids.append(row.id)
        except Exception as exc:  # pragma: no cover - assertion reports it
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
        assert not t.is_alive(), "concurrent ensure_exila thread wedged"
    assert errors == [], errors
    assert len(ids) == 4 and len(set(ids)) == 1
    with SessionFactory() as s:
        assert s.query(WorldCreature).filter_by(world_id=wid, kind="exila").count() == 1


# ---------- 3. phase reconcile: one CREATURE_MOVED per change ----------

def test_phase_emits_creature_moved_once_on_change(world):
    wid = world["wid"]
    factory = world["factory"]
    # First reconcile creates the row at the derived state — NO event.
    with factory() as s:
        row = run_creatures_phase(s, wid, PIER_TS, world["settings"])
        s.commit()
        assert row.state == "pier_greeting"
        assert row.location_id == world["locs"]["pier"]
        events = s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_MOVED.value).all()
        assert events == []
    # Same tick again: no writes, no duplicates.
    with factory() as s:
        run_creatures_phase(s, wid, PIER_TS, world["settings"])
        s.commit()
        assert s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_MOVED.value).count() == 0
    # Crossing into roaming emits exactly one event.
    with factory() as s:
        row = run_creatures_phase(s, wid, ROAM_TS, world["settings"])
        s.commit()
        assert row.state == "roaming"
        assert row.location_id == world["locs"]["settlement"]
    with factory() as s:
        events = s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_MOVED.value).order_by(WorldEvent.id).all()
        assert len(events) == 1
        payload = __import__("json").loads(events[0].payload)
        assert payload["name"] == EXILA_NAME
        assert payload["state"] == "roaming"
        assert payload["from_location"] == world["locs"]["pier"]
        assert payload["to_location"] == world["locs"]["settlement"]
        assert events[0].actor_id == f"exila_{wid}"
        assert events[0].location_id == world["locs"]["settlement"]
    # Second tick at the same timestamp: still one event.
    with factory() as s:
        run_creatures_phase(s, wid, ROAM_TS, world["settings"])
        s.commit()
        assert s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_MOVED.value).count() == 1
    # Jump 10:00 → 20:00 crosses TWO boundaries chronologically:
    # 16:00 pier_greeting (settlement → pier) then 20:00 resting_home
    # (pier → first house) — final state resting_home at the house.
    with factory() as s:
        row = run_creatures_phase(s, wid, HOME_TS, world["settings"])
        s.commit()
        assert row.state == "resting_home"
        assert row.location_id == world["locs"]["house"]
        assert row.last_reconciled_ts == HOME_TS
    with factory() as s:
        events = s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_MOVED.value).order_by(WorldEvent.id).all()
        assert len(events) == 3
        p1 = __import__("json").loads(events[1].payload)
        p2 = __import__("json").loads(events[2].payload)
        assert (events[1].game_timestamp, p1["state"]) == (16 * 60, "pier_greeting")
        assert p1["to_location"] == world["locs"]["pier"]
        assert (events[2].game_timestamp, p2["state"]) == (HOME_TS, "resting_home")
        assert p2["to_location"] == world["locs"]["house"]
    # boat_away → location_id NULL, one more event.
    with factory() as s:
        row = run_creatures_phase(s, wid, AWAY_TS, world["settings"])
        s.commit()
        assert row.state == "boat_away"
        assert row.location_id is None
        assert s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_MOVED.value).count() == 4


def test_engine_step_runs_creatures_phase_session_gated(world):
    from app.simulation.engine import Engine, TickScheduler
    from app.simulation.engine import WorldClock as EngineClock

    wid = world["wid"]
    factory = world["factory"]
    _set_clock(factory, wid, 0)
    clock = EngineClock(0)
    scheduler = TickScheduler()
    engine = Engine(clock, scheduler)
    with factory() as s:
        clock_row = s.query(WorldClock).filter_by(world_id=wid).first()
        clock_row.game_timestamp = 0
        s.commit()
    with factory() as s:
        engine.clock.timestamp = 359
        engine.step(1, session=s, world_id=wid, settings=world["settings"])
        s.commit()
    assert "creatures" in scheduler.history
    row = _creature_row(factory, wid)
    assert row.state == "pier_greeting" and row.location_id == world["locs"]["pier"]
    # Session=None keeps the legacy history shape (no creatures phase).
    legacy = Engine(EngineClock(0), TickScheduler())
    legacy.step(1, session=None, world_id=wid, settings=world["settings"])
    assert "creatures" not in legacy.scheduler.history


# ---------- 4. projections: /world, /creatures, /locations untouched ----------

def test_world_and_creatures_projection_shape(world):
    client = world["client"]
    world_resp = client.get("/world")
    assert world_resp.status_code == 200
    body = world_resp.json()
    assert isinstance(body["creatures"], list) and len(body["creatures"]) == 1
    creature = body["creatures"][0]
    assert set(creature) == {"id", "kind", "name", "location_id", "state"}
    assert creature["kind"] == "exila"
    assert creature["name"] == "Эксила"
    assert creature["state"] == "pier_greeting"
    assert creature["location_id"] == world["locs"]["pier"]

    creatures_resp = client.get("/creatures")
    assert creatures_resp.status_code == 200
    assert creatures_resp.json() == {"creatures": body["creatures"]}
    assert auth_client(world["app"], world["settings"], world["owner"]).get(
        "/creatures").status_code == 200
    from fastapi.testclient import TestClient
    assert TestClient(world["app"]).get("/creatures").status_code == 401


def test_locations_stay_bare_array_with_unchanged_occupants(world):
    client = world["client"]
    response = client.get("/locations")
    assert response.status_code == 200
    locations = response.json()
    assert isinstance(locations, list) and locations
    for loc in locations:
        assert "creatures" not in loc, "creatures must not ride the /locations rows"
        assert loc["occupants_count"] == len(loc["occupants"])
        for occupant in loc["occupants"]:
            assert set(occupant) == {"id", "name", "kind"}
            assert occupant["kind"] in {"player", "npc"}
            assert occupant["name"] != "Эксила"
    # The creature is present at the pier but never enters the occupant roster.
    pier = next(loc for loc in locations if loc["id"] == world["locs"]["pier"])
    assert pier["occupants"]


def test_boat_away_window_projection_by_game_time(world):
    factory, wid = world["factory"], world["wid"]
    _set_clock(factory, wid, AWAY_TS)
    with factory() as s:
        run_creatures_phase(s, wid, AWAY_TS, world["settings"])
        s.commit()
    body = world["client"].get("/world").json()
    creature = body["creatures"][0]
    assert creature["state"] == "boat_away"
    assert creature["location_id"] is None
    # Still listed by /creatures, still absent from /locations occupants.
    listed = world["client"].get("/creatures").json()["creatures"]
    assert listed == [creature]
    locs = world["client"].get("/locations").json()
    assert all("creatures" not in loc for loc in locs)


# ---------- 5. interact endpoint ----------

def test_interact_pet_call_gaze_happy_and_event_text(world):
    client, factory, wid = world["client"], world["factory"], world["wid"]
    cid = _creature_id(client)
    pet = client.post(f"/creatures/{cid}/interact", json={"action": "pet"})
    assert pet.status_code == 200, pet.text
    assert pet.json() == {
        "ok": True, "action": "pet", "state": "pier_greeting", "interactions_count": 1,
    }
    row = _creature_row(factory, wid)
    assert row.interactions_count == 1
    assert row.last_interaction_ts == PIER_TS

    call = client.post(f"/creatures/{cid}/interact", json={"action": "call"})
    assert call.status_code == 200, call.text
    assert call.json() == {
        "ok": True, "action": "call", "state": "pier_greeting", "interactions_count": 1,
    }

    # gaze: no home → pier fallback; then home; then queued goal target.
    gaze = client.post(f"/creatures/{cid}/interact", json={"action": "gaze"})
    assert gaze.status_code == 200, gaze.text
    assert gaze.json()["suggested_location_id"] == world["locs"]["pier"]
    with factory() as s:
        char = s.get(Character, world["cid"])
        char.home_location_id = world["locs"]["house"]
        s.commit()
    gaze_home = client.post(f"/creatures/{cid}/interact", json={"action": "gaze"})
    assert gaze_home.json()["suggested_location_id"] == world["locs"]["house"]
    with factory() as s:
        char = s.get(Character, world["cid"])
        char.home_location_id = None
        s.add(CharacterGoal(
            world_id=wid, character_id=char.id, goal_type="find_home",
            params={"location_id": world["locs"]["settlement"]}, status="queued",
            source_text="найти дом", created_at=PIER_TS, updated_at=PIER_TS,
        ))
        s.commit()
    gaze_goal = client.post(f"/creatures/{cid}/interact", json={"action": "gaze"})
    assert gaze_goal.json()["suggested_location_id"] == world["locs"]["settlement"]

    with factory() as s:
        row = s.query(WorldCreature).filter_by(world_id=wid).first()
        assert row.interactions_count == 1  # only pet counts interactions
        events = s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_INTERACTED.value).all()
        assert len(events) == 5
    feed = client.get("/world/events?since=0&limit=100").json()
    pet_event = next(ev for ev in feed if ev["event_type"] == "CREATURE_INTERACTED")
    assert "Эксила" in pet_event["text"] and "погладила" in pet_event["text"]
    assert "кто-то" not in pet_event["text"]


def test_interact_preconditions_and_foreign_denied(world):
    client, factory, wid = world["client"], world["factory"], world["wid"]
    cid = _creature_id(client)
    # Unknown action → 422.
    assert client.post(f"/creatures/{cid}/interact", json={"action": "jump"}).status_code == 422
    # Unknown creature → 404.
    assert client.post("/creatures/nope/interact", json={"action": "pet"}).status_code == 404
    # NOT_HERE: hero away from the creature's location.
    with factory() as s:
        char = s.get(Character, world["cid"])
        char.location_id = world["locs"]["settlement"]
        s.commit()
    r = client.post(f"/creatures/{cid}/interact", json={"action": "pet"})
    assert r.status_code == 409 and r.json()["detail"] == "NOT_HERE"
    # F5: gaze is allowed remotely while she is present at the pier.
    gaze_remote = client.post(f"/creatures/{cid}/interact", json={"action": "gaze"})
    assert gaze_remote.status_code == 200, gaze_remote.text
    assert gaze_remote.json()["suggested_location_id"] == world["locs"]["pier"]
    with factory() as s:
        char = s.get(Character, world["cid"])
        char.location_id = world["locs"]["pier"]
        s.commit()
    # Foreign character denied (403): caller passes someone else's character id.
    stranger_client = auth_client(world["app"], world["settings"], world["stranger"])
    assert stranger_client.post("/characters", json={
        "name": "Чужой Житель", "sex": "M", "age": 30}).status_code == 201
    r = stranger_client.post(f"/creatures/{cid}/interact", json={
        "action": "pet", "character_id": world["cid"]})
    assert r.status_code == 403, r.text
    with factory() as s:
        assert s.query(WorldCreature).filter_by(world_id=wid).first().interactions_count == 0
    # boat_away window by game time: pet still refused (409 NOT_HERE — an
    # away creature has no location), while gaze stays available and points
    # to the pier where she returns.
    _set_clock(factory, wid, AWAY_TS)
    with factory() as s:
        run_creatures_phase(s, wid, AWAY_TS, world["settings"])
        s.commit()
    r = client.post(f"/creatures/{cid}/interact", json={"action": "pet"})
    assert r.status_code == 409 and r.json()["detail"] == "NOT_HERE"
    assert client.post(f"/creatures/{cid}/interact", json={"action": "call"}).status_code == 409
    gaze_away = client.post(f"/creatures/{cid}/interact", json={"action": "gaze"})
    assert gaze_away.status_code == 200, gaze_away.text
    assert gaze_away.json()["suggested_location_id"] == world["locs"]["pier"]
    assert gaze_away.json()["state"] == "boat_away"


def test_interact_receipt_replay_one_effect_and_conflict(world):
    client, factory, wid = world["client"], world["factory"], world["wid"]
    cid = _creature_id(client)
    key = str(uuid.uuid4())
    headers = {"Idempotency-Key": key}
    body = {"action": "pet"}
    first = client.post(f"/creatures/{cid}/interact", json=body, headers=headers)
    assert first.status_code == 200, first.text
    replay = client.post(f"/creatures/{cid}/interact", json=body, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    assert replay.json()["interactions_count"] == 1
    with factory() as s:
        row = s.query(WorldCreature).filter_by(world_id=wid).first()
        assert row.interactions_count == 1
        assert s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_INTERACTED.value).count() == 1
    conflict = client.post(f"/creatures/{cid}/interact", json={"action": "call"}, headers=headers)
    assert conflict.status_code == 409, conflict.text

def test_two_clients_see_same_creature_state(world):
    """Two authenticated sessions (the owner and a stranger) read the same
    singleton creature projection; a pet by one is what the other observes."""
    owner = world["client"]
    stranger = auth_client(world["app"], world["settings"], world["stranger"])
    cid = _creature_id(owner)
    a = owner.get("/creatures").json()
    b = stranger.get("/creatures").json()
    assert a == b
    assert owner.get("/world").json()["creatures"] == a["creatures"]
    assert stranger.get("/world").json()["creatures"] == b["creatures"]
    # A stranger with no character cannot act; with a character elsewhere the
    # creature state (location/state) still reconciles identically for both.
    pet = owner.post(f"/creatures/{cid}/interact", json={"action": "pet"})
    assert pet.status_code == 200, pet.text
    a2 = owner.get("/creatures").json()
    b2 = stranger.get("/creatures").json()
    assert a2 == b2
    assert a2["creatures"][0]["state"] == "pier_greeting"
    assert a2["creatures"][0]["location_id"] == world["locs"]["pier"]


# ---------- 6. D2: bulk schedule transitions + autonomous behavior ----------

LATE_TS = 22 * 60                 # hour 22 → resting_home at the first house
NEXT_7 = 1440 + 7 * 60            # next day 07:00 → pier_greeting at the pier


def _moved_events(factory, wid):
    import json as _json

    with factory() as s:
        rows = (
            s.query(WorldEvent)
            .filter_by(world_id=wid, event_type=EventType.CREATURE_MOVED.value)
            .order_by(WorldEvent.id).all()
        )
        return [
            (row.game_timestamp, _json.loads(row.payload), row.location_id)
            for row in rows
        ]


def test_bulk_jump_emits_departure_and_return_in_order(tmp_path):
    world = _make_world(tmp_path, timestamp=LATE_TS)
    factory, wid = world["factory"], world["wid"]
    row = _creature_row(factory, wid)
    assert row.state == "resting_home" and row.location_id == world["locs"]["house"]
    assert row.last_reconciled_ts == LATE_TS
    assert _moved_events(factory, wid) == []

    with factory() as s:
        row = run_creatures_phase(s, wid, NEXT_7, world["settings"])
        s.commit()
    events = _moved_events(factory, wid)
    assert [e[1]["state"] for e in events] == ["boat_away", "pier_greeting"]
    assert [e[0] for e in events] == [23 * 60, 1440 + 6 * 60]
    # Escape (23:00) carries from → None; return (06:00) carries None → pier.
    assert events[0][1]["from_location"] == world["locs"]["house"]
    assert events[0][1]["to_location"] is None
    assert events[0][1]["name"] == EXILA_NAME
    assert events[1][1]["from_location"] is None
    assert events[1][1]["to_location"] == world["locs"]["pier"]
    assert [e[2] for e in events] == [None, world["locs"]["pier"]]
    final = _creature_row(factory, wid)
    assert final.state == "pier_greeting"
    assert final.location_id == world["locs"]["pier"]
    assert final.last_reconciled_ts == NEXT_7


def test_minute_by_minute_equivalence(tmp_path):
    bulk = _make_world(tmp_path / "bulk", timestamp=LATE_TS)
    stepped = _make_world(tmp_path / "stepped", timestamp=LATE_TS)
    with bulk["factory"]() as s:
        run_creatures_phase(s, bulk["wid"], NEXT_7, bulk["settings"])
        s.commit()
    with stepped["factory"]() as s:
        for t in range(LATE_TS + 1, NEXT_7 + 1):
            run_creatures_phase(s, stepped["wid"], t, stepped["settings"])
            s.commit()
    bulk_events = _moved_events(bulk["factory"], bulk["wid"])
    step_events = _moved_events(stepped["factory"], stepped["wid"])
    assert len(bulk_events) == 2
    assert [(e[0], e[1]["state"], e[1]["from_location"], e[1]["to_location"])
            for e in bulk_events] == [
        (e[0], e[1]["state"], e[1]["from_location"], e[1]["to_location"])
        for e in step_events]
    b_row = _creature_row(bulk["factory"], bulk["wid"])
    s_row = _creature_row(stepped["factory"], stepped["wid"])
    assert (b_row.state, b_row.location_id, b_row.last_reconciled_ts) == (
        s_row.state, s_row.location_id, s_row.last_reconciled_ts)
    assert (b_row.state, b_row.location_id) == ("pier_greeting", bulk["locs"]["pier"])


def test_pet_cooldown_refusal_aloof(world):
    client, factory, wid = world["client"], world["factory"], world["wid"]
    cid = _creature_id(client)
    first = client.post(f"/creatures/{cid}/interact", json={"action": "pet"})
    assert first.status_code == 200 and first.json()["ok"] is True
    assert first.json()["interactions_count"] == 1
    # Immediate second pet inside the 30-game-minute window → 200 ok:false.
    second = client.post(f"/creatures/{cid}/interact", json={"action": "pet"})
    assert second.status_code == 200, second.text
    assert second.json() == {
        "ok": False, "reason": "aloof", "action": "pet",
        "state": "pier_greeting", "interactions_count": 1,
    }
    row = _creature_row(factory, wid)
    assert row.interactions_count == 1
    assert row.last_interaction_ts == PIER_TS
    with factory() as s:
        assert s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_INTERACTED.value).count() == 1
    # 29 game minutes later still aloof; at +30 the pet succeeds.
    _set_clock(factory, wid, PIER_TS + PET_COOLDOWN_MINUTES - 1)
    still = client.post(f"/creatures/{cid}/interact", json={"action": "pet"})
    assert still.status_code == 200 and still.json()["ok"] is False
    _set_clock(factory, wid, PIER_TS + PET_COOLDOWN_MINUTES)
    later = client.post(f"/creatures/{cid}/interact", json={"action": "pet"})
    assert later.status_code == 200 and later.json()["ok"] is True
    assert later.json()["interactions_count"] == 2
    row = _creature_row(factory, wid)
    assert row.last_interaction_ts == PIER_TS + PET_COOLDOWN_MINUTES


def test_approach_event_once_per_window_and_idle_gate(world):
    factory, wid, cid = world["factory"], world["wid"], world["cid"]
    with factory() as s:
        row = s.query(WorldCreature).filter_by(world_id=wid, kind="exila").first()
        row.interactions_count = 3
        s.commit()
    # Window 1 (pier_greeting, starts 06:00): first phase tick approaches once.
    with factory() as s:
        run_creatures_phase(s, wid, PIER_TS, world["settings"])
        s.commit()
    with factory() as s:
        approaches = s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_INTERACTED.value).all()
        assert len(approaches) == 1
        payload = __import__("json").loads(approaches[0].payload)
        assert payload["action"] == "approach" and payload["name"] == EXILA_NAME
        assert approaches[0].actor_id == cid
        assert approaches[0].location_id == world["locs"]["pier"]
        from app.events.texts import render_event_texts

        approach_text = render_event_texts(s, [approaches[0]])[approaches[0].id]
        assert EXILA_NAME in approach_text, approach_text
        assert "подошла" in approach_text, approach_text
    # Second tick in the SAME window: no duplicate.
    with factory() as s:
        run_creatures_phase(s, wid, PIER_TS + 5, world["settings"])
        s.commit()
        assert s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_INTERACTED.value).count() == 1
    # New pier_greeting window (16:00): a busy character is NOT approached…
    window2 = 17 * 60
    with factory() as s:
        s.add(CharacterTask(
            character_id=cid, priority=1, task_type="WORK", status="active",
            source="player", parameters="{}", created_at=PIER_TS,
        ))
        s.commit()
    with factory() as s:
        run_creatures_phase(s, wid, window2, world["settings"])
        s.commit()
        assert s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_INTERACTED.value).count() == 1
    # …and once idle in the same window the approach fires exactly once.
    with factory() as s:
        task = s.query(CharacterTask).filter_by(character_id=cid).first()
        task.status = "completed"
        s.commit()
    with factory() as s:
        run_creatures_phase(s, wid, window2, world["settings"])
        s.commit()
        assert s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_INTERACTED.value).count() == 2
    with factory() as s:
        run_creatures_phase(s, wid, window2, world["settings"])
        s.commit()
        assert s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_INTERACTED.value).count() == 2
    assert schedule_window_start(PIER_TS) == 6 * 60
    assert schedule_window_start(window2) == 16 * 60
    assert schedule_window_start(3 * 60) == 23 * 60 - 1440


# ---------- 7. D6: pure reads + savepoint-only ensure race ----------

def test_get_world_and_creatures_are_pure_reads(tmp_path):
    world = _make_world(tmp_path, seed_phase=False)
    factory, wid = world["factory"], world["wid"]
    with factory() as s:
        assert s.query(WorldCreature).count() == 0
        events_before = s.query(WorldEvent).count()

    for path, extract in (("/world", lambda body: body["creatures"]),
                          ("/creatures", lambda body: body["creatures"])):
        response = world["client"].get(path)
        assert response.status_code == 200, response.text
        assert extract(response.json()) == []
    with factory() as s:
        assert s.query(WorldCreature).count() == 0
        assert s.query(WorldEvent).count() == events_before
        assert s.query(WorldClock).first().game_timestamp == PIER_TS
    # First session-gated phase tick seeds the row (no event at creation).
    with factory() as s:
        run_creatures_phase(s, wid, PIER_TS, world["settings"])
        s.commit()
        assert s.query(WorldCreature).count() == 1
        assert s.query(WorldEvent).count() == events_before
    body = world["client"].get("/world").json()
    assert len(body["creatures"]) == 1
    assert body["creatures"][0]["state"] == "pier_greeting"


def test_ensure_conflict_preserves_pending_outer_writes(tmp_path, monkeypatch):
    world = _make_world(tmp_path, seed_phase=False)
    factory, wid = world["factory"], world["wid"]
    # Winner writer creates the singleton row first.
    with factory() as s:
        ensure_exila(s, wid, timestamp=PIER_TS)
        s.commit()
    # Loser writer already holds pending work in its outer transaction, then
    # its stale lookup misses the winner's row and the insert conflicts.
    real_find = engine_module._find_exila
    calls = {"n": 0}

    def stale_first(session, world_id):
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return real_find(session, world_id)

    monkeypatch.setattr(engine_module, "_find_exila", stale_first)
    with factory() as s:
        log_event(s, wid, PIER_TS, EventType.CREATURE_MOVED, payload={"marker": 1})
        row = ensure_exila(s, wid, timestamp=PIER_TS)
        assert row.id == f"exila_{wid}"
        s.commit()
    with factory() as s:
        assert s.query(WorldCreature).filter_by(world_id=wid).count() == 1
        events = s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_MOVED.value).all()
        assert len(events) == 1
        assert __import__("json").loads(events[0].payload)["marker"] == 1


# ---------- 8. D5: flag-ON presence fence on interact ----------

class _LeaseClock:
    def __init__(self, utc=1000.0):
        self.utc = utc

    def now_utc(self):
        return self.utc

    def monotonic_now(self):
        return 500.0


def test_interact_flag_on_stale_epoch_rejected_zero_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(lease_module, "_DEFAULT_CLOCK", _LeaseClock(1000.0))
    world = _make_world(tmp_path, flag_on=True)
    factory, wid, user = world["factory"], world["wid"], world["owner"]
    client = world["client"]
    cid = world["cid"]
    with factory() as s:
        s.add(CharacterPresence(
            character_id=cid, world_id=wid, owner_id=user.id,
            state="PRESENT", epoch=7, runtime_generation="rt",
            session_generation=user.session_generation,
            joined_game_timestamp=PIER_TS, event_cursor=0,
            last_heartbeat_at=1000.0, expires_at=2000.0, updated_at=1000.0,
        ))
        s.commit()
    creature_id = _creature_id(client)
    # Missing epoch + key → 409 authority_required.
    missing = client.post(f"/creatures/{creature_id}/interact", json={"action": "pet"})
    assert missing.status_code == 409, missing.text
    assert missing.json()["detail"] == "authority_required"
    # Stale epoch → 409 PRESENCE_STALE, zero writes.
    stale = client.post(
        f"/creatures/{creature_id}/interact",
        json={"action": "pet", "expected_epoch": 6, "idempotency_key": "stale-1"},
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"] == lease_module.PRESENCE_STALE
    with factory() as s:
        row = s.query(WorldCreature).filter_by(world_id=wid).first()
        assert row.interactions_count == 0 and row.last_interaction_ts is None
        assert s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_INTERACTED.value).count() == 0
        assert s.query(CharacterCommandReceipt).count() == 0
        assert s.query(CommandReceipt).count() == 0


def test_interact_flag_on_happy_path_and_receipt_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(lease_module, "_DEFAULT_CLOCK", _LeaseClock(1000.0))
    world = _make_world(tmp_path, flag_on=True)
    factory, wid, user = world["factory"], world["wid"], world["owner"]
    client, cid = world["client"], world["cid"]
    with factory() as s:
        s.add(CharacterPresence(
            character_id=cid, world_id=wid, owner_id=user.id,
            state="PRESENT", epoch=7, runtime_generation="rt",
            session_generation=user.session_generation,
            joined_game_timestamp=PIER_TS, event_cursor=0,
            last_heartbeat_at=1000.0, expires_at=2000.0, updated_at=1000.0,
        ))
        s.commit()
    creature_id = _creature_id(client)
    body = {"action": "pet", "expected_epoch": 7, "idempotency_key": "happy-1"}
    first = client.post(f"/creatures/{creature_id}/interact", json=body)
    assert first.status_code == 200, first.text
    assert first.json() == {
        "ok": True, "action": "pet", "state": "pier_greeting",
        "interactions_count": 1,
    }
    replay = client.post(f"/creatures/{creature_id}/interact", json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    with factory() as s:
        row = s.query(WorldCreature).filter_by(world_id=wid).first()
        assert row.interactions_count == 1
        assert s.query(WorldEvent).filter_by(
            world_id=wid, event_type=EventType.CREATURE_INTERACTED.value).count() == 1
        receipt = s.query(CharacterCommandReceipt).filter_by(
            character_id=cid, idempotency_key="happy-1").one()
        assert receipt.authority_epoch == 7 and receipt.owner_id == user.id
        assert s.query(CommandReceipt).filter_by(character_id=cid).count() == 1
