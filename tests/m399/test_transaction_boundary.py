"""#399 PR3a — caller-owned atomic live-tick transaction boundaries.

These acceptance tests use a real file-backed SQLite database, the real
bootstrap/seed/population path, and the real engine phases. SQLAlchemy events
observe the transaction; independent connections observe publication.
"""

from __future__ import annotations

import random
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import sessionmaker

from app.api import ticker
from app.characters.generator import generate_population
from app.db.models import (
    Character,
    CharacterPresence,
    CharacterPresenceEvent,
    User,
    WorldClock,
    bootstrap,
    create_engine_factory,
)
from app.presence.lease import join, serialized
from app.simulation.engine import Engine, TickScheduler
from app.simulation.engine import WorldClock as EngineClock
from app.world.seed_world import seed_world


class _PresenceClock:
    def now_utc(self) -> float:
        return 1000.0

    def monotonic_now(self) -> float:
        return 1000.0


@pytest.fixture
def transaction_world(tmp_path, default_settings):
    settings = default_settings.model_copy(update={
        "world": default_settings.world.model_copy(update={
            "live_tick_interval_s": 60.0,
        }),
        "ticks": default_settings.ticks.model_copy(update={
            "time_scale": 60.0,
        }),
        "persistence": default_settings.persistence.model_copy(update={
            "db_path": str(tmp_path / "transaction.db"),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
    })
    engine = create_engine_factory(settings)
    try:
        bootstrap(engine, settings, seed=42)
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        with factory() as session:
            seed_world(session, settings, settings.world.world_id)
            generate_population(
                session, settings, random.Random(42), settings.world.world_id, 2
            )
            owner = User(
                username="tick-owner",
                email="tick-owner@example.test",
                created_at=0,
                session_generation="tick-gen",
            )
            session.add(owner)
            session.flush()
            character = (
                session.query(Character)
                .filter_by(world_id=settings.world.world_id)
                .order_by(Character.id)
                .first()
            )
            character.user_id = owner.id
            session.commit()
            character_id = character.id
            owner_id = owner.id
        yield SimpleNamespace(
            settings=settings,
            engine=engine,
            factory=factory,
            world_id=settings.world.world_id,
            character_id=character_id,
            owner_id=owner_id,
        )
    finally:
        engine.dispose()


@contextmanager
def _sql_events(engine):
    statements: list[str] = []
    commits: list[object] = []
    rollbacks: list[object] = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.split()))

    def on_commit(conn):
        commits.append(conn)

    def on_rollback(conn):
        rollbacks.append(conn)

    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    event.listen(engine, "commit", on_commit)
    event.listen(engine, "rollback", on_rollback)
    try:
        yield SimpleNamespace(
            statements=statements, commits=commits, rollbacks=rollbacks
        )
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)
        event.remove(engine, "commit", on_commit)
        event.remove(engine, "rollback", on_rollback)


def _record_engine_steps(monkeypatch):
    calls: list[dict] = []
    real_step = Engine.step

    def recording_step(self, *args, **kwargs):
        calls.append(kwargs.copy())
        return real_step(self, *args, **kwargs)

    monkeypatch.setattr(Engine, "step", recording_step)
    return calls


def _read_state(engine, world_id: str, character_id: str):
    with engine.connect() as connection:
        clock = connection.execute(
            text("SELECT game_timestamp FROM world_clock WHERE world_id = :world_id"),
            {"world_id": world_id},
        ).scalar_one()
        needs = connection.execute(
            text(
                "SELECT hunger, thirst, energy, hygiene, comfort, social, safety, "
                "entertainment, privacy, updated_at FROM character_needs "
                "WHERE character_id = :character_id"
            ),
            {"character_id": character_id},
        ).one()
    return int(clock), tuple(needs)


def _assert_begin_precedes_clock_read(statements: list[str]):
    normalized = [statement.upper() for statement in statements]
    begin = normalized.index("BEGIN IMMEDIATE")
    clock_read = next(
        index
        for index, statement in enumerate(normalized)
        if statement.startswith("SELECT") and "FROM WORLD_CLOCK" in statement
    )
    assert begin < clock_read, "serialized() must take the write lock before clock read"


