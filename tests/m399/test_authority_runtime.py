"""#399 PR3 step 2 — flag-gated authority runtime acceptance on real SQLite.

The oracle is the public app/ticker behavior plus committed SQLite rows.  SQL
events observe transaction ownership; they do not replace the authority path.
"""

from __future__ import annotations

import asyncio
import fcntl
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker
from tests.helpers import auth_client

from app.api import ticker
from app.api.app import create_app
from app.db.models import (
    Character,
    CharacterPresence,
    CharacterPresenceEvent,
    CharacterPresenceParticipant,
    Location,
    User,
    WorldClock,
    bootstrap,
    create_engine_factory,
)
from app.presence import lease as lease_module
from app.presence.lease import join, serialized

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
_PARTICIPANT_FIELDS = (
    "id",
    "character_id",
    "client_instance_id",
    "session_generation",
    "joined_at",
    "last_heartbeat_at",
    "expires_at",
    "left_at",
)
_EVENT_FIELDS = (
    "id",
    "character_id",
    "from_state",
    "to_state",
    "epoch",
    "runtime_generation",
    "game_timestamp",
    "event_cursor",
    "reason",
    "created_at",
)
_AUTHORITY_READ = re.compile(
    r"\bFROM\s+(?:users|character_presence)\b", re.IGNORECASE
)
_PRESENCE_MUTATION = re.compile(
    r"^\s*(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+"
    r"(?:character_presence|character_presence_participants|character_presence_events)\b",
    re.IGNORECASE,
)


class _Clock:
    def __init__(self) -> None:
        self.utc = 1000.0
        self.monotonic = 500.0

    def now_utc(self) -> float:
        return self.utc

    def monotonic_now(self) -> float:
        return self.monotonic

    def advance(self, seconds: float) -> None:
        self.utc += seconds
        self.monotonic += seconds


