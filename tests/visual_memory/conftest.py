import pathlib
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from app.config.config import load_config
from app.db.models import (
    Character,
    Location,
    User,
    WorldObject,
    bootstrap,
    create_engine_factory,
)

CONFIG_PATH = pathlib.Path(__file__).resolve().parents[2] / "config" / "default.yaml"
_SETTINGS = load_config(str(CONFIG_PATH))


@pytest.fixture()
def vm_env(tmp_path):
    """File-backed world with one public location, one other location, an
    observer character, NPCs (alive/dead/far), and public/owned objects."""
    settings = _SETTINGS.model_copy(update={
        "persistence": _SETTINGS.persistence.model_copy(update={
            "db_path": str(tmp_path / "vm.db"),
        }),
    })
    engine = create_engine_factory(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    world_id = settings.world.world_id
    with factory() as s:
        bootstrap(engine, settings, seed=42)
        owner_user = User(username="vm_owner", email="vm_owner@example.com",
                          created_at=0)
        other_user = User(username="vm_other", email="vm_other@example.com",
                          created_at=0)
        s.add_all([owner_user, other_user])
        s.flush()
        loc_a = Location(
            world_id=world_id, type="settlement", name="Деревня",
            access_level="public",
        )
        loc_b = Location(
            world_id=world_id, type="house", name="Изолированный дом",
            access_level="public",
        )
        s.add_all([loc_a, loc_b])
        s.flush()
        observer = Character(
            id="obs_player", world_id=world_id, user_id=owner_user.id,
            type="player", first_name="Иван", last_name="Петров",
            birth_date="1990-01-01", age=36, sex="M", alive=True,
            location_id=loc_a.id, created_at=0, updated_at=0,
            looks="высокий, короткая тёмная борода",
        )
        npc = Character(
            id="npc_anna", world_id=world_id, user_id=None, type="npc",
            first_name="Анна", last_name="Ким", birth_date="1995-01-01",
            age=31, sex="F", alive=True, location_id=loc_a.id,
            created_at=0, updated_at=0, looks="рыжие волосы до плеч",
        )
        npc_far = Character(
            id="npc_far", world_id=world_id, user_id=None, type="npc",
            first_name="Дальний", last_name="Житель",
            birth_date="1980-01-01", age=46, sex="M", alive=True,
            location_id=loc_b.id, created_at=0, updated_at=0,
        )
        npc_dead = Character(
            id="npc_dead", world_id=world_id, user_id=None, type="npc",
            first_name="Мёртвый", last_name="Житель",
            birth_date="1970-01-01", age=56, sex="M", alive=False,
            location_id=loc_a.id, created_at=0, updated_at=0,
        )
        s.add_all([observer, npc, npc_far, npc_dead])
        s.flush()
        crate = WorldObject(
            world_id=world_id, object_type="crate", subtype="wooden",
            location_id=loc_a.id, quantity=5, condition=80,
            object_metadata=(
                '{"secret_token":"object-metadata-secret","material":"oak",'
                '"worn":false}'
            ),
        )
        crate_far = WorldObject(
            world_id=world_id, object_type="crate", subtype="wooden",
            location_id=loc_b.id, quantity=5, condition=80,
            object_metadata="{}",
        )
        owned_coat = WorldObject(
            world_id=world_id, object_type="coat", subtype="winter",
            owner_character_id="obs_player", location_id=loc_a.id,
            quantity=1, condition=95,
            object_metadata='{"worn":true,"slot":"upper_body"}',
        )
        foreign_dagger = WorldObject(
            world_id=world_id, object_type="dagger", subtype="steel",
            owner_character_id="npc_anna", location_id=loc_a.id,
            quantity=1, condition=100, object_metadata="{}",
        )
        jacket = WorldObject(
            world_id=world_id, object_type="jacket", subtype="canvas",
            owner_character_id="npc_anna", location_id=loc_a.id,
            quantity=1, condition=100,
            object_metadata='{"worn":true,"slot":"upper_body"}',
        )
        s.add_all([crate, crate_far, owned_coat, foreign_dagger, jacket])
        s.commit()
        env = SimpleNamespace(
            settings=settings,
            engine=engine,
            factory=factory,
            world_id=world_id,
            loc_a_id=loc_a.id,
            loc_b_id=loc_b.id,
            observer_id=observer.id,
            npc_id=npc.id,
            npc_far_id=npc_far.id,
            npc_dead_id=npc_dead.id,
            owner_user_id=owner_user.id,
            other_user_id=other_user.id,
            crate_id=crate.id,
            crate_far_id=crate_far.id,
            owned_coat_id=owned_coat.id,
            foreign_dagger_id=foreign_dagger.id,
            jacket_id=jacket.id,
        )
    yield env
    engine.dispose()