def test_success_at_persistence_interval_has_one_outer_commit(
    transaction_world, monkeypatch
):
    env = transaction_world
    baseline = _read_state(env.engine, env.world_id, env.character_id)
    step_calls = _record_engine_steps(monkeypatch)

    with _sql_events(env.engine) as observed:
        with env.factory() as session:
            with serialized(session):
                outer_connection = session.connection()
                carry = ticker.step_world_live_in_session(
                    session, env.settings, carry=0.0
                )
                assert session.in_transaction()
                assert _read_state(env.engine, env.world_id, env.character_id) == baseline
            assert observed.commits == [], "the tick body must not commit"
            session.commit()
        assert len(observed.commits) == 1, "outer caller must commit exactly once"
        outer_rollbacks = [
            connection
            for connection in observed.rollbacks
            if connection is outer_connection
        ]
        assert outer_rollbacks == [], "outer serialized transaction must not roll back"

    assert carry == pytest.approx(0.0)
    assert len(step_calls) == 1
    assert step_calls[0].get("commit_interval") is False
    _assert_begin_precedes_clock_read(observed.statements)

    published = _read_state(env.engine, env.world_id, env.character_id)
    assert published[0] == baseline[0] + 60
    assert published[1] != baseline[1], "a real engine phase must publish an effect"
    assert published[1][-1] == 60, "the real needs phase must reach the new clock"


def test_failure_after_step_returns_rolls_back_clock_and_phase_effect(
    transaction_world, monkeypatch
):
    env = transaction_world
    baseline = _read_state(env.engine, env.world_id, env.character_id)
    step_calls = _record_engine_steps(monkeypatch)

    with _sql_events(env.engine) as observed:
        with pytest.raises(RuntimeError, match="abort after real step"):
            with env.factory() as session:
                with serialized(session):
                    outer_connection = session.connection()
                    carry = ticker.step_world_live_in_session(
                        session, env.settings, carry=0.0
                    )
                    assert carry == pytest.approx(0.0)
                    assert session.get(WorldClock, env.world_id).game_timestamp == 60
                    assert (
                        _read_state(env.engine, env.world_id, env.character_id)
                        == baseline
                    )
                    raise RuntimeError("abort after real step")
        assert observed.commits == []
        outer_rollbacks = [
            connection
            for connection in observed.rollbacks
            if connection is outer_connection
        ]
        assert len(outer_rollbacks) == 1, (
            "outer serialized transaction must roll back exactly once"
        )

    assert len(step_calls) == 1
    assert step_calls[0].get("commit_interval") is False
    assert _read_state(env.engine, env.world_id, env.character_id) == baseline