@pytest.fixture
def authority_env(tmp_path, default_settings, monkeypatch):
    settings = default_settings.model_copy(update={
        "world": default_settings.world.model_copy(update={
            "presence_authority_enabled": True,
            "live_tick_enabled": False,
        }),
        "persistence": default_settings.persistence.model_copy(update={
            "db_path": str(tmp_path / "authority.db"),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
    })
    engine = create_engine_factory(settings)
    bootstrap(engine, settings, seed=42)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    clock = _Clock()
    monkeypatch.setattr(lease_module, "_DEFAULT_CLOCK", clock)

    with factory() as session:
        session.add(Location(
            id=1,
            world_id=settings.world.world_id,
            type="island",
            name="Authority island",
            capacity=100,
            access_level="public",
        ))
        owner = User(
            username="authority-owner",
            email="authority-owner@example.test",
            created_at=0,
            session_generation="owner-gen",
        )
        other = User(
            username="authority-other",
            email="authority-other@example.test",
            created_at=0,
            session_generation="other-gen",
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
        session.add_all([
            Character(
                id="owner-a",
                type="player",
                first_name="Owner",
                last_name="A",
                user_id=owner.id,
                **common,
            ),
            Character(
                id="owner-b",
                type="player",
                first_name="Owner",
                last_name="B",
                user_id=owner.id,
                **common,
            ),
            Character(
                id="other-c",
                type="player",
                first_name="Other",
                last_name="C",
                user_id=other.id,
                **common,
            ),
        ])
        session.commit()
        owner_id = owner.id
        other_id = other.id

    env = SimpleNamespace(
        settings=settings,
        engine=engine,
        factory=factory,
        clock=clock,
        owner=owner,
        other=other,
        owner_id=owner_id,
        other_id=other_id,
        owner_characters=("owner-a", "owner-b"),
        other_character="other-c",
    )
    try:
        yield env
    finally:
        engine.dispose()


def _join(env, character_id, owner_id, session_generation, tab, *, timestamp=100):
    with env.factory() as session:
        with serialized(session):
            join(
                session,
                world_id=env.settings.world.world_id,
                character_id=character_id,
                owner_id=owner_id,
                session_generation=session_generation,
                client_instance_id=tab,
                runtime_generation="runtime-old",
                game_timestamp=timestamp,
                event_cursor=timestamp // 10,
                clock=env.clock,
            )
        session.commit()


def _seed_leases(env):
    _join(env, "owner-a", env.owner_id, "owner-gen", "tab-a")
    _join(env, "owner-a", env.owner_id, "owner-gen", "tab-b")
    _join(env, "owner-b", env.owner_id, "owner-gen", "tab-c", timestamp=200)
    _join(env, "other-c", env.other_id, "other-gen", "other-tab", timestamp=300)


def _presence_snapshot(factory, character_id):
    with factory() as session:
        presence = session.get(CharacterPresence, character_id)
        participants = (
            session.query(CharacterPresenceParticipant)
            .filter_by(character_id=character_id)
            .order_by(CharacterPresenceParticipant.id)
            .all()
        )
        events = (
            session.query(CharacterPresenceEvent)
            .filter_by(character_id=character_id)
            .order_by(CharacterPresenceEvent.id)
            .all()
        )
        return {
            "presence": None if presence is None else tuple(
                getattr(presence, field) for field in _PRESENCE_FIELDS
            ),
            "participants": [tuple(getattr(row, field) for field in _PARTICIPANT_FIELDS)
                             for row in participants],
            "events": [tuple(getattr(row, field) for field in _EVENT_FIELDS) for row in events],
        }


def _database_dump(path):
    with closing(sqlite3.connect(path)) as connection:
        return tuple(connection.iterdump())


def _user_generation(factory, user_id):
    with factory() as session:
        return session.get(User, user_id).session_generation


@contextmanager
def _inject_commit_failure(monkeypatch, message):
    """Fail the outer commit after pending mutations are flushed.

    An engine-level ``commit`` listener runs *after* the DBAPI commit, so it
    cannot prove rollback. Patching ``Session.commit`` to flush and then raise
    keeps both authority and lease mutations issued-but-uncommitted; the app's
    session context manager then rolls the single transaction back.
    """
    from sqlalchemy.orm import Session

    original_commit = Session.commit

    def failing_commit(self):
        self.flush()
        raise RuntimeError(message)

    monkeypatch.setattr(Session, "commit", failing_commit)
    try:
        yield
    finally:
        monkeypatch.setattr(Session, "commit", original_commit)


def _release_ticker_lock():
    fd = ticker._TICK_LOCK_FD
    if fd is not None:
        ticker._TICK_LOCK_FD = None
        fd.close()


@contextmanager
def _sql_events(engine):
    observed = []
    original_statements = getattr(ticker, "_STEPPED_INFO", None)

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        observed.append(("sql", " ".join(statement.split())))

    def on_commit(conn):
        observed.append(("commit", conn))

    def on_rollback(conn):
        observed.append(("rollback", conn))

    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    event.listen(engine, "commit", on_commit)
    event.listen(engine, "rollback", on_rollback)
    try:
        yield observed
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)
        event.remove(engine, "commit", on_commit)
        event.remove(engine, "rollback", on_rollback)
        assert original_statements == getattr(ticker, "_STEPPED_INFO", None)


def _assert_logout_transaction(observed):
    kinds = [kind for kind, _ in observed]
    statements = [value for kind, value in observed if kind == "sql"]
    sql_positions = [index for index, (kind, _) in enumerate(observed) if kind == "sql"]
    begins = [index for index, statement in enumerate(statements)
              if statement.upper() == "BEGIN IMMEDIATE"]
    assert len(begins) == 1, f"logout must serialize once: {statements}"
    begin = sql_positions[begins[0]]
    commits = [index for index, (kind, _) in enumerate(observed) if kind == "commit"]
    assert len(commits) == 1, f"logout must own exactly one outer commit: {kinds}"
    commit = commits[0]
    mutations = [
        sql_positions[index] for index, statement in enumerate(statements)
        if _PRESENCE_MUTATION.search(statement)
    ]
    assert mutations, f"logout never mutated presence: {statements}"
    assert all(begin < index < commit for index in mutations), (
        f"presence mutation outside the serialized transaction: {statements}"
    )
    reads = [
        sql_positions[index] for index, statement in enumerate(statements)
        if index > begins[0] and _AUTHORITY_READ.search(statement)
    ]
    assert reads, f"logout did not read authority under the write lock: {statements}"
    assert all(begin < index < commit for index in reads), (
        f"authority read outside the serialized transaction: {statements}"
    )


def test_flag_off_logout_keeps_legacy_stateless_behavior(authority_env):
    env = authority_env
    _seed_leases(env)
    before = {character_id: _presence_snapshot(env.factory, character_id)
              for character_id in (*env.owner_characters, env.other_character)}
    settings = env.settings.model_copy(update={
        "world": env.settings.world.model_copy(update={"presence_authority_enabled": False}),
    })
    app = create_app(settings, env.factory)
    client = auth_client(app, settings, env.owner)
    try:
        response = client.post("/auth/logout")
    finally:
        client.close()

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert _user_generation(env.factory, env.owner_id) == "owner-gen"
    assert {character_id: _presence_snapshot(env.factory, character_id)
            for character_id in before} == before


def test_flag_on_logout_revokes_every_account_lease_and_both_sessions(authority_env):
    env = authority_env
    _seed_leases(env)
    before = {character_id: _presence_snapshot(env.factory, character_id)
              for character_id in (*env.owner_characters, env.other_character)}
    app = create_app(env.settings, env.factory)
    first = auth_client(app, env.settings, env.owner)
    second = auth_client(app, env.settings, env.owner)
    try:
        assert first.get("/auth/me").status_code == 200
        assert second.get("/auth/me").status_code == 200
        with _sql_events(env.engine) as observed:
            response = first.post("/auth/logout")
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}
        _assert_logout_transaction(observed)

        assert _user_generation(env.factory, env.owner_id) != "owner-gen"
        assert _user_generation(env.factory, env.other_id) == "other-gen"
        for character_id in env.owner_characters:
            after = _presence_snapshot(env.factory, character_id)
            previous = before[character_id]
            assert after["presence"] is not None
            assert after["presence"][3] == "ABSENT"
            assert after["presence"][4] == previous["presence"][4] + 1
            assert after["presence"][6] is None
            assert all(participant[7] == env.clock.utc for participant in after["participants"])
            assert after["events"][-1][2:4] == ("PRESENT", "ABSENT")
            assert after["events"][-1][4] == after["presence"][4]
            assert after["events"][-1][8] == "logout"
        assert _presence_snapshot(env.factory, env.other_character) == before[env.other_character]
        assert first.get("/auth/me").status_code == 401
        assert second.get("/auth/me").status_code == 401
    finally:
        first.close()
        second.close()


def test_flag_on_logout_failure_rolls_back_generation_and_all_leases(authority_env, monkeypatch):
    env = authority_env
    _seed_leases(env)
    before = _database_dump(env.settings.persistence.db_path)
    statements = []

    def record_statement(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.split()))

    app = create_app(env.settings, env.factory)
    client = auth_client(app, env.settings, env.owner)
    event.listen(env.engine, "before_cursor_execute", record_statement)
    try:
        with _inject_commit_failure(monkeypatch, "injected logout commit failure"):
            with pytest.raises(RuntimeError, match="injected logout commit failure"):
                client.post("/auth/logout")
    finally:
        event.remove(env.engine, "before_cursor_execute", record_statement)
        client.close()

    assert any(re.search(r"\bUPDATE\s+users\b", statement, re.IGNORECASE)
               for statement in statements)
    assert any(_PRESENCE_MUTATION.search(statement) for statement in statements)
    assert _database_dump(env.settings.persistence.db_path) == before


