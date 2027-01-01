"""#529 (D7/D8) -- activities projection endpoint: authenticated,
read-only, identical for two clients, no writes on GET."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import sessionmaker

from app.actions.lifecycle import _advance_character
from app.api.app import create_app
from app.config.config import load_config
from app.db.models import (
    Character,
    CharacterNeeds,
    Location,
    WorldEvent,
    WorldObject,
    bootstrap,
    create_engine_factory,
)
from tests.helpers import auth_client, make_user

SETTINGS = None


def setup_module(module):
    global SETTINGS
    SETTINGS = load_config("config/default.yaml")


@pytest.fixture()
def env(tmp_path):
    settings = SETTINGS.model_copy(update={
        "world": SETTINGS.world.model_copy(update={
            "presence_authority_enabled": True,
            "live_tick_enabled": False,
        }),
        "persistence": SETTINGS.persistence.model_copy(
            update={"db_path": str(tmp_path / "resident_api.db")}
        ),
        "llm": SETTINGS.llm.model_copy(update={"enabled": False}),
    })
    engine = create_engine_factory(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    wid = settings.world.world_id
    with factory() as s:
        bootstrap(engine, settings, seed=42)
        owner = make_user(s, "resident_api_owner", "rao@example.com")
        other = make_user(s, "resident_api_other", "raot@example.com")
        loc = Location(world_id=wid, type="kitchen", name="Кухня",
                       access_level="public")
        s.add(loc)
        s.flush()
        s.add(Character(
            id="res-api", world_id=wid, user_id=None, type="npc",
            first_name="Резидент", last_name="Тест", birth_date="1990-01-01",
            age=30, sex="F", alive=True, location_id=loc.id,
            home_location_id=loc.id, control_mode="AUTONOMOUS",
            created_at=0, updated_at=0,
        ))
        s.add(CharacterNeeds(
            character_id="res-api", hunger=10.0, thirst=100.0, energy=100.0,
            hygiene=50.0, comfort=50.0, social=100.0, safety=50.0,
            entertainment=50.0, privacy=50.0, updated_at=0,
        ))
        s.add(WorldObject(
            world_id=wid, location_id=loc.id, object_type="food_bread",
            quantity=3, object_metadata="{}", owner_character_id="res-api",
        ))
        s.commit()
        loc_id = loc.id
    app = create_app(settings, factory)
    return {
        "settings": settings, "factory": factory, "wid": wid, "app": app,
        "client": auth_client(app, settings, owner),
        "other_client": auth_client(app, settings, other),
        "loc_id": loc_id,
    }


def _event_count(env):
    with env["factory"]() as s:
        return s.query(WorldEvent).filter_by(world_id=env["wid"]).count()


def test_activities_endpoint_projection_and_auth(env):
    with env["factory"]() as s:
        char = s.get(Character, "res-api")
        _advance_character(s, env["wid"], char, 0, env["settings"])
        s.commit()

    before = _event_count(env)
    resp = env["client"].get(f"/locations/{env['loc_id']}/activities")
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert len(rows) == 1
    entry = rows[0]
    assert entry["character_id"] == "res-api"
    assert entry["location_id"] == env["loc_id"]
    assert entry["activity"] == "EAT"
    assert entry["phase"] in ("running", "planned")
    # GET-only: no writes happened.
    assert _event_count(env) == before

    from fastapi.testclient import TestClient

    anon = TestClient(env["app"]).get(f"/locations/{env['loc_id']}/activities")
    assert anon.status_code == 401
    missing = env["client"].get("/locations/999999/activities")
    assert missing.status_code == 404


def test_activities_two_clients_same_projection(env):
    with env["factory"]() as s:
        char = s.get(Character, "res-api")
        _advance_character(s, env["wid"], char, 0, env["settings"])
        s.commit()

    first = env["client"].get(f"/locations/{env['loc_id']}/activities")
    second = env["other_client"].get(f"/locations/{env['loc_id']}/activities")
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
