"""#490 D2 — pier_activity projection on /weather + WEATHER_CHANGED path.

Pure projection from the resolved daily weather row + verified living
Anna at the pier: dry -> checking_moorings/frontage, rain ->
sorting_under_cover/workbench. Missing/dead/moved Anna or disabled
weather -> no projection (never an unsupported rain claim).
"""

from __future__ import annotations

from types import SimpleNamespace

from sqlalchemy.orm import sessionmaker

from app.api.app import create_app
from app.config.config import load_config
from app.db.models import (
    Character,
    CharacterHealth,
    CharacterNeeds,
    Location,
    WeatherState,
    WorldClock,
    WorldEvent,
    bootstrap,
    create_engine_factory,
)
from app.simulation.engine import ensure_offer_facts, offer_anna_character_id
from app.simulation.weather import get_or_create_weather
from tests.helpers import auth_client, make_user

PLAYER = "plr_pier_a"


def _settings(tmp_path, *, weather_enabled=True):
    base = load_config("config/default.yaml")
    return base.model_copy(update={
        "persistence": base.persistence.model_copy(update={
            "db_path": str(tmp_path / "pier_activity.db"),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
        "world": base.world.model_copy(update={"live_tick_enabled": False}),
        "visual": base.visual.model_copy(update={
            "enabled": False, "observations_enabled": False}),
        "weather": base.weather.model_copy(update={
            "enabled": weather_enabled}),
    })


def _seed(settings):
    engine = create_engine_factory(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    bootstrap(engine, settings, seed=42)
    wid = settings.world.world_id
    with factory() as s:
        pier = Location(world_id=wid, type="pier", name="Причал",
                        x=46, y=91, access_level="public")
        settlement = Location(world_id=wid, type="settlement", name="Посёлок",
                              x=45, y=50, access_level="public")
        s.add_all([pier, settlement])
        s.flush()
        owner = make_user(s, "pier_owner", "pier@example.com")
        s.add(Character(
            id=PLAYER, world_id=wid, user_id=owner.id, type="player",
            first_name="Иван", last_name="Петров", birth_date="1990-01-01",
            age=36, sex="M", alive=True, location_id=pier.id,
            control_mode="DIRECT", created_at=0, updated_at=0,
        ))
        s.flush()
        ensure_offer_facts(s, wid, timestamp=0)
        s.flush()
        for ch in s.query(Character).filter_by(world_id=wid).all():
            if s.get(CharacterNeeds, ch.id) is None:
                s.add(CharacterNeeds(
                    character_id=ch.id, hunger=50.0, thirst=50.0,
                    energy=50.0, hygiene=50.0, comfort=50.0, social=50.0,
                    safety=50.0, entertainment=50.0, privacy=50.0,
                    updated_at=0))
            if s.get(CharacterHealth, ch.id) is None:
                s.add(CharacterHealth(
                    character_id=ch.id, health=100.0,
                    body_temperature=36.6, stress=0.0))
        # Deterministic daily rows: day 0 dry, day 1 rainy.
        s.add_all([
            WeatherState(world_id=wid, day=0, temperature=12.0, wind=3.0,
                         precipitation=0.0, cloudiness=0.3, visibility=20.0,
                         source="synthetic"),
            WeatherState(world_id=wid, day=1, temperature=9.0, wind=6.0,
                         precipitation=4.0, cloudiness=0.9, visibility=8.0,
                         source="synthetic"),
        ])
        clock = s.query(WorldClock).filter_by(world_id=wid).first()
        clock.game_timestamp = 600
        clock.is_paused = False
        s.commit()
        return SimpleNamespace(
            settings=settings, factory=factory, wid=wid, owner=owner,
            pier_id=pier.id, settlement_id=settlement.id,
            anna_id=offer_anna_character_id(wid))


def _client(env):
    app = create_app(env.settings, env.factory)
    return auth_client(app, env.settings, env.owner)


def _set_clock(env, ts):
    with env.factory() as s:
        clock = s.query(WorldClock).filter_by(world_id=env.wid).first()
        clock.game_timestamp = ts
        s.commit()


def test_dry_day_projects_checking_moorings_at_frontage(tmp_path):
    env = _seed(_settings(tmp_path))
    r = _client(env).get("/weather")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["enabled"] is True and body["day"] == 0
    assert body["pier_activity"] == {
        "character_id": env.anna_id,
        "location_id": env.pier_id,
        "activity": "checking_moorings",
        "slot": "frontage",
        "cause": "WEATHER_CHANGED",
        "day": 0,
    }


def test_rainy_day_projects_sorting_under_cover_at_workbench(tmp_path):
    env = _seed(_settings(tmp_path))
    _set_clock(env, 1440 + 600)
    body = _client(env).get("/weather").json()
    assert body["day"] == 1 and body["precipitation"] > 0.5
    act = body["pier_activity"]
    assert act["activity"] == "sorting_under_cover"
    assert act["slot"] == "workbench"
    assert act["character_id"] == env.anna_id
    assert act["location_id"] == env.pier_id
    assert act["day"] == 1


def test_no_projection_when_anna_moved_or_dead(tmp_path):
    env = _seed(_settings(tmp_path))
    client = _client(env)
    with env.factory() as s:
        anna = s.get(Character, env.anna_id)
        anna.location_id = env.settlement_id
        s.commit()
    assert "pier_activity" not in client.get("/weather").json()
    with env.factory() as s:
        anna = s.get(Character, env.anna_id)
        anna.location_id = env.pier_id
        anna.alive = False
        s.commit()
    assert "pier_activity" not in client.get("/weather").json()


def test_no_projection_when_weather_disabled(tmp_path):
    env = _seed(_settings(tmp_path, weather_enabled=False))
    body = _client(env).get("/weather").json()
    assert body == {"enabled": False}


def test_lens_activity_stale_indicator_wired():
    """MINOR-1 (round2): a lens frame whose captured pier activity no
    longer matches the current projection is marked stale in place and
    renderLens shows the stale note (no regeneration)."""
    from pathlib import Path

    app = (Path(__file__).resolve().parents[2]
           / "backend/app/web/app.js").read_text()
    assert "frame.activityStale = true" in app
    assert "m3-lens-activity-stale" in app
    assert "Контекст изменился с момента снимка." in app
    assert "frame.activityContext" in app


def test_weather_changed_emitted_once_per_created_day(tmp_path):
    """The real daily transition emits exactly one WEATHER_CHANGED per
    created day row; re-reading the same day emits nothing (bulk catch-up
    emits one per intermediate day)."""
    env = _seed(_settings(tmp_path))
    with env.factory() as s:
        s.query(WeatherState).delete()
        s.commit()
        get_or_create_weather(s, env.wid, 0, env.settings)
        s.commit()
        get_or_create_weather(s, env.wid, 0, env.settings)
        s.commit()
        count0 = s.query(WorldEvent).filter_by(
            event_type="WEATHER_CHANGED").count()
        assert count0 == 1
        get_or_create_weather(s, env.wid, 2, env.settings)
        s.commit()
        count2 = s.query(WorldEvent).filter_by(
            event_type="WEATHER_CHANGED").count()
        assert count2 == 3  # days 0, 1, 2 — one each, bulk catch-up
