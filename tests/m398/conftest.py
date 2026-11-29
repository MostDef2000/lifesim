"""Shared fixtures for the #398 acceptance suite.

A fresh seeded SQLite world per test (m67/creator_upgrade pattern): bootstrap
+ seed_world + generate_population + seed_social, a real ``create_app`` and a
signed session cookie via ``tests.helpers.auth_client``. No production code is
patched; the only stub seam used anywhere in this suite is the LLM transport
in ``test_biography_draft.py``.
"""
import os
import random
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from app.api.app import create_app
from app.characters.generator import generate_population
from app.config.config import load_config
from app.db.models import bootstrap, create_engine_factory
from app.world.seed_world import seed_world
from app.world.social_seed import seed_social
from tests.helpers import auth_client, make_user

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
_BASE_SETTINGS = None


def base_settings():
    global _BASE_SETTINGS
    if _BASE_SETTINGS is None:
        _BASE_SETTINGS = load_config(os.path.join(ROOT, "config/default.yaml"))
    return _BASE_SETTINGS


def build_env(tmp_path, *, llm_enabled=True, trait_keys=None, seed=42):
    """Return (settings, app, session_factory) on a fresh seeded world."""
    base = base_settings()
    population = base.population
    if trait_keys is not None:
        population = population.model_copy(update={"trait_keys": list(trait_keys)})
    settings = base.model_copy(update={
        "persistence": base.persistence.model_copy(
            update={"db_path": str(tmp_path / "m398.db")}),
        "population": population,
        "social": base.social.model_copy(update={"enabled": True}),
        "llm": base.llm.model_copy(update={"enabled": llm_enabled}),
    })
    engine = create_engine_factory(settings)
    with sessionmaker(bind=engine)() as session:
        bootstrap(engine, settings, seed=seed)
        seed_world(session, settings, settings.world.world_id)
        rng = random.Random(seed)
        generate_population(session, settings, rng, settings.world.world_id, 20)
        seed_social(session, settings, settings.world.world_id, rng)
        session.commit()
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    app = create_app(settings, factory)
    return settings, app, factory


@pytest.fixture
def env(tmp_path):
    return build_env(tmp_path)


@pytest.fixture
def api(env):
    """Owner account with an authenticated TestClient."""
    settings, app, factory = env
    with factory() as session:
        user = make_user(session, "m398owner", "m398owner@x.com")
    return SimpleNamespace(
        settings=settings, app=app, factory=factory, user=user,
        client=auth_client(app, settings, user),
    )


def add_user(api, username):
    """A second tenant on the same app/world, with its own client."""
    with api.factory() as session:
        user = make_user(session, username, f"{username}@x.com")
    return user, auth_client(api.app, api.settings, user)


def create_character(api, **over):
    """POST /characters and return the new character id (assert 201)."""
    body = {"name": "Тест Персонаж", "sex": "M", "age": 30}
    body.update(over)
    response = api.client.post("/characters", json=body)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def personality_of(api, cid):
    response = api.client.get(f"/characters/{cid}")
    assert response.status_code == 200, response.text
    return response.json()["personality"]