@pytest.mark.parametrize("order", ["tick-first", "join-first"])
def test_join_records_only_the_corresponding_committed_clock(transaction_world, order):
    env = transaction_world
    first_entered = threading.Event()
    second_ready = threading.Event()
    second_lock_attempted = threading.Event()
    release_first = threading.Event()
    second_thread: list[int] = []

    def mark_second():
        second_thread.append(threading.get_ident())
        second_ready.set()

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        if (
            statement.strip().upper() == "BEGIN IMMEDIATE"
            and second_thread
            and threading.get_ident() == second_thread[0]
        ):
            second_lock_attempted.set()

    def run_tick():
        with env.factory() as session:
            if order == "join-first":
                mark_second()
            with serialized(session):
                if order == "tick-first":
                    first_entered.set()
                carry = ticker.step_world_live_in_session(
                    session, env.settings, carry=0.0
                )
                if order == "tick-first":
                    assert release_first.wait(timeout=10), "tick was not released"
            session.commit()
        return carry

    def run_join():
        with env.factory() as session:
            if order == "tick-first":
                mark_second()
            with serialized(session):
                if order == "join-first":
                    first_entered.set()
                clock = session.get(WorldClock, env.world_id).game_timestamp
                if order == "join-first":
                    assert release_first.wait(timeout=10), "join was not released"
                state = join(
                    session,
                    world_id=env.world_id,
                    character_id=env.character_id,
                    owner_id=env.owner_id,
                    session_generation="tick-gen",
                    client_instance_id="tab-a",
                    runtime_generation="runtime-1",
                    game_timestamp=int(clock),
                    event_cursor=0,
                    clock=_PresenceClock(),
                )
            session.commit()
        return int(clock), state

    event.listen(env.engine, "before_cursor_execute", before_cursor_execute)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first_worker, second_worker = (
                (run_join, run_tick)
                if order == "join-first"
                else (run_tick, run_join)
            )
            first_future = pool.submit(first_worker)
            try:
                assert first_entered.wait(timeout=10), (
                    "first transaction never acquired lock"
                )
                second_future = pool.submit(second_worker)
                assert second_ready.wait(timeout=10), (
                    "second transaction never started"
                )
                assert second_lock_attempted.wait(timeout=10), (
                    "second never requested lock"
                )
            finally:
                release_first.set()
            if order == "join-first":
                join_future, tick_future = first_future, second_future
            else:
                tick_future, join_future = first_future, second_future
            carry = tick_future.result(timeout=20)
            join_clock, joined = join_future.result(timeout=20)
    finally:
        event.remove(env.engine, "before_cursor_execute", before_cursor_execute)

    expected_boundary = 60 if order == "tick-first" else 0
    assert carry == pytest.approx(0.0)
    assert join_clock == expected_boundary
    assert joined["joined_game_timestamp"] == expected_boundary

    with env.factory() as session:
        final_clock = session.get(WorldClock, env.world_id).game_timestamp
        presence = session.get(CharacterPresence, env.character_id)
        presence_event = (
            session.query(CharacterPresenceEvent)
            .filter_by(character_id=env.character_id, reason="join")
            .one()
        )

    assert final_clock == 60
    assert presence.state == "PRESENT"
    assert presence.joined_game_timestamp == expected_boundary
    assert presence_event.game_timestamp == expected_boundary


def test_legacy_live_wrapper_commits_and_preserves_fractional_carry(transaction_world):
    env = transaction_world
    baseline = _read_state(env.engine, env.world_id, env.character_id)

    with _sql_events(env.engine) as observed:
        carry = ticker.step_world_live(env.factory, env.settings, carry=0.5)

    assert carry == pytest.approx(0.5)
    assert observed.commits, "legacy wrapper must still publish its tick"
    assert observed.rollbacks == []
    published = _read_state(env.engine, env.world_id, env.character_id)
    assert published[0] == baseline[0] + 60
    assert published[1] != baseline[1]


def test_default_engine_step_still_commits_at_persistence_interval(transaction_world):
    env = transaction_world
    baseline = _read_state(env.engine, env.world_id, env.character_id)

    with env.factory() as session:
        engine = Engine(EngineClock(initial_timestamp=0), TickScheduler())
        with _sql_events(env.engine) as observed:
            engine.step(
                minutes=60,
                session=session,
                world_id=env.world_id,
                settings=env.settings,
            )
        assert len(observed.commits) == 1
        assert observed.rollbacks == []

    published = _read_state(env.engine, env.world_id, env.character_id)
    assert published[0] == baseline[0] + 60
    assert published[1] != baseline[1]


def test_pause_keeps_carry_and_unpause_keeps_fraction(transaction_world):
    env = transaction_world
    with env.factory() as session:
        clock = session.get(WorldClock, env.world_id)
        clock.is_paused = True
        session.commit()
    baseline = _read_state(env.engine, env.world_id, env.character_id)

    with _sql_events(env.engine) as paused:
        carry = ticker.step_world_live(env.factory, env.settings, carry=0.5)

    assert carry == pytest.approx(0.5)
    assert paused.commits == []
    assert _read_state(env.engine, env.world_id, env.character_id) == baseline

    with env.factory() as session:
        clock = session.get(WorldClock, env.world_id)
        clock.is_paused = False
        clock.time_scale = 60.0
        session.commit()

    with _sql_events(env.engine) as resumed:
        carry = ticker.step_world_live(env.factory, env.settings, carry=0.5)

    assert carry == pytest.approx(0.5)
    assert resumed.commits
    published = _read_state(env.engine, env.world_id, env.character_id)
    assert published[0] == baseline[0] + 60
