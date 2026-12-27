import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    VisualObservation,
    VisualObservationRender,
    WorldObject,
    ensure_world_object_visual_columns,
)
from app.inventory import create_object

LEGACY_WORLD_OBJECTS_DDL = """
CREATE TABLE world_objects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id VARCHAR NOT NULL,
    object_type VARCHAR NOT NULL,
    subtype VARCHAR,
    owner_character_id VARCHAR,
    owner_organization_id INTEGER,
    location_id INTEGER NOT NULL,
    condition INTEGER NOT NULL DEFAULT 100,
    quantity INTEGER NOT NULL,
    object_metadata TEXT NOT NULL,
    flammability FLOAT NOT NULL DEFAULT 0.1,
    burn_state VARCHAR NOT NULL DEFAULT 'intact'
)
"""


def _columns(engine):
    with engine.connect() as conn:
        return [
            row[1]
            for row in conn.execute(text("PRAGMA table_info(world_objects)"))
        ]


def _tokens(engine):
    with engine.connect() as conn:
        return {
            row[0]: row[1]
            for row in conn.execute(text(
                "SELECT id, visual_instance_id FROM world_objects ORDER BY id"))
        }


def test_legacy_heal_adds_columns_backfills_once_and_is_idempotent(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as conn:
        conn.execute(text(LEGACY_WORLD_OBJECTS_DDL))
        conn.execute(text(
            "INSERT INTO world_objects "
            "(world_id, object_type, location_id, quantity, object_metadata) "
            "VALUES ('w1', 'crate', 1, 5, '{}'), ('w1', 'barrel', 1, 2, '{}')"))
    assert "visual_instance_id" not in _columns(engine)
    assert "appearance_version" not in _columns(engine)

    ensure_world_object_visual_columns(engine)
    columns = _columns(engine)
    assert "visual_instance_id" in columns
    assert "appearance_version" in columns
    tokens = _tokens(engine)
    assert set(tokens) == {1, 2}
    for token in tokens.values():
        assert isinstance(token, str) and len(token) == 36
        uuid.UUID(token)
    assert tokens[1] != tokens[2]
    with engine.connect() as conn:
        versions = [
            row[0] for row in conn.execute(text(
                "SELECT appearance_version FROM world_objects ORDER BY id"))
        ]
        assert versions == [1, 1]
        index_rows = list(conn.execute(text(
            "PRAGMA index_list(world_objects)")))
        names = {row[1] for row in index_rows}
        assert "uq_world_objects_visual_instance_id" in names
        index_sql = conn.execute(text(
            "SELECT sql FROM sqlite_master WHERE type='index' "
            "AND name='uq_world_objects_visual_instance_id'")).scalar_one()
        assert "WHERE visual_instance_id IS NOT NULL" in index_sql

    # Idempotent + populated tokens are never regenerated.
    fixed = str(uuid.uuid4())
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE world_objects SET visual_instance_id = :t WHERE id = 1"),
            {"t": fixed})
    before = _tokens(engine)
    ensure_world_object_visual_columns(engine)
    ensure_world_object_visual_columns(engine)
    after = _tokens(engine)
    assert after == before
    assert after[1] == fixed

    # A NULL token introduced later is backfilled; existing tokens stay.
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO world_objects "
            "(world_id, object_type, location_id, quantity, object_metadata) "
            "VALUES ('w1', 'basket', 1, 1, '{}')"))
    ensure_world_object_visual_columns(engine)
    healed = _tokens(engine)
    assert healed[1] == before[1]
    assert healed[2] == before[2]
    assert healed[3] is not None and healed[3] not in (healed[1], healed[2])

    # Partial unique index: duplicates rejected, multiple NULLs permitted.
    with pytest.raises(IntegrityError):
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO world_objects "
                "(world_id, object_type, location_id, quantity, object_metadata, "
                "visual_instance_id) VALUES ('w1', 'dup', 1, 1, '{}', :t)"),
                {"t": healed[2]})
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO world_objects "
            "(world_id, object_type, location_id, quantity, object_metadata) "
            "VALUES ('w1', 'null1', 1, 1, '{}'), ('w1', 'null2', 1, 1, '{}')"))
    ensure_world_object_visual_columns(engine)
    final = _tokens(engine)
    assert len(set(final.values())) == len(final)
    assert all(token for token in final.values())
    engine.dispose()