async def _drive_until_invalidated(env, timeout=2.0):
    with env.factory() as session:
        expected_rows = session.query(CharacterPresence).count()
    task = ticker.start_tick_driver(env.settings, env.factory)
    assert task is not None, "test worker did not acquire the ticker flock"
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            with env.factory() as session:
                rows = session.query(CharacterPresence).filter_by(
                    runtime_generation="runtime-old"
                ).all()
                if not rows and session.query(CharacterPresence).count() == expected_rows:
                    return
            await asyncio.sleep(0.01)
        pytest.fail("ticker flock holder did not invalidate the old runtime generation")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        _release_ticker_lock()


async def _drive_until_generation_invalidated(env, generation, timeout=2.0):
    with env.factory() as session:
        expected_rows = session.query(CharacterPresence).count()
    task = ticker.start_tick_driver(env.settings, env.factory)
    assert task is not None, "test worker did not acquire the ticker flock"
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            with env.factory() as session:
                rows = session.query(CharacterPresence).filter_by(
                    runtime_generation=generation
                ).all()
                if not rows and session.query(CharacterPresence).count() == expected_rows:
                    return
            await asyncio.sleep(0.01)
        pytest.fail(
            "ticker flock holder did not invalidate the prior authority generation"
        )
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        _release_ticker_lock()


