"""#399 PR2 — additive schema and backfill on a genuine pre-#399 SQLite file."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.orm import sessionmaker

from app.db.models import (
    Base,
    Character,
    CharacterPresence,
    Location,
    User,
    World,
    create_engine_factory,
)
from app.presence.backfill import _ensure_schema, backfill, main

_PRESENCE_TABLES = {
    "character_presence",
    "character_presence_participants",
    "character_presence_events",
    "character_task_authority",
    "character_command_receipts",
}
_PRESENCE_FIELDS = (
    "character_id",
    "world_id",
    "owner_id",
    "state",
    "epoch",
    "runtime_generation",
    "session_generation",
    "joined_game_timestamp",
    "event_cursor",
    "last_heartbeat_at",
    "expires_at",
    "updated_at",
)


@pytest.fixture
def legacy_db(tmp_path, default_settings):
    path = tmp_path / "pre-399.db"
    settings = default_settings.model_copy(update={
        "persistence": default_settings.persistence.model_copy(update={"db_path": str(path)}),
    })
    engine = create_engine_factory(settings)
    legacy_tables = [
        table for table in Base.metadata.sorted_tables if table.name not in _PRESENCE_TABLES
    ]
    Base.metadata.create_all(engine, tables=legacy_tables, checkfirst=True)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        with factory() as session:
            session.add(World(
                id=settings.world.world_id,
                seed=42,
                start_real=settings.world.start_real_timestamp,
                config_sha256="test-config",
            ))
            session.flush()
            session.add(Location(
                id=1,
                world_id=settings.world.world_id,
                type="island",
                name="Legacy island",
                capacity=100,
                access_level="public",
            ))
            session.flush()
            owner_a = User(
                username="owner-a",
                email="owner-a@example.test",
                created_at=0,
                session_generation="gen-a",
            )
            owner_b = User(
                username="owner-b",
                email="owner-b@example.test",
                created_at=0,
                session_generation="gen-b",
            )
            session.add_all([owner_a, owner_b])
            session.flush()
            common = {
                "world_id": settings.world.world_id,
                "birth_date": "1990-01-01",
                "age": 30,
                "sex": "M",
                "location_id": 1,
                "home_location_id": 1,
                "created_at": 0,
                "updated_at": 0,
            }
            session.add_all([
                Character(
                    id="owner-a",
                    type="player",
                    first_name="Owner",
                    last_name="A",
                    alive=True,
                    user_id=owner_a.id,
                    **common,
                ),
                Character(
                    id="owner-b",
                    type="player",
                    first_name="Owner",
                    last_name="B",
                    alive=True,
                    user_id=owner_b.id,
                    **common,
                ),
                Character(
                    id="npc",
                    type="npc",
                    first_name="NPC",
                    last_name="One",
                    alive=True,
                    user_id=None,
                    **common,
                ),
            ])
            session.commit()
        yield SimpleNamespace(
            path=path,
            engine=engine,
            factory=factory,
            world_id=settings.world.world_id,
            owner_a_id=owner_a.id,
            owner_b_id=owner_b.id,
        )
    finally:
        engine.dispose()


def _table_names(engine):
    return set(inspect(engine).get_table_names())


def _data_dump(engine):
    with engine.connect() as connection:
        return {
            table: [tuple(row) for row in connection.execute(
                text(f'SELECT * FROM "{table}" ORDER BY rowid')
            )]
            for table in sorted(_table_names(engine))
        }


def _full_dump(path):
    with closing(sqlite3.connect(path)) as connection:
        return tuple(connection.iterdump())


def _presence_rows(factory):
    with factory() as session:
        rows = session.query(CharacterPresence).order_by(CharacterPresence.character_id).all()
        return [tuple(getattr(row, field) for field in _PRESENCE_FIELDS) for row in rows]


def _expected_absent(env, character_id, owner_id):
    return (
        character_id,
        env.world_id,
        owner_id,
        "ABSENT",
        0,
        "legacy",
        None,
        None,
        None,
        None,
        None,
        0,
    )


def test_ensure_schema_adds_exactly_five_empty_tables_without_touching_legacy_data(legacy_db):
    before_tables = _table_names(legacy_db.engine)
    before_data = _data_dump(legacy_db.engine)
    assert before_tables.isdisjoint(_PRESENCE_TABLES)

    _ensure_schema(legacy_db.engine)
    _ensure_schema(legacy_db.engine)

    after_tables = _table_names(legacy_db.engine)
    after_data = _data_dump(legacy_db.engine)
    assert after_tables - before_tables == _PRESENCE_TABLES
    assert before_tables - after_tables == set()
    assert {table: after_data[table] for table in before_tables} == before_data
    assert all(after_data[table] == [] for table in _PRESENCE_TABLES)


def test_dry_run_reports_would_be_inserts_without_presence_rows(legacy_db):
    _ensure_schema(legacy_db.engine)
    before = _data_dump(legacy_db.engine)

    with legacy_db.factory() as session:
        report = backfill(session, apply=False)
        session.commit()

    assert report == {"scanned": 3, "inserted": 2, "skipped": 1, "invalid": 0}
    assert _presence_rows(legacy_db.factory) == []
    assert _data_dump(legacy_db.engine) == before


def test_apply_backfills_only_missing_owners_and_second_apply_is_identical(legacy_db):
    _ensure_schema(legacy_db.engine)

    with legacy_db.factory() as session:
        first = backfill(session, apply=True)
        session.commit()

    assert first == {"scanned": 3, "inserted": 2, "skipped": 1, "invalid": 0}
    assert _presence_rows(legacy_db.factory) == [
        _expected_absent(legacy_db, "owner-a", legacy_db.owner_a_id),
        _expected_absent(legacy_db, "owner-b", legacy_db.owner_b_id),
    ]
    first_dump = _full_dump(legacy_db.path)

    with legacy_db.factory() as session:
        second = backfill(session, apply=True)
        session.commit()

    assert second == {"scanned": 3, "inserted": 0, "skipped": 3, "invalid": 0}
    assert _full_dump(legacy_db.path) == first_dump


def test_existing_present_row_is_never_overwritten(legacy_db):
    _ensure_schema(legacy_db.engine)
    with legacy_db.factory() as session:
        session.add(CharacterPresence(
            character_id="owner-b",
            world_id=legacy_db.world_id,
            owner_id=legacy_db.owner_b_id,
            state="PRESENT",
            epoch=7,
            runtime_generation="runtime-live",
            session_generation="gen-b",
            joined_game_timestamp=123,
            event_cursor=456,
            last_heartbeat_at=1000.0,
            expires_at=1045.0,
            updated_at=1001.0,
        ))
        session.commit()
    before = _presence_rows(legacy_db.factory)[0]

    with legacy_db.factory() as session:
        report = backfill(session, apply=True)
        session.commit()

    assert report == {"scanned": 3, "inserted": 1, "skipped": 2, "invalid": 0}
    after = {row[0]: row for row in _presence_rows(legacy_db.factory)}
    assert after["owner-a"] == _expected_absent(legacy_db, "owner-a", legacy_db.owner_a_id)
    assert after["owner-b"] == before


def _cli_output(capsys):
    captured = capsys.readouterr()
    assert captured.err == ""
    lines = captured.out.splitlines()
    assert len(lines) == 2
    return json.loads(lines[0]), lines[1]


def test_cli_default_and_explicit_dry_run_then_apply_print_json_and_summary(legacy_db, capsys):
    assert main(["--db", str(legacy_db.path)]) == 0
    report, summary = _cli_output(capsys)
    assert report == {"scanned": 3, "inserted": 2, "skipped": 1, "invalid": 0}
    assert summary == "dry-run: scanned=3 would_insert=2 skipped=1 invalid=0"
    assert _presence_rows(legacy_db.factory) == []

    assert main(["--db", str(legacy_db.path), "--dry-run"]) == 0
    report, summary = _cli_output(capsys)
    assert report == {"scanned": 3, "inserted": 2, "skipped": 1, "invalid": 0}
    assert summary == "dry-run: scanned=3 would_insert=2 skipped=1 invalid=0"
    assert _presence_rows(legacy_db.factory) == []

    assert main(["--db", str(legacy_db.path), "--apply"]) == 0
    report, summary = _cli_output(capsys)
    assert report == {"scanned": 3, "inserted": 2, "skipped": 1, "invalid": 0}
    assert summary == "apply: scanned=3 inserted=2 skipped=1 invalid=0"
    assert len(_presence_rows(legacy_db.factory)) == 2


def test_dangling_owner_and_world_references_are_invalid_and_not_inserted(legacy_db):
    _ensure_schema(legacy_db.engine)
    raw = legacy_db.engine.raw_connection()
    try:
        raw.execute("PRAGMA foreign_keys=OFF")
        raw.execute("UPDATE characters SET user_id = ? WHERE id = ?", (999999, "owner-a"))
        raw.execute(
            "UPDATE characters SET world_id = ? WHERE id = ?",
            ("missing-world", "owner-b"),
        )
        raw.commit()
        raw.execute("PRAGMA foreign_keys=ON")
    finally:
        raw.close()

    with legacy_db.factory() as session:
        report = backfill(session, apply=True)
        session.commit()

    assert report == {"scanned": 3, "inserted": 0, "skipped": 1, "invalid": 2}
    assert _presence_rows(legacy_db.factory) == []
