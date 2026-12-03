"""#399 B3 — FK-safe account deletion with every PR2 child table populated."""

from __future__ import annotations

import re
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.orm import sessionmaker
from tests.helpers import auth_client, session_cookie

from app.api.app import create_app
from app.db.models import (
    Character,
    CharacterCommandReceipt,
    CharacterPresence,
    CharacterPresenceEvent,
    CharacterPresenceParticipant,
    CharacterTask,
    CharacterTaskAuthority,
    Location,
    User,
    bootstrap,
    create_engine_factory,
)

_DELETE_FROM = re.compile(
    r"^\s*DELETE\s+FROM\s+[\"`]?([A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)
_REQUIRED_DELETE_ORDER = (
    "character_command_receipts",
    "character_task_authority",
    "character_presence_participants",
    "character_presence_events",
    "character_presence",
    "character_tasks",
    "characters",
    "users",
)


@pytest.fixture
def deletion_env(tmp_path, default_settings):
    path = tmp_path / "account-delete.db"
    settings = default_settings.model_copy(update={
        "persistence": default_settings.persistence.model_copy(
            update={"db_path": str(path)},
        ),
    })
    engine = create_engine_factory(settings)
    bootstrap(engine, settings, seed=42)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    with factory() as session:
        session.add(Location(
            id=1,
            world_id=settings.world.world_id,
            type="island",
            name="Deletion test island",
            capacity=100,
            access_level="public",
        ))
        session.flush()
        owner = User(
            username="doomed-owner",
            email="doomed-owner@example.test",
            created_at=0,
            session_generation="doomed-generation",
        )
        other = User(
            username="other-owner",
            email="other-owner@example.test",
            created_at=0,
            session_generation="other-generation",
        )
        session.add_all([owner, other])
        session.flush()

        common = {
            "world_id": settings.world.world_id,
            "birth_date": "1990-01-01",
            "age": 30,
            "sex": "F",
            "alive": True,
            "location_id": 1,
            "home_location_id": 1,
            "created_at": 0,
            "updated_at": 0,
        }
        doomed = Character(
            id="doomed-character",
            type="player",
            first_name="Doomed",
            last_name="Character",
            user_id=owner.id,
            **common,
        )
        unrelated = Character(
            id="other-character",
            type="player",
            first_name="Other",
            last_name="Character",
            user_id=other.id,
            **common,
        )
        session.add_all([doomed, unrelated])
        session.flush()

        task_common = {
            "priority": 10,
            "task_type": "IDLE",
            "status": "planned",
            "source": "test",
            "parameters": '{"action":"idle"}',
            "created_at": 0,
        }
        doomed_task = CharacterTask(character_id=doomed.id, **task_common)
        doomed_task_cross_character = CharacterTask(
            character_id=doomed.id, **task_common,
        )
        other_task = CharacterTask(character_id=unrelated.id, **task_common)
        other_task_cross_character = CharacterTask(
            character_id=unrelated.id, **task_common,
        )
        session.add_all([
            doomed_task,
            doomed_task_cross_character,
            other_task,
            other_task_cross_character,
        ])
        session.flush()

        session.add_all([
            CharacterPresence(
                character_id=doomed.id,
                world_id=settings.world.world_id,
                owner_id=owner.id,
                state="PRESENT",
                epoch=3,
                runtime_generation="runtime-doomed",
                session_generation="doomed-generation",
                joined_game_timestamp=100,
                event_cursor=2,
                last_heartbeat_at=1000.0,
                expires_at=2000.0,
                updated_at=1001.0,
            ),
            CharacterPresence(
                character_id=unrelated.id,
                world_id=settings.world.world_id,
                owner_id=other.id,
                state="PRESENT",
                epoch=7,
                runtime_generation="runtime-other",
                session_generation="other-generation",
                joined_game_timestamp=700,
                event_cursor=1,
                last_heartbeat_at=1700.0,
                expires_at=2700.0,
                updated_at=1701.0,
            ),
        ])
        session.add_all([
            CharacterPresenceParticipant(
                character_id=doomed.id,
                client_instance_id="doomed-tab-a",
                session_generation="doomed-generation",
                joined_at=1000.0,
                last_heartbeat_at=1001.0,
                expires_at=2000.0,
            ),
            CharacterPresenceParticipant(
                character_id=doomed.id,
                client_instance_id="doomed-tab-b",
                session_generation="doomed-generation",
                joined_at=1002.0,
                last_heartbeat_at=1003.0,
                expires_at=2000.0,
            ),
            CharacterPresenceParticipant(
                character_id=unrelated.id,
                client_instance_id="other-tab",
                session_generation="other-generation",
                joined_at=1700.0,
                last_heartbeat_at=1701.0,
                expires_at=2700.0,
            ),
        ])
        session.add_all([
            CharacterPresenceEvent(
                character_id=doomed.id,
                from_state="ABSENT",
                to_state="PRESENT",
                epoch=3,
                runtime_generation="runtime-doomed",
                game_timestamp=100,
                event_cursor=1,
                reason="join",
                created_at=1000.0,
            ),
            CharacterPresenceEvent(
                character_id=doomed.id,
                from_state="PRESENT",
                to_state="PRESENT",
                epoch=3,
                runtime_generation="runtime-doomed",
                game_timestamp=101,
                event_cursor=2,
                reason="heartbeat",
                created_at=1001.0,
            ),
            CharacterPresenceEvent(
                character_id=unrelated.id,
                from_state="ABSENT",
                to_state="PRESENT",
                epoch=7,
                runtime_generation="runtime-other",
                game_timestamp=700,
                event_cursor=1,
                reason="join",
                created_at=1700.0,
            ),
        ])

        authority_common = {
            "authority_epoch": 3,
            "source": "test",
            "created_at": 1000.0,
        }
        session.add_all([
            CharacterTaskAuthority(
                task_id=doomed_task.id,
                character_id=doomed.id,
                **authority_common,
            ),
            # The task is doomed even though this row points at the other character.
            CharacterTaskAuthority(
                task_id=doomed_task_cross_character.id,
                character_id=unrelated.id,
                **authority_common,
            ),
            CharacterTaskAuthority(
                task_id=other_task.id,
                character_id=unrelated.id,
                **authority_common,
            ),
            # The character is doomed even though this row points at the other task.
            CharacterTaskAuthority(
                task_id=other_task_cross_character.id,
                character_id=doomed.id,
                **authority_common,
            ),
        ])

        receipt_common = {
            "session_generation": "doomed-generation",
            "authority_epoch": 3,
            "payload_hash": "payload-hash",
            "outcome_json": '{"status":"accepted"}',
            "created_at": 1000.0,
        }
        session.add_all([
            CharacterCommandReceipt(
                character_id=doomed.id,
                owner_id=owner.id,
                idempotency_key="doomed-normal",
                **receipt_common,
            ),
            CharacterCommandReceipt(
                character_id=unrelated.id,
                owner_id=other.id,
                idempotency_key="other-normal",
                session_generation="other-generation",
                authority_epoch=7,
                payload_hash="other-payload-hash",
                outcome_json='{"status":"accepted","value":"other"}',
                created_at=1700.0,
            ),
            # Owner scope must remove this row before the user delete.
            CharacterCommandReceipt(
                character_id=unrelated.id,
                owner_id=owner.id,
                idempotency_key="doomed-owner-other-character",
                **receipt_common,
            ),
            # Character scope must remove this row before the character delete.
            CharacterCommandReceipt(
                character_id=doomed.id,
                owner_id=other.id,
                idempotency_key="other-owner-doomed-character",
                session_generation="other-generation",
                authority_epoch=7,
                payload_hash="cross-payload-hash",
                outcome_json='{"status":"accepted","value":"cross"}',
                created_at=1701.0,
            ),
        ])
        session.commit()

        unrelated_rows = [
            (User, other.id),
            (Character, unrelated.id),
            (CharacterTask, other_task.id),
            (CharacterTask, other_task_cross_character.id),
            (CharacterPresence, unrelated.id),
            (CharacterPresenceParticipant, session.query(
                CharacterPresenceParticipant,
            ).filter_by(client_instance_id="other-tab").one().id),
            (CharacterPresenceEvent, session.query(
                CharacterPresenceEvent,
            ).filter_by(character_id=unrelated.id).one().id),
            (CharacterTaskAuthority, other_task.id),
            (CharacterCommandReceipt, session.query(
                CharacterCommandReceipt,
            ).filter_by(idempotency_key="other-normal").one().id),
        ]
        doomed_task_ids = [doomed_task.id, doomed_task_cross_character.id]

    app = create_app(settings, factory)
    client = auth_client(app, settings, owner)
    try:
        yield SimpleNamespace(
            path=path,
            settings=settings,
            engine=engine,
            factory=factory,
            app=app,
            client=client,
            owner=owner,
            owner_id=owner.id,
            doomed_character_ids=[doomed.id],
            doomed_task_ids=doomed_task_ids,
            unrelated_rows=unrelated_rows,
        )
    finally:
        client.close()
        engine.dispose()


def _row(engine, model, primary_key):
    table = model.__table__
    columns = list(table.primary_key.columns)
    values = primary_key if isinstance(primary_key, tuple) else (primary_key,)
    with engine.connect() as connection:
        row = connection.execute(
            select(table).where(*(
                column == value for column, value in zip(columns, values, strict=True)
            )),
        ).first()
    return None if row is None else tuple(row)


def _database_dump(path):
    with sqlite3.connect(path) as connection:
        return tuple(connection.iterdump())


def _delete_tables(statements):
    tables = []
    for statement in statements:
        match = _DELETE_FROM.match(statement)
        if match:
            tables.append(match.group(1))
    return tables


def test_account_delete_cascades_all_pr2_children_and_preserves_unrelated_rows(deletion_env):
    env = deletion_env
    with env.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1

    unrelated_before = {
        (model.__name__, primary_key): _row(env.engine, model, primary_key)
        for model, primary_key in env.unrelated_rows
    }

    response = env.client.post(
        "/auth/account/delete",
        json={"confirm": env.owner.username},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}
    with env.factory() as session:
        assert session.get(User, env.owner_id) is None
        assert session.query(Character).filter(
            Character.user_id == env.owner_id,
        ).count() == 0
        assert session.query(CharacterTask).filter(
            CharacterTask.character_id.in_(env.doomed_character_ids),
        ).count() == 0
        assert session.query(CharacterPresence).filter(
            CharacterPresence.character_id.in_(env.doomed_character_ids),
        ).count() == 0
        assert session.query(CharacterPresenceParticipant).filter(
            CharacterPresenceParticipant.character_id.in_(env.doomed_character_ids),
        ).count() == 0
        assert session.query(CharacterPresenceEvent).filter(
            CharacterPresenceEvent.character_id.in_(env.doomed_character_ids),
        ).count() == 0
        assert session.query(CharacterTaskAuthority).filter(
            (CharacterTaskAuthority.task_id.in_(env.doomed_task_ids))
            | CharacterTaskAuthority.character_id.in_(env.doomed_character_ids),
        ).count() == 0
        assert session.query(CharacterCommandReceipt).filter(
            (CharacterCommandReceipt.owner_id == env.owner_id)
            | CharacterCommandReceipt.character_id.in_(env.doomed_character_ids),
        ).count() == 0

        # No unrelated row may be removed or rewritten.
        assert session.query(User).count() == 1
        assert session.query(Character).count() == 1
        assert session.query(CharacterTask).count() == 2
        assert session.query(CharacterPresence).count() == 1
        assert session.query(CharacterPresenceParticipant).count() == 1
        assert session.query(CharacterPresenceEvent).count() == 1
        assert session.query(CharacterTaskAuthority).count() == 1
        assert session.query(CharacterCommandReceipt).count() == 1

    for model, primary_key in env.unrelated_rows:
        key = (model.__name__, primary_key)
        assert _row(env.engine, model, primary_key) == unrelated_before[key]

    with env.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []


def test_account_delete_removes_cross_linked_presence_and_preserves_unrelated(deletion_env):
    env = deletion_env
    unrelated_before = {
        (model.__name__, primary_key): _row(env.engine, model, primary_key)
        for model, primary_key in env.unrelated_rows
    }

    with env.factory() as session:
        other = session.query(User).filter_by(username="other-owner").one()
        cross_linked = Character(
            id="cross-linked-character",
            type="player",
            first_name="Cross",
            last_name="Linked",
            user_id=other.id,
            world_id=env.settings.world.world_id,
            birth_date="1990-01-01",
            age=30,
            sex="F",
            alive=True,
            location_id=1,
            home_location_id=1,
            created_at=0,
            updated_at=0,
        )
        session.add(cross_linked)
        session.flush()
        session.add(CharacterPresence(
            character_id=cross_linked.id,
            world_id=env.settings.world.world_id,
            owner_id=env.owner_id,
            state="PRESENT",
            epoch=1,
            updated_at=100.0,
        ))
        session.commit()

    cross_character_before = _row(env.engine, Character, cross_linked.id)
    response = env.client.post(
        "/auth/account/delete",
        json={"confirm": env.owner.username},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}
    with env.factory() as session:
        assert session.get(User, env.owner_id) is None
        assert session.get(CharacterPresence, cross_linked.id) is None

    assert _row(env.engine, Character, cross_linked.id) == cross_character_before
    for model, primary_key in env.unrelated_rows:
        key = (model.__name__, primary_key)
        assert _row(env.engine, model, primary_key) == unrelated_before[key]

    with env.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []


def test_account_delete_failure_before_commit_rolls_back_every_child(deletion_env):
    env = deletion_env
    before = _database_dump(env.path)
    statements = []
    delete_tables = []

    def fail_before_user_delete(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
        match = _DELETE_FROM.match(statement)
        if match:
            delete_tables.append(match.group(1))
        if match and match.group(1) == "users":
            raise RuntimeError("injected pre-commit account deletion failure")

    event.listen(env.engine, "before_cursor_execute", fail_before_user_delete)
    try:
        with pytest.raises(RuntimeError, match="injected pre-commit account deletion failure"):
            env.client.post(
                "/auth/account/delete",
                json={"confirm": env.owner.username},
            )
    finally:
        event.remove(env.engine, "before_cursor_execute", fail_before_user_delete)
        env.engine.dispose()

    assert {
        "character_command_receipts",
        "character_task_authority",
        "character_presence_participants",
        "character_presence_events",
        "character_presence",
        "character_tasks",
        "characters",
    } <= set(delete_tables)
    assert not any(
        re.search(r"PRAGMA\s+foreign_keys\s*=\s*OFF", statement, re.IGNORECASE)
        for statement in statements
    )
    assert _database_dump(env.path) == before


def test_account_delete_emits_dependency_safe_pr2_delete_order(deletion_env):
    env = deletion_env
    statements = []

    def record_statement(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    client = TestClient(env.app, raise_server_exceptions=False)
    client.cookies.set(
        env.settings.api.cookie_name,
        session_cookie(env.settings, env.owner),
    )
    event.listen(env.engine, "before_cursor_execute", record_statement)
    try:
        response = client.post(
            "/auth/account/delete",
            json={"confirm": env.owner.username},
        )
    finally:
        event.remove(env.engine, "before_cursor_execute", record_statement)
        client.close()

    observed = _delete_tables(statements)
    missing = set(_REQUIRED_DELETE_ORDER) - set(observed)
    assert not missing, f"missing DELETE statements: {sorted(missing)}; observed: {observed}"

    positions = {table: observed.index(table) for table in _REQUIRED_DELETE_ORDER}
    assert positions["character_command_receipts"] < positions["character_presence_participants"]
    assert positions["character_command_receipts"] < positions["character_presence_events"]
    assert positions["character_task_authority"] < positions["character_presence_participants"]
    assert positions["character_task_authority"] < positions["character_presence_events"]
    assert positions["character_presence_participants"] < positions["character_presence"]
    assert positions["character_presence_events"] < positions["character_presence"]
    assert positions["character_presence"] < positions["character_tasks"]
    assert positions["character_tasks"] < positions["characters"]
    assert positions["characters"] < positions["users"]
    assert not any(
        re.search(r"PRAGMA\s+foreign_keys\s*=\s*OFF", statement, re.IGNORECASE)
        for statement in statements
    )
    assert response.status_code == 200, response.text
