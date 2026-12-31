"""#488 demo entry — backend: engine segment, /world next_event, create race."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.api.app import create_app
from app.api.command_receipts import world_game_timestamp
from app.config.config import load_config
from app.db.models import (
    Character,
    Location,
    LocationLink,
    WorldClock,
    WorldObject,
    bootstrap,
    create_engine_factory,
)
from app.simulation.engine import (
    ANNA_HELP_CUTOFF_MINUTE,
    ensure_entry_segment,
    next_entry_event,
)
from app.world.seed_world import find_path, seed_world
from tests.helpers import auth_client, make_user

SETTINGS = None


def setup_module(module):
    global SETTINGS
    SETTINGS = load_config("config/default.yaml")


def _settings(tmp_path, *, name="seg.db", live_tick=False):
    return SETTINGS.model_copy(update={
        "persistence": SETTINGS.persistence.model_copy(update={
            "db_path": str(tmp_path / name),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
        "world": SETTINGS.world.model_copy(update={
            "live_tick_enabled": live_tick,
        }),
        "visual": SETTINGS.visual.model_copy(update={
            "enabled": False, "observations_enabled": False,
        }),
    })


def _seeded(tmp_path, *, ensure=True, name="seg.db"):
    settings = _settings(tmp_path, name=name)
    engine = create_engine_factory(settings)
    bootstrap(engine, settings, seed=42)
    wid = settings.world.world_id
    with sessionmaker(bind=engine, expire_on_commit=False)() as s:
        seed_world(s, settings, wid)
        s.commit()
        if ensure:
            summary = ensure_entry_segment(s, wid)
            s.commit()
        else:
            summary = None
    return settings, engine, wid, summary


def _locs(engine, wid, loc_type=None):
    with sessionmaker(bind=engine, expire_on_commit=False)() as s:
        q = s.query(Location).filter_by(world_id=wid)
        if loc_type:
            q = q.filter_by(type=loc_type)
        rows = q.order_by(Location.id).all()
        for r in rows:
            s.expunge(r)
        return rows


def _links(engine, wid):
    with sessionmaker(bind=engine, expire_on_commit=False)() as s:
        rows = (
            s.query(LocationLink).filter_by(world_id=wid)
            .order_by(LocationLink.id).all()
        )
        out = {(r.from_location_id, r.to_location_id): r.travel_minutes for r in rows}
        return out


# ---------- ensure_entry_segment ----------

def test_segment_fresh_creates_chain_bidirectional_with_shortcut(tmp_path):
    settings, engine, wid, summary = _seeded(tmp_path)
    assert summary["created"] == ["garden", "trail", "station"]
    assert summary["shortcut_retained"] is True  # seeded world had it
    for loc_type in ("garden", "trail", "station"):
        rows = _locs(engine, wid, loc_type)
        assert len(rows) == 1, loc_type
    garden = _locs(engine, wid, "garden")[0]
    trail = _locs(engine, wid, "trail")[0]
    station = _locs(engine, wid, "station")[0]
    settlement = _locs(engine, wid, "settlement")[0]
    pier = _locs(engine, wid, "pier")[0]
    # Coordinates lie on the settlement -> pier axis.
    for row in (garden, trail, station):
        assert row.x is not None and row.y is not None
        cross = ((row.x - settlement.x) * (pier.y - settlement.y)
                 - (row.y - settlement.y) * (pier.x - settlement.x))
        assert abs(cross) < 0.2, (row.type, cross)
    chain = [settlement, garden, trail, station, pier]
    links = _links(engine, wid)
    for a, b in zip(chain, chain[1:]):
        assert (a.id, b.id) in links, (a.type, b.type)
        assert (b.id, a.id) in links, (b.type, a.type)
    assert (settlement.id, pier.id) in links
    assert (pier.id, settlement.id) in links
    with sessionmaker(bind=engine)() as s:
        path, _minutes = find_path(s, wid, settlement.id, pier.id)
        assert path is not None


def test_segment_is_idempotent_and_preserves_houses(tmp_path):
    settings, engine, wid, _ = _seeded(tmp_path)
    houses_before = _locs(engine, wid, "house")
    house_links_before = {
        k: v for k, v in _links(engine, wid).items()
        if any(h.id in k for h in houses_before)
    }
    with sessionmaker(bind=engine, expire_on_commit=False)() as s:
        again = ensure_entry_segment(s, wid)
        s.commit()
    assert again["created"] == []
    assert again["links_added"] == 0
    assert again["shortcut_retained"] is True
    houses_after = _locs(engine, wid, "house")
    assert [h.id for h in houses_after] == [h.id for h in houses_before]
    house_links_after = {
        k: v for k, v in _links(engine, wid).items()
        if any(h.id in k for h in houses_after)
    }
    assert house_links_after == house_links_before


def test_segment_ambiguous_collision_fails_visibly(tmp_path):
    settings, engine, wid, _ = _seeded(tmp_path, ensure=False)
    with sessionmaker(bind=engine, expire_on_commit=False)() as s:
        s.add_all([
            Location(world_id=wid, type="garden", name="Огород", capacity=4),
            Location(world_id=wid, type="garden", name="Огород", capacity=4),
        ])
        s.commit()
        with pytest.raises(RuntimeError, match="ambiguous garden"):
            ensure_entry_segment(s, wid)
        s.rollback()
    # No silent pick happened.
    assert len(_locs(engine, wid, "garden")) == 2


def test_segment_foreign_name_collision_fails_visibly(tmp_path):
    settings, engine, wid, _ = _seeded(tmp_path, ensure=False)
    with sessionmaker(bind=engine, expire_on_commit=False)() as s:
        s.add(Location(world_id=wid, type="trail", name="Чужое место"))
        s.commit()
        with pytest.raises(RuntimeError, match="identity collision"):
            ensure_entry_segment(s, wid)


def test_segment_missing_anchor_is_a_noop(tmp_path):
    settings = _settings(tmp_path, name="empty.db")
    engine = create_engine_factory(settings)
    bootstrap(engine, settings, seed=42)
    wid = settings.world.world_id
    with sessionmaker(bind=engine, expire_on_commit=False)() as s:
        assert ensure_entry_segment(s, wid) is None
        s.commit()
        assert s.query(Location).filter_by(world_id=wid).count() == 0


def test_segment_creates_missing_shortcut(tmp_path):
    settings = _settings(tmp_path, name="noshort.db")
    engine = create_engine_factory(settings)
    bootstrap(engine, settings, seed=42)
    wid = settings.world.world_id
    with sessionmaker(bind=engine, expire_on_commit=False)() as s:
        settlement = Location(world_id=wid, type="settlement", name="S",
                              x=10.0, y=10.0)
        pier = Location(world_id=wid, type="pier", name="P", x=10.0, y=50.0)
        s.add_all([settlement, pier])
        s.commit()
        summary = ensure_entry_segment(s, wid)
        s.commit()
        assert summary["shortcut_retained"] is False
        links = {
            (r.from_location_id, r.to_location_id): r.travel_minutes
            for r in s.query(LocationLink).filter_by(world_id=wid).all()
        }
        assert (settlement.id, pier.id) in links
        assert (pier.id, settlement.id) in links


# ---------- next_entry_event ----------

def test_next_entry_event_boundaries():
    # 08:00 (480): Exila boundary 10:00 = 600 is sooner than Anna 18:00.
    ev = next_entry_event(480)
    assert ev["kind"] == "exila_schedule"
    assert ev["at_game_ts"] == 600
    # 17:59 (1079): Anna cutoff 18:00 = 1080 is next.
    ev = next_entry_event(1079)
    assert ev["kind"] == "anna_cutoff"
    assert ev["at_game_ts"] == ANNA_HELP_CUTOFF_MINUTE
    # 18:00 exactly: Exila 20:00 boundary (1200) beats tomorrow's 18:00 cutoff.
    ev = next_entry_event(1080)
    assert ev["kind"] == "exila_schedule"
    assert ev["at_game_ts"] == 1200
    # 23:30: next Exila boundary is 06:00 next day (1440+360).
    ev = next_entry_event(23 * 60 + 30)
    assert ev["kind"] == "exila_schedule"
    assert ev["at_game_ts"] == 1440 + 360
    for kind in ("anna_cutoff", "exila_schedule"):
        found = next_entry_event(0 if kind == "exila_schedule" else 1000)
        assert set(found) == {"kind", "at_game_ts", "label"}
        assert found["label"]
    assert next_entry_event(-5) is None
    assert next_entry_event("bad") is None


# ---------- app: /world next_event + startup ensure + create race ----------

def _app_world(tmp_path, *, name="app.db", clock_ts=480):
    settings = _settings(tmp_path, name=name)
    engine = create_engine_factory(settings)
    bootstrap(engine, settings, seed=42)
    wid = settings.world.world_id
    with sessionmaker(bind=engine, expire_on_commit=False)() as s:
        seed_world(s, settings, wid)
        clock = s.query(WorldClock).filter_by(world_id=wid).first()
        clock.game_timestamp = clock_ts
        s.add(clock)
        s.commit()
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    app = create_app(settings, factory)
    return settings, app, factory, wid


def test_startup_segment_failure_persists_offer_facts(tmp_path, caplog):
    """#488 r2: the segment ensure owns its own writer transaction AFTER the
    offer facts commit — an ambiguous garden collision fails the segment
    visibly (logged) while Anna and the offer crate stay provisioned."""
    import logging

    from app.simulation.engine import (
        _is_offer_crate,
        find_offer_anna,
        find_offer_crate,
    )

    settings, app, factory, wid = _app_world(tmp_path, name="coupling.db")
    with factory() as s:
        s.add_all([
            Location(world_id=wid, type="garden", name="Огород", capacity=4),
            Location(world_id=wid, type="garden", name="Огород", capacity=4),
        ])
        s.commit()
    with caplog.at_level(logging.ERROR, logger="app.api.app"):
        with TestClient(app) as client:
            assert client.get("/world").status_code == 200
    with factory() as s:
        anna = find_offer_anna(s, wid)
        crate = find_offer_crate(s, wid)
        assert anna is not None and anna.alive and anna.type == "npc"
        assert crate is not None and _is_offer_crate(crate)
        crates = [
            obj for obj in s.query(WorldObject).filter_by(world_id=wid).all()
            if _is_offer_crate(obj)
        ]
        assert len(crates) == 1
        # The segment transaction rolled back: no partial garden/trail/station.
        assert s.query(Location).filter_by(
            world_id=wid, type="garden").count() == 2
        assert s.query(Location).filter_by(
            world_id=wid, type="trail").count() == 0
        assert s.query(Location).filter_by(
            world_id=wid, type="station").count() == 0
    failures = [
        record for record in caplog.records
        if "entry segment ensure failed at startup" in record.getMessage()
    ]
    assert failures, [r.getMessage() for r in caplog.records]
    exc = failures[0].exc_info[1] if failures[0].exc_info else None
    assert isinstance(exc, RuntimeError)
    assert "ambiguous garden" in str(exc)


def test_lifespan_ensures_segment_and_world_projects_next_event(tmp_path):
    settings, app, factory, wid = _app_world(tmp_path)
    with TestClient(app) as client:
        # startup lifespan ensured the segment + offer facts
        assert len(_locs(factory.kw["bind"], wid, "garden")) == 1
        response = client.get("/world")
        assert response.status_code == 200
        body = response.json()
        assert body["game_timestamp"] == 480
        assert body["next_event"] == {
            "kind": "exila_schedule",
            "at_game_ts": 600,
            "label": body["next_event"]["label"],
        }
        assert body["next_event"]["label"]


def test_create_character_uses_world_clock_and_preserves_contracts(tmp_path):
    settings, app, factory, wid = _app_world(tmp_path, name="create.db",
                                             clock_ts=4321)
    with factory() as s:
        user = make_user(s, "clocker", "clocker@example.com")
    client = auth_client(app, settings, user)
    created = client.post("/characters", json={
        "name": "Иван Заречный", "sex": "M", "age": 30,
    })
    assert created.status_code == 201, created.text
    cid = created.json()["id"]
    with factory() as s:
        row = s.get(Character, cid)
        assert row.created_at == 4321  # world clock, not 0
        assert row.updated_at == 4321
        assert s.query(WorldClock).filter_by(world_id=wid).first().game_timestamp == 4321
    # Same user again -> 409 already owns; same name another user -> 409 taken.
    again = client.post("/characters", json={
        "name": "Другой Герой", "sex": "M", "age": 30,
    })
    assert again.status_code == 409
    assert "already owns" in again.json()["detail"]
    with factory() as s:
        other = make_user(s, "other", "other@example.com")
    other_client = auth_client(app, settings, other)
    duplicate = other_client.post("/characters", json={
        "name": "Иван Заречный", "sex": "M", "age": 30,
    })
    assert duplicate.status_code == 409
    assert "taken" in duplicate.json()["detail"]
    invalid = other_client.post("/characters", json={
        "name": "Малолетний", "sex": "M", "age": 12,
    })
    assert invalid.status_code == 422


def test_concurrent_creates_produce_one_hero(tmp_path):
    settings, app, factory, wid = _app_world(tmp_path, name="race.db")
    with factory() as s:
        user = make_user(s, "racer", "racer@example.com")

    barrier = threading.Barrier(2)

    def submit(name):
        # Separate clients so the two POSTs truly race over HTTP/session.
        c = auth_client(app, settings, user)
        try:
            barrier.wait(timeout=5)
            r = c.post("/characters", json={"name": name, "sex": "F", "age": 25})
            return r.status_code, r.text
        finally:
            c.close()

    names = ["Гонка Один", "Гонка Два"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, names))
    statuses = sorted(code for code, _ in results)
    assert statuses == [201, 409], results
    with factory() as s:
        heroes = (
            s.query(Character)
            .filter(Character.world_id == wid, Character.user_id == user.id)
            .all()
        )
        assert len(heroes) == 1


def test_concurrent_same_name_creates_produce_one_hero(tmp_path):
    settings, app, factory, wid = _app_world(tmp_path, name="race_name.db")
    with factory() as s:
        user_a = make_user(s, "racer_a", "ra@example.com")
        user_b = make_user(s, "racer_b", "rb@example.com")
    barrier = threading.Barrier(2)

    def submit(user):
        c = auth_client(app, settings, user)
        try:
            barrier.wait(timeout=5)
            r = c.post("/characters", json={
                "name": "Одинакое Имя", "sex": "F", "age": 25,
            })
            return r.status_code
        finally:
            c.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(pool.map(submit, [user_a, user_b]))
    assert statuses == [201, 409], statuses
    with factory() as s:
        rows = (
            s.query(Character)
            .filter(Character.world_id == wid,
                    Character.first_name == "Одинакое")
            .all()
        )
        assert len(rows) == 1
        assert world_game_timestamp(s, wid) == 480
