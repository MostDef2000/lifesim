"""Populated LEGACY database builder for local migration rehearsal (#398).

Builds a real schema via ``bootstrap`` + ``seed_world`` and inserts characters
that have traits, a profile and world events but NO personality snapshot —
exactly the pre-#398 shape the backfill must project. It never opens, copies
or otherwise touches a working database: the caller supplies a scratch path
(the documented rehearsal path is ``/tmp/opencode/m398/rehearsal.db``).

CLI::

    uv run python -m tests.m398.fixture_db /tmp/opencode/m398/rehearsal.db
"""
import os
import sys

from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.config.config import load_config  # noqa: E402
from app.db.models import (  # noqa: E402
    Character,
    CharacterProfile,
    CharacterTrait,
    WorldEvent,
    bootstrap,
    create_engine_factory,
)
from app.world.seed_world import seed_world  # noqa: E402

# (id, first name, last name, biography, traits). The trait set deliberately
# includes a missing key, an out-of-range value and a non-integer value so the
# neutral fallback is exercised by the rehearsal too.
LEGACY_CHARACTERS = [
    {
        "id": "leg_0001",
        "first_name": "Аркадий",
        "last_name": "Перов",
        "biography": "Давно живёт у моря и чинит лодки.",
        "traits": {"sociability": 30, "curiosity": -20, "discipline": 80,
                   "risk_tolerance": 42},
    },
    {
        "id": "leg_0002",
        "first_name": "Нина",
        "last_name": "Соколова",
        "biography": "Любит тишину, книги и длинные прогулки.",
        "traits": {"sociability": -100, "curiosity": 100, "discipline": 0},
    },
    {
        "id": "leg_0003",
        "first_name": "Борис",
        "last_name": "Ильин",
        "biography": "Не любит лишних слов.",
        "traits": {"sociability": 999, "curiosity": "n/a", "discipline": True},
    },
]


def build_legacy_db(path, *, seed=42, characters=None):
    """Create a fresh legacy DB at ``path`` and return the path."""
    base = load_config(os.path.join(ROOT, "config/default.yaml"))
    settings = base.model_copy(update={
        "persistence": base.persistence.model_copy(update={"db_path": str(path)}),
    })
    engine = create_engine_factory(settings)
    try:
        with sessionmaker(bind=engine)() as session:
            bootstrap(engine, settings, seed=seed)
            seed_world(session, settings, settings.world.world_id)
            location_id = session.execute(
                text("SELECT id FROM locations ORDER BY id LIMIT 1")).scalar_one()
            for spec in characters if characters is not None else LEGACY_CHARACTERS:
                cid = spec["id"]
                session.add(Character(
                    id=cid,
                    world_id=settings.world.world_id,
                    type="npc",
                    first_name=spec["first_name"],
                    last_name=spec["last_name"],
                    birth_date="1990-01-01",
                    age=36,
                    sex="M",
                    location_id=location_id,
                    home_location_id=location_id,
                    biography=spec["biography"],
                    created_at=0,
                    updated_at=0,
                ))
                for trait_key, value in spec["traits"].items():
                    session.add(CharacterTrait(
                        character_id=cid, trait_key=trait_key, value=value))
                session.add(CharacterProfile(
                    character_id=cid,
                    biography=spec["biography"],
                    birthplace="неизвестно",
                    education="неизвестно",
                    notes="legacy fixture row",
                ))
                session.add(WorldEvent(
                    world_id=settings.world.world_id,
                    game_timestamp=0,
                    event_type="LEGACY_FIXTURE",
                    actor_id=cid,
                    payload='{"legacy": true}',
                ))
            session.commit()
    finally:
        engine.dispose()
    return path


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python -m tests.m398.fixture_db DB_PATH")
    print(build_legacy_db(sys.argv[1]))