def test_fresh_bootstrap_has_columns_index_and_model_defaults(vm_env):
    with Session(vm_env.engine) as session:
        crate = session.get(WorldObject, vm_env.crate_id)
        assert crate.visual_instance_id
        uuid.UUID(crate.visual_instance_id)
        assert crate.appearance_version == 1
        new_obj = create_object(
            session, vm_env.world_id, "rope", vm_env.loc_a_id, 1)
        assert new_obj.visual_instance_id
        uuid.UUID(new_obj.visual_instance_id)
        assert new_obj.appearance_version == 1
        session.commit()
        tokens_before = {
            row.id: row.visual_instance_id
            for row in session.query(WorldObject).all()
        }
    ensure_world_object_visual_columns(vm_env.engine)
    ensure_world_object_visual_columns(vm_env.engine)
    with Session(vm_env.engine) as session:
        tokens_after = {
            row.id: row.visual_instance_id
            for row in session.query(WorldObject).all()
        }
    assert tokens_after == tokens_before
    with vm_env.engine.connect() as conn:
        names = {
            row[1] for row in conn.execute(text("PRAGMA index_list(world_objects)"))
        }
    assert "uq_world_objects_visual_instance_id" in names


def _render(session, *, key="a" * 64, scope="world:w", status="pending",
            storage_path=None, **overrides):
    values = dict(
        world_id="w",
        dedupe_key=key,
        scope_key=scope,
        status=status,
        snapshot={},
        visible_state_hash="b" * 64,
        provenance={},
        storage_path=storage_path,
    )
    values.update(overrides)
    return VisualObservationRender(**values)


def test_visual_observation_tables_constraints(vm_env):
    wid = vm_env.world_id
    with Session(vm_env.engine) as session:
        # status closed enum + ready requires storage_path
        session.add(_render(session, world_id=wid, status="bogus"))
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()
        session.add(_render(session, world_id=wid, status="ready",
                            storage_path=None))
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

        render = _render(session, world_id=wid)
        session.add(render)
        session.commit()
        render_id = render.id

    with Session(vm_env.engine) as session:
        # unique (world_id, scope_key, dedupe_key)
        session.add(_render(session, world_id=wid))
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

    obs_kwargs = dict(
        world_id=wid,
        observer_character_id=vm_env.observer_id,
        dedupe_key="c" * 64,
        target_kind="world_object",
        target_id=str(vm_env.crate_id),
        area={"kind": "full"},
        camera={"view": "scene", "yaw": 0, "pitch": 0, "zoom": 1},
        snapshot={},
        visible_state_hash="d" * 64,
        asset_id=render_id,
        captured_game_ts=0,
    )
    with Session(vm_env.engine) as session:
        session.add(VisualObservation(**obs_kwargs))
        session.commit()

    with Session(vm_env.engine) as session:
        # unique (world_id, observer_character_id, dedupe_key)
        session.add(VisualObservation(**obs_kwargs))
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

    with Session(vm_env.engine) as session:
        # target_kind closed enum
        with pytest.raises(IntegrityError):
            session.add(VisualObservation(
                **{**obs_kwargs, "dedupe_key": "e" * 64,
                   "target_kind": "bogus"}))
            session.flush()
        session.rollback()

    with Session(vm_env.engine) as session:
        # parent_observation_id self-FK
        with pytest.raises(IntegrityError):
            session.add(VisualObservation(
                **{**obs_kwargs, "dedupe_key": "f" * 64,
                   "parent_observation_id": 999999}))
            session.flush()
        session.rollback()