def test_only_ticker_flock_holder_bumps_generation_and_restart_invalidates_atomically(
    authority_env,
):
    env = authority_env
    _seed_leases(env)
    before = {character_id: _presence_snapshot(env.factory, character_id)
              for character_id in (*env.owner_characters, env.other_character)}
    settings = env.settings.model_copy(update={
        "world": env.settings.world.model_copy(update={
            "live_tick_enabled": True,
            "live_tick_interval_s": 3600.0,
        }),
    })
    env.settings = settings
    with env.factory() as session:
        session.get(WorldClock, settings.world.world_id).is_paused = True
        session.commit()

    lock_path = f"{settings.persistence.db_path}.tick.lock"
    with open(lock_path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        task = ticker.start_tick_driver(settings, env.factory)
        assert task is None, "a worker without the flock must not become generation owner"
    assert {character_id: _presence_snapshot(env.factory, character_id)
            for character_id in before} == before

    asyncio.run(_drive_until_invalidated(env))
    after = {character_id: _presence_snapshot(env.factory, character_id)
             for character_id in before}
    generations = set()
    for character_id in before:
        previous = before[character_id]
        current = after[character_id]
        assert current["presence"][3] == "ABSENT"
        assert current["presence"][4] == previous["presence"][4] + 1
        assert current["presence"][5] != "runtime-old"
        assert current["presence"][6] is None
        assert all(participant[7] == env.clock.utc for participant in current["participants"])
        assert current["events"][-1][2:4] == ("PRESENT", "ABSENT")
        assert current["events"][-1][4] == current["presence"][4]
        assert current["events"][-1][8] == "runtime_invalidated"
        generations.add(current["presence"][5])
    assert len(generations) == 1, "one ticker owner must publish one durable generation"


def test_restart_invalidation_failure_rolls_back_every_old_generation_row(
    authority_env, monkeypatch
):
    env = authority_env
    _seed_leases(env)
    settings = env.settings.model_copy(update={
        "world": env.settings.world.model_copy(update={
            "live_tick_enabled": True,
            "live_tick_interval_s": 3600.0,
        }),
    })
    env.settings = settings
    with env.factory() as session:
        session.get(WorldClock, settings.world.world_id).is_paused = True
        session.commit()

    # Rollback baseline must reflect the state at invalidation start, i.e.
    # AFTER this test's own paused-clock setup commit.
    before = _database_dump(env.settings.persistence.db_path)

    touched_presence = False

    def record_statement(conn, cursor, statement, parameters, context, executemany):
        nonlocal touched_presence
        if _PRESENCE_MUTATION.search(statement):
            touched_presence = True

    event.listen(env.engine, "before_cursor_execute", record_statement)
    try:
        with _inject_commit_failure(
            monkeypatch, "injected restart invalidation failure"
        ):
            with pytest.raises(RuntimeError, match="injected restart invalidation failure"):
                asyncio.run(_drive_until_invalidated(env))
    finally:
        event.remove(env.engine, "before_cursor_execute", record_statement)
        _release_ticker_lock()

    assert touched_presence
    assert _database_dump(env.settings.persistence.db_path) == before


def _join_with_runtime(env, character_id, owner_id, session_generation, tab,
                       runtime_generation, *, timestamp=100):
    with env.factory() as session:
        with serialized(session):
            join(
                session,
                world_id=env.settings.world.world_id,
                character_id=character_id,
                owner_id=owner_id,
                session_generation=session_generation,
                client_instance_id=tab,
                runtime_generation=runtime_generation,
                game_timestamp=timestamp,
                event_cursor=timestamp // 10,
                clock=env.clock,
            )
        session.commit()


def test_restart_invalidates_prior_authority_generation_not_only_runtime_old(
    authority_env,
):
    """Peer review #399 PR3: a ticker restart must invalidate EVERY prior
    authority-enabled generation, not only the pre-authority ``runtime-old``.

    Rows left behind by a previous authority-enabled runtime
    (``runtime-previous-uuid``) must drop to ABSENT with epoch+1, participants
    left, and a ``runtime_invalidated`` event under the newly published
    generation.  Current production only invalidates ``runtime-old``, so this
    test is expected RED until the invalidation predicate covers prior
    authority generations.
    """
    env = authority_env
    previous_generation = "runtime-previous-uuid"
    _join_with_runtime(
        env, "owner-a", env.owner_id, "owner-gen", "tab-a", previous_generation
    )
    _join_with_runtime(
        env, "owner-a", env.owner_id, "owner-gen", "tab-b", previous_generation
    )
    _join_with_runtime(
        env, "owner-b", env.owner_id, "owner-gen", "tab-c", previous_generation,
        timestamp=200,
    )
    _join_with_runtime(
        env, "other-c", env.other_id, "other-gen", "other-tab", previous_generation,
        timestamp=300,
    )
    before = {character_id: _presence_snapshot(env.factory, character_id)
              for character_id in (*env.owner_characters, env.other_character)}
    settings = env.settings.model_copy(update={
        "world": env.settings.world.model_copy(update={
            "live_tick_enabled": True,
            "live_tick_interval_s": 3600.0,
        }),
    })
    env.settings = settings
    with env.factory() as session:
        session.get(WorldClock, settings.world.world_id).is_paused = True
        session.commit()

    asyncio.run(_drive_until_generation_invalidated(env, previous_generation))
    after = {character_id: _presence_snapshot(env.factory, character_id)
             for character_id in before}
    generations = set()
    for character_id in before:
        previous = before[character_id]
        current = after[character_id]
        assert current["presence"][3] == "ABSENT"
        assert current["presence"][4] == previous["presence"][4] + 1
        assert current["presence"][5] != previous_generation
        assert current["presence"][6] is None
        assert all(participant[7] == env.clock.utc for participant in current["participants"])
        assert current["events"][-1][2:4] == ("PRESENT", "ABSENT")
        assert current["events"][-1][4] == current["presence"][4]
        assert current["events"][-1][8] == "runtime_invalidated"
        generations.add(current["presence"][5])
    assert len(generations) == 1, "one ticker owner must publish one durable generation"
