"""#491 lens<->3D fixture world: coordinate-bearing locations (settlement,
house, pier), an observer, NPCs, public/owned/worn/carried objects and
resident creatures (present + boat_away)."""
import pathlib
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from app.config.config import load_config
from app.db.models import (
    Character,
    Location,
    User,
    WorldCreature,
    WorldObject,
    bootstrap,
    create_engine_factory,
)

CONFIG_PATH = pathlib.Path(__file__).resolve().parents[2] / "config" / "default.yaml"
_SETTINGS = load_config(str(CONFIG_PATH))


@pytest.fixture()
def env491(tmp_path):
    settings = _SETTINGS.model_copy(update={
        "persistence": _SETTINGS.persistence.model_copy(update={
            "db_path": str(tmp_path / "m492.db"),
        }),
    })
    engine = create_engine_factory(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    world_id = settings.world.world_id
    with factory() as s:
        bootstrap(engine, settings, seed=42)
        owner_user = User(username="m492_owner", email="m492_owner@example.com",
                          created_at=0)
        other_user = User(username="m492_other", email="m492_other@example.com",
                          created_at=0)
        s.add_all([owner_user, other_user])
        s.flush()
        loc_a = Location(
            world_id=world_id, type="settlement", name="Деревня",
            x=30.0, y=40.0, access_level="public",
        )
        loc_b = Location(
            world_id=world_id, type="house", name="Изолированный дом",
            x=70.0, y=60.0, access_level="public",
        )
        pier = Location(
            world_id=world_id, type="pier", name="Причал",
            x=85.0, y=50.0, access_level="public",
        )
        closed = Location(
            world_id=world_id, type="house", name="Закрытый дом",
            x=60.0, y=20.0, access_level="closed",
        )
        s.add_all([loc_a, loc_b, pier, closed])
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
        s.add_all([observer, npc, npc_far])
        s.flush()
        crate = WorldObject(
            world_id=world_id, object_type="crate", subtype="wooden",
            location_id=loc_a.id, quantity=5, condition=80,
            object_metadata='{"worn":false}',
        )
        crate_far = WorldObject(
            world_id=world_id, object_type="crate", subtype="wooden",
            location_id=loc_b.id, quantity=5, condition=80,
            object_metadata="{}",
        )
        worn_coat = WorldObject(
            world_id=world_id, object_type="coat", subtype="winter",
            owner_character_id="obs_player", location_id=loc_a.id,
            quantity=1, condition=95,
            object_metadata='{"worn":true,"slot":"upper_body"}',
        )
        carried_crate = WorldObject(
            world_id=world_id, object_type="crate", subtype="wooden",
            location_id=pier.id, quantity=1, condition=90,
            object_metadata=(
                '{"offer_crate":true,"phase":"carrying",'
                '"executor_id":"obs_player","day":1,"version":1}'
            ),
        )
        stale_crate = WorldObject(
            world_id=world_id, object_type="crate", subtype="wooden",
            location_id=loc_b.id, quantity=1, condition=90,
            object_metadata=(
                '{"offer_crate":true,"phase":"carrying",'
                '"executor_id":"npc_anna","day":1,"version":1}'
            ),
        )
        foreign_dagger = WorldObject(
            world_id=world_id, object_type="dagger", subtype="steel",
            owner_character_id="npc_anna", location_id=loc_a.id,
            quantity=1, condition=100, object_metadata="{}",
        )
        s.add_all([crate, crate_far, worn_coat, carried_crate, stale_crate,
                   foreign_dagger])
        s.flush()
        exila = WorldCreature(
            id="exila_1", world_id=world_id, kind="exila", name="Эксила",
            location_id=loc_a.id, state="roaming",
        )
        away = WorldCreature(
            id="cat_away", world_id=world_id, kind="cat", name="Ушедший кот",
            location_id=loc_a.id, state="boat_away",
        )
        s.add_all([exila, away])
        s.commit()
        env = SimpleNamespace(
            settings=settings, engine=engine, factory=factory,
            world_id=world_id,
            loc_a_id=loc_a.id, loc_b_id=loc_b.id, pier_id=pier.id,
            closed_id=closed.id,
            observer_id=observer.id, npc_id=npc.id, npc_far_id=npc_far.id,
            owner_user_id=owner_user.id, other_user_id=other_user.id,
            crate_id=crate.id, crate_far_id=crate_far.id,
            worn_coat_id=worn_coat.id, carried_crate_id=carried_crate.id,
            stale_crate_id=stale_crate.id, foreign_dagger_id=foreign_dagger.id,
            exila_id=exila.id, away_id=away.id,
        )
    yield env
    engine.dispose()
