"""#400 motivation W2-A/W2-B -- wish table and flag-gated exactly-once acceptance.

RED acceptance: this module pins the expected production shape and is expected
to fail until W2-A (additive ``character_wishes`` table) and W2-B (flag-gated
exactly-once accept/defer) land.  No ``skip``/``xfail``: every test either
passes against the implemented contract or fails loudly.

Pinned contract
===============

Schema (W2-A)
-------------
* ``app.db.models.CharacterWish`` -> table ``character_wishes`` (the 55th
  table).  Columns used by these tests: ``id``, ``world_id``,
  ``character_id``, ``status``, ``source_text``, ``action_type``, ``params``,
  ``reason``, ``dedup_key``, ``context_revision``, ``authority_epoch``,
  ``created_game``, ``valid_until_game``, ``deferred_until_game``,
  ``task_id``, ``terminal_reason``, ``updated_at``.
* Additive only: a populated pre-#400 DB bootstrapped again keeps every
  ``CharacterGoal``/``CharacterDesire`` row.

Wish statuses: proposed -> accepted -> running -> completed|failed|cancelled;
proposed -> deferred|expired|superseded|unavailable.  ``accepted`` means the
task exists but has NOT started; ``running`` is set only on activation.

Service (W2-B) -- ``app.actions.wishes``
----------------------------------------
``propose_wish(session, world_id, character, *, action_type, params,
source_text, reason, dedup_key, context_revision, authority_epoch,
session_generation, game_timestamp, settings, valid_until_game=None)``
    -> ``CharacterWish | None``.  Flag ON requires the live PRESENT lease
    (same rule as ``enqueue_task``).  Default TTL = 60 game minutes:
    ``valid_until_game = game_timestamp + 60``.  A live proposal with the
    same ``dedup_key`` is not duplicated (one row).

``accept_wish(session, world_id, character, wish_id, game_timestamp,
settings, *, authority_epoch=None, session_generation=None,
idempotency_key=None, now_utc=None) -> dict``

``defer_wish(... same signature ...) -> dict``
    Both validate authority, revalidate the wish (status/TTL/cooldown/context
    revision) and are exactly-once per ``(character, idempotency_key)`` via
    ``character_command_receipts``.  They NEVER commit: the caller owns
    ``lease.serialized`` + exactly one commit, like ``app.presence.lease``.
    Outcome keys: ``wish_id``, ``status``, ``task_id``.  Flag OFF raises
    ``PresenceError(PRESENCE_UNAVAILABLE)`` before any write.  Defer sets
    ``deferred_until_game = game_timestamp + 30`` and hides the wish.

``expire_wish(session, world_id, character, wish_id, game_timestamp,
settings) -> dict``
    TTL sweep: no-op before ``valid_until_game``; at/after it the wish becomes
    ``expired`` once (inclusive boundary), with no task and no penalty.

Lifecycle integration
---------------------
* accept -> wish ``accepted`` + exactly one planned ``CharacterTask``;
  activation -> ``running``; completion -> ``completed``; failure -> ``failed``.
* admin cancel of the wish's planned task -> terminal ``cancelled``.
* death after a failed wish preserves the already-terminal ``failed``.

Concurrency: real file-backed WAL SQLite (``create_engine_factory``), two
independent sessions (connections); threads only order the accept-vs-defer
race -- the writer lock serializes the effects.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from tests.helpers import auth_client, session_cookie

from app.actions.lifecycle import _advance_character, activate, complete_task, fail_task
from app.api.app import create_app
from app.characters.health import handle_death
from app.db.models import (
    Character,
    CharacterCommandReceipt,
    CharacterDesire,
    CharacterGoal,
    CharacterNeeds,
    CharacterTask,
    Location,
    PresenceRuntimeState,
    User,
    WorldEvent,
    bootstrap,
    create_engine_factory,
)
from app.presence import lease as lease_module
from app.presence.lease import PresenceError, join, serialized

TERMINAL = {"completed", "failed", "cancelled"}
TTL_GAME_MINUTES = 60
DEFER_COOLDOWN_GAME_MINUTES = 30


class _Clock:
    """Deterministic UTC/monotonic source (real TTL semantics, fixed values)."""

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


def _file_settings(default_settings, tmp_path, *, flag):
    return default_settings.model_copy(update={
        "world": default_settings.world.model_copy(update={
            "presence_authority_enabled": flag,
            "live_tick_enabled": False,
        }),
        "persistence": default_settings.persistence.model_copy(update={
            "db_path": str(tmp_path / "wish.db"),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
    })


@pytest.fixture
def wish_env(tmp_path, default_settings, monkeypatch):
    """File-backed WAL world with one joined-able owner and one admin."""
    settings = _file_settings(default_settings, tmp_path, flag=True)
    settings_off = _file_settings(default_settings, tmp_path, flag=False)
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
            name="Wish island",
            capacity=100,
            access_level="public",
        ))
        owner = User(
            username="wish-owner",
            email="wish-owner@example.test",
            created_at=0,
            session_generation="owner-gen",
        )
        admin = User(
            username="wish-admin",
            email="wish-admin@example.test",
            role="admin",
            created_at=0,
            session_generation="admin-gen",
        )
        session.add_all([owner, admin])
        session.flush()
        session.add(Character(
            id="wish-hero",
            world_id=settings.world.world_id,
            type="player",
            first_name="Hero",
            last_name="Wish",
            birth_date="1990-01-01",
            age=30,
            sex="F",
            alive=True,
            location_id=1,
            home_location_id=1,
            user_id=owner.id,
            control_mode="AUTONOMOUS",
            created_at=0,
            updated_at=0,
        ))
        session.add(CharacterNeeds(
            character_id="wish-hero",
            hunger=50.0, thirst=50.0, energy=50.0, hygiene=50.0,
            comfort=50.0, social=50.0, safety=50.0, entertainment=50.0,
            privacy=50.0, updated_at=0,
        ))
        session.commit()
        owner_id = owner.id
        admin_id = admin.id

    env = SimpleNamespace(
        settings=settings,
        settings_off=settings_off,
        engine=engine,
        factory=factory,
        clock=clock,
        world_id=settings.world.world_id,
        character_id="wish-hero",
        owner=owner,
        owner_id=owner_id,
        owner_generation="owner-gen",
        admin=admin,
        admin_id=admin_id,
    )
    try:
        yield env
    finally:
        engine.dispose()


# ---------- lazy contract seams (RED: modules/classes do not exist yet) ----------

def _service():
    from app.actions import wishes
    return wishes


def _wish_model():
    from app.db.models import CharacterWish
    return CharacterWish


# ---------- read helpers ----------

def _wish_row(env, wish_id):
    with env.factory() as session:
        return session.get(_wish_model(), wish_id)


def _wish_count(env):
    with env.factory() as session:
        return session.query(_wish_model()).count()


def _task_count(env):
    with env.factory() as session:
        return session.query(CharacterTask).filter_by(
            character_id=env.character_id).count()


def _receipt_count(env):
    with env.factory() as session:
        return session.query(CharacterCommandReceipt).filter_by(
            character_id=env.character_id).count()


def _event_types(env):
    with env.factory() as session:
        return {
            row[0] for row in session.query(WorldEvent.event_type)
            .filter_by(world_id=env.world_id).all()
        }


def _needs_snapshot(env):
    with env.factory() as session:
        needs = session.query(CharacterNeeds).filter_by(
            character_id=env.character_id).one()
        return (
            needs.hunger, needs.thirst, needs.energy, needs.hygiene,
            needs.comfort, needs.social, needs.safety, needs.entertainment,
            needs.privacy,
        )


# ---------- action helpers ----------

def _join(env):
    with env.factory() as session:
        with serialized(session):
            state = join(
                session,
                world_id=env.world_id,
                character_id=env.character_id,
                owner_id=env.owner_id,
                session_generation=env.owner_generation,
                client_instance_id="tab-a",
                runtime_generation="runtime-1",
                game_timestamp=100,
                event_cursor=10,
                clock=env.clock,
            )
        session.commit()
    return state["epoch"]


def _propose(env, *, key="hunger", action_type="EAT", params=None, game=100,
             context_revision=1, epoch=1, valid_until_game=None):
    wishes = _service()
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        wish = wishes.propose_wish(
            session,
            env.world_id,
            character,
            action_type=action_type,
            params={} if params is None else params,
            source_text="Хочу есть",
            reason="Голод высокий",
            dedup_key=key,
            context_revision=context_revision,
            authority_epoch=epoch,
            session_generation=env.owner_generation,
            game_timestamp=game,
            settings=env.settings,
            valid_until_game=valid_until_game,
        )
        session.commit()
        return None if wish is None else wish.id


def _accept(env, wish_id, *, key="accept-1", epoch=1, game=100,
            context_revision=None):
    wishes = _service()
    extra = {} if context_revision is None else {
        "context_revision": context_revision,
    }
    with env.factory() as session:
        with serialized(session):
            character = session.get(Character, env.character_id)
            outcome = wishes.accept_wish(
                session,
                env.world_id,
                character,
                wish_id,
                game,
                env.settings,
                authority_epoch=epoch,
                session_generation=env.owner_generation,
                idempotency_key=key,
                now_utc=env.clock.utc,
                **extra,
            )
        session.commit()
        return outcome


def _accept_lenient(env, wish_id, **kwargs):
    try:
        return _accept(env, wish_id, **kwargs)
    except PresenceError as exc:
        return {"error": exc.code, "task_id": None}


def _defer(env, wish_id, *, key="defer-1", epoch=1, game=100):
    wishes = _service()
    with env.factory() as session:
        with serialized(session):
            character = session.get(Character, env.character_id)
            outcome = wishes.defer_wish(
                session,
                env.world_id,
                character,
                wish_id,
                game,
                env.settings,
                authority_epoch=epoch,
                session_generation=env.owner_generation,
                idempotency_key=key,
                now_utc=env.clock.utc,
            )
        session.commit()
        return outcome


def _expire(env, wish_id, *, game):
    wishes = _service()
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        outcome = wishes.expire_wish(
            session, env.world_id, character, wish_id, game, env.settings,
        )
        session.commit()
        return outcome


def _accept_idle_and_activate(env, *, epoch):
    wish_id = _propose(env, action_type="IDLE")
    outcome = _accept(env, wish_id, key=f"accept-idle-{wish_id}", epoch=epoch)
    task_id = outcome["task_id"]
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        task = activate(
            session, character, 100, env.settings,
            authority_epoch=epoch,
            session_generation=env.owner_generation,
            now_utc=env.clock.utc,
        )
        session.commit()
    assert task.id == task_id
    return wish_id, task_id


# ---------- 1. schema: additive character_wishes table ----------

def test_wish_table_is_additive_and_preserves_goal_and_desire_rows(tmp_path, default_settings):
    from sqlalchemy import inspect as sqla_inspect
    from sqlalchemy.orm import Session

    settings = _file_settings(default_settings, tmp_path, flag=False)
    engine = create_engine_factory(settings)
    bootstrap(engine, settings, seed=42)
    try:
        with Session(engine) as session:
            session.add(Location(
                id=1, world_id=settings.world.world_id, type="island",
                name="Old island", capacity=100, access_level="public",
            ))
            session.flush()  # FK ordering: no ORM relationships by convention
            session.add(Character(
                id="old-hero", world_id=settings.world.world_id, type="npc",
                first_name="Old", last_name="Hero", birth_date="1980-01-01",
                age=40, sex="M", alive=True, location_id=1,
                created_at=0, updated_at=0,
            ))
            session.flush()  # FK ordering: no ORM relationships by convention
            session.add(CharacterGoal(
                world_id=settings.world.world_id, character_id="old-hero",
                goal_type="travel_to", params={"location_id": 1},
                status="queued", source_text="Иди к острову",
                created_at=5, updated_at=5,
            ))
            session.add(CharacterDesire(
                world_id=settings.world.world_id, character_id="old-hero",
                source_text="Хочу дружить", catalog_key="relationship",
                status="active", interpretation={"catalog_key": "relationship"},
                created_at=6, updated_at=6,
            ))
            session.commit()

        # create_all runs twice on the already-populated old DB.
        bootstrap(engine, settings, seed=42)
        bootstrap(engine, settings, seed=42)

        tables = set(sqla_inspect(engine).get_table_names())
        assert "character_wishes" in tables
        with Session(engine) as session:
            goals = session.query(CharacterGoal).all()
            desires = session.query(CharacterDesire).all()
        assert [(g.id, g.goal_type, g.status, g.source_text) for g in goals] == [
            (goals[0].id, "travel_to", "queued", "Иди к острову"),
        ]
        assert [(d.id, d.catalog_key, d.status, d.source_text) for d in desires] == [
            (desires[0].id, "relationship", "active", "Хочу дружить"),
        ]
    finally:
        engine.dispose()


# ---------- 2. flag OFF disables wish mutations ----------

def test_flag_off_accept_and_defer_reject_without_writes(wish_env):
    env = wish_env
    Wish = _wish_model()
    with env.factory() as session:
        row = Wish(
            world_id=env.world_id,
            character_id=env.character_id,
            status="proposed",
            source_text="Хочу есть",
            action_type="EAT",
            params={},
            reason="Голод высокий",
            dedup_key="hunger",
            context_revision=1,
            authority_epoch=1,
            created_game=100,
            valid_until_game=160,
            updated_at=100,
        )
        session.add(row)
        session.commit()
        wish_id = row.id

    wishes = _service()
    for operation in (wishes.accept_wish, wishes.defer_wish):
        with env.factory() as session:
            with pytest.raises(PresenceError) as caught:
                with serialized(session):
                    character = session.get(Character, env.character_id)
                    operation(
                        session, env.world_id, character, wish_id, 100,
                        env.settings_off,
                        authority_epoch=1,
                        session_generation=env.owner_generation,
                        idempotency_key=f"off-{operation.__name__}",
                        now_utc=env.clock.utc,
                    )
            assert caught.value.code == lease_module.PRESENCE_UNAVAILABLE

    row = _wish_row(env, wish_id)
    assert row.status == "proposed"
    assert row.task_id is None
    assert _task_count(env) == 0
    assert _receipt_count(env) == 0

    # The HTTP surface is absent (or rejects) while the flag is off.
    app = create_app(env.settings_off, env.factory)
    client = auth_client(app, env.settings_off, env.owner)
    for suffix in ("accept", "defer"):
        response = client.post(
            f"/characters/{env.character_id}/wishes/{wish_id}/{suffix}",
            json={"authority_epoch": 1, "idempotency_key": f"http-{suffix}"},
        )
        assert response.status_code in (404, 405, 409, 422), (
            suffix, response.status_code, response.text,
        )
    assert _wish_count(env) == 1
    assert _task_count(env) == 0
    assert _receipt_count(env) == 0


# ---------- 3. propose: joined owner, dedup key, game boundaries ----------

def test_flag_on_joined_owner_proposes_with_dedup_and_game_boundaries(wish_env):
    env = wish_env
    epoch = _join(env)
    wish_id = _propose(env, game=100, epoch=epoch)

    row = _wish_row(env, wish_id)
    assert row.status == "proposed"
    assert row.dedup_key == "hunger"
    assert row.created_game == 100
    assert row.valid_until_game == 100 + TTL_GAME_MINUTES
    assert row.authority_epoch == epoch
    assert row.context_revision == 1
    assert row.task_id is None

    # Same semantic dedup key while the first proposal is live: one row.
    assert _propose(env, game=105, epoch=epoch) in (None, wish_id)
    assert _wish_count(env) == 1

    # A proposal is not execution: no task, no authority stamp, no
    # completion/failure event.
    assert _task_count(env) == 0
    assert _event_types(env) & {"TASK_COMPLETED", "TASK_FAILED"} == set()
    with env.factory() as session:
        from app.db.models import CharacterTaskAuthority
        assert session.query(CharacterTaskAuthority).count() == 0


# ---------- 4. exactly-once acceptance ----------

def test_accept_same_key_replay_returns_same_outcome_single_task_single_receipt(wish_env):
    env = wish_env
    with env.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"

    epoch = _join(env)
    wish_id = _propose(env, game=100, epoch=epoch)
    first = _accept(env, wish_id, key="accept-1", epoch=epoch, game=100)
    # Second call runs on a NEW session/connection -- a real WAL replay.
    second = _accept(env, wish_id, key="accept-1", epoch=epoch, game=101)

    assert first["task_id"] is not None
    assert second["task_id"] == first["task_id"]
    assert second["status"] == first["status"]
    assert _task_count(env) == 1
    assert _receipt_count(env) == 1


def test_accept_different_keys_create_one_task(wish_env):
    env = wish_env
    epoch = _join(env)
    wish_id = _propose(env, game=100, epoch=epoch)
    first = _accept(env, wish_id, key="accept-1", epoch=epoch, game=100)
    second = _accept(env, wish_id, key="accept-2", epoch=epoch, game=101)

    assert first["task_id"] is not None
    assert second["task_id"] == first["task_id"]
    assert _task_count(env) == 1
    assert _wish_row(env, wish_id).task_id == first["task_id"]


def test_accept_vs_defer_race_has_one_effect(wish_env):
    env = wish_env
    epoch = _join(env)
    wish_id = _propose(env, game=100, epoch=epoch)

    locked = threading.Event()
    defer_started = threading.Event()
    results = {}

    def do_accept():
        try:
            wishes = _service()
            with env.factory() as session:
                with serialized(session):
                    locked.set()
                    assert defer_started.wait(timeout=10)
                    character = session.get(Character, env.character_id)
                    results["accept"] = wishes.accept_wish(
                        session, env.world_id, character, wish_id, 100,
                        env.settings,
                        authority_epoch=epoch,
                        session_generation=env.owner_generation,
                        idempotency_key="race-accept",
                        now_utc=env.clock.utc,
                    )
                session.commit()
        except BaseException as exc:  # noqa: BLE001 - reported below
            results["accept_error"] = repr(exc)

    def do_defer():
        try:
            defer_started.set()
            wishes = _service()
            with env.factory() as session:
                with serialized(session):  # blocks until accept commits
                    character = session.get(Character, env.character_id)
                    results["defer"] = wishes.defer_wish(
                        session, env.world_id, character, wish_id, 100,
                        env.settings,
                        authority_epoch=epoch,
                        session_generation=env.owner_generation,
                        idempotency_key="race-defer",
                        now_utc=env.clock.utc,
                    )
                session.commit()
        except PresenceError as exc:
            results["defer_error"] = exc.code
        except BaseException as exc:  # noqa: BLE001 - reported below
            results["defer_error"] = repr(exc)

    accept_thread = threading.Thread(target=do_accept)
    accept_thread.start()
    assert locked.wait(timeout=10)
    defer_thread = threading.Thread(target=do_defer)
    defer_thread.start()
    accept_thread.join(timeout=20)
    defer_thread.join(timeout=20)
    assert not accept_thread.is_alive()
    assert not defer_thread.is_alive()
    assert "accept_error" not in results, results
    assert "defer_error" not in results or results["defer_error"] in {
        "PRESENCE_STALE", "COMMAND_CONFLICT", "WISH_ALREADY_RESOLVED",
    }, results

    row = _wish_row(env, wish_id)
    assert row.status == "accepted"
    assert row.deferred_until_game is None
    assert _task_count(env) == 1


def test_rollback_after_accept_leaves_no_wish_task_receipt(wish_env):
    env = wish_env
    epoch = _join(env)
    wish_id = _propose(env, game=100, epoch=epoch)

    wishes = _service()
    with env.factory() as session:
        with serialized(session):
            character = session.get(Character, env.character_id)
            wishes.accept_wish(
                session, env.world_id, character, wish_id, 100, env.settings,
                authority_epoch=epoch,
                session_generation=env.owner_generation,
                idempotency_key="rollback-1",
                now_utc=env.clock.utc,
            )
        session.rollback()

    row = _wish_row(env, wish_id)
    assert row.status == "proposed"
    assert row.task_id is None
    assert _task_count(env) == 0
    assert _receipt_count(env) == 0


# ---------- 5. status derivation ----------

def test_status_derivation_accept_activate_complete(wish_env):
    env = wish_env
    epoch = _join(env)
    wish_id = _propose(env, action_type="IDLE", game=100, epoch=epoch)
    outcome = _accept(env, wish_id, key="derive-1", epoch=epoch, game=100)
    task_id = outcome["task_id"]

    row = _wish_row(env, wish_id)
    assert row.status == "accepted"  # NOT running: the task has not started
    with env.factory() as session:
        assert session.get(CharacterTask, task_id).status == "planned"

    with env.factory() as session:
        character = session.get(Character, env.character_id)
        task = activate(
            session, character, 100, env.settings,
            authority_epoch=epoch,
            session_generation=env.owner_generation,
            now_utc=env.clock.utc,
        )
        session.commit()
    assert task.id == task_id
    assert _wish_row(env, wish_id).status == "running"

    with env.factory() as session:
        character = session.get(Character, env.character_id)
        task = session.get(CharacterTask, task_id)
        complete_task(session, env.world_id, character, task, 120, env.settings)
        session.commit()
    assert _wish_row(env, wish_id).status == "completed"


def test_status_derivation_failure_is_terminal(wish_env):
    env = wish_env
    epoch = _join(env)
    wish_id, task_id = _accept_idle_and_activate(env, epoch=epoch)

    with env.factory() as session:
        character = session.get(Character, env.character_id)
        task = session.get(CharacterTask, task_id)
        fail_task(session, env.world_id, character, task, 130, "blocked")
        session.commit()

    row = _wish_row(env, wish_id)
    assert row.status == "failed"
    assert row.status in TERMINAL


def test_admin_cancel_before_activation_is_terminal(wish_env):
    env = wish_env
    epoch = _join(env)
    wish_id = _propose(env, action_type="IDLE", game=100, epoch=epoch)
    outcome = _accept(env, wish_id, key="admin-1", epoch=epoch, game=100)

    app = create_app(env.settings, env.factory)
    client = auth_client(app, env.settings, env.admin)
    response = client.post(f"/admin/tasks/{outcome['task_id']}/cancel")
    assert response.status_code == 200, response.text

    row = _wish_row(env, wish_id)
    assert row.status == "cancelled"
    assert row.status in TERMINAL
    with env.factory() as session:
        assert session.get(CharacterTask, outcome["task_id"]).status == "cancelled"


def test_death_preserves_failed_outcome(wish_env):
    env = wish_env
    epoch = _join(env)
    wish_id, task_id = _accept_idle_and_activate(env, epoch=epoch)
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        task = session.get(CharacterTask, task_id)
        fail_task(session, env.world_id, character, task, 130, "blocked")
        session.commit()
    assert _wish_row(env, wish_id).status == "failed"

    with env.factory() as session:
        character = session.get(Character, env.character_id)
        handle_death(session, env.world_id, 140, character, "test", env.settings)
        session.commit()

    assert _wish_row(env, wish_id).status == "failed"


# ---------- 6. M02/M03: explicit command, revalidation, no penalty ----------

def test_m02_nothing_starts_without_player_command(wish_env):
    env = wish_env
    epoch = _join(env)
    wish_id = _propose(env, game=100, epoch=epoch)
    assert _task_count(env) == 0

    # A system activation pass has nothing to start: the wish is a proposal,
    # not a queued task.
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        started = activate(session, character, 100, env.settings)
        session.commit()
    assert started is None
    assert _wish_row(env, wish_id).status == "proposed"
    assert _task_count(env) == 0


def test_m03_defer_cooldown_and_no_penalty(wish_env):
    env = wish_env
    epoch = _join(env)
    wish_id = _propose(env, game=100, epoch=epoch)
    needs_before = _needs_snapshot(env)

    _defer(env, wish_id, key="defer-1", epoch=epoch, game=100)
    row = _wish_row(env, wish_id)
    assert row.status == "deferred"
    assert row.deferred_until_game == 100 + DEFER_COOLDOWN_GAME_MINUTES
    assert _task_count(env) == 0
    assert _needs_snapshot(env) == needs_before  # no penalty

    # Replay of the same command at a later minute does not extend the
    # cooldown or produce a second effect.
    _defer(env, wish_id, key="defer-1", epoch=epoch, game=110)
    assert _wish_row(env, wish_id).deferred_until_game == 130

    # Same dedup key inside the cooldown: no new proposal.
    assert _propose(env, game=110, epoch=epoch) in (None, wish_id)
    assert _wish_count(env) == 1


def test_m03_expiry_and_post_ttl_accept_is_a_single_noop(wish_env):
    env = wish_env
    epoch = _join(env)
    wish_id = _propose(env, game=100, epoch=epoch)  # valid until 160
    needs_before = _needs_snapshot(env)

    _expire(env, wish_id, game=159)
    assert _wish_row(env, wish_id).status == "proposed"

    _expire(env, wish_id, game=160)  # inclusive TTL boundary
    assert _wish_row(env, wish_id).status == "expired"

    outcome = _accept_lenient(env, wish_id, key="late-1", epoch=epoch, game=161)
    assert outcome.get("task_id") is None
    row = _wish_row(env, wish_id)
    assert row.status == "expired"
    assert _task_count(env) == 0
    assert _needs_snapshot(env) == needs_before


# ---------- 7. peer MAJOR regressions (W2-A/W2-B) ----------

def test_account_deletion_is_fk_safe_with_wishes(wish_env):
    """Account deletion must remove character_wishes before their parents.

    Peer MAJOR (W2-A/B): ``_delete_user_cascade`` omitted ``CharacterWish``.
    With PRAGMA foreign_keys=ON, a user whose character had a wish -- above
    all a wish linked to a task -- hit a FK IntegrityError (500) on
    ``POST /auth/account/delete``.  The delete must succeed, drop every wish
    row of the doomed character, and keep the goals/desires/tasks cleanup.
    """
    env = wish_env
    with env.factory() as session:
        task = CharacterTask(
            character_id=env.character_id,
            priority=10,
            task_type="IDLE",
            status="planned",
            source="player",
            parameters='{"action":"idle"}',
            created_at=100,
        )
        session.add(task)
        session.flush()  # FK ordering: no ORM relationships by convention
        Wish = _wish_model()
        session.add_all([
            Wish(
                world_id=env.world_id,
                character_id=env.character_id,
                status="accepted",
                source_text="Хочу есть",
                action_type="EAT",
                params={},
                reason="Голод высокий",
                dedup_key="hunger",
                context_revision=1,
                authority_epoch=1,
                created_game=100,
                valid_until_game=160,
                task_id=task.id,
                updated_at=100,
            ),
            Wish(
                world_id=env.world_id,
                character_id=env.character_id,
                status="proposed",
                source_text="Хочу дружить",
                action_type="SOCIALIZE",
                params={},
                reason="Социальная потребность",
                dedup_key="social",
                context_revision=1,
                authority_epoch=1,
                created_game=100,
                valid_until_game=160,
                updated_at=100,
            ),
        ])
        session.add(CharacterGoal(
            world_id=env.world_id,
            character_id=env.character_id,
            goal_type="travel_to",
            params={"location_id": 1},
            status="queued",
            source_text="Иди к острову",
            created_at=5,
            updated_at=5,
        ))
        session.add(CharacterDesire(
            world_id=env.world_id,
            character_id=env.character_id,
            source_text="Хочу дружить",
            catalog_key="relationship",
            status="active",
            interpretation={"catalog_key": "relationship"},
            created_at=6,
            updated_at=6,
        ))
        session.commit()

    app = create_app(env.settings, env.factory)
    client = TestClient(app, raise_server_exceptions=False)
    client.cookies.set(
        env.settings.api.cookie_name,
        session_cookie(env.settings, env.owner),
    )
    try:
        response = client.post(
            "/auth/account/delete", json={"confirm": "wish-owner"},
        )
    finally:
        client.close()

    assert response.status_code == 200, response.text
    with env.factory() as session:
        assert session.get(User, env.owner_id) is None
        assert session.query(_wish_model()).count() == 0
        assert session.query(CharacterTask).filter_by(
            character_id=env.character_id,
        ).count() == 0
        assert session.query(CharacterGoal).filter_by(
            character_id=env.character_id,
        ).count() == 0
        assert session.query(CharacterDesire).filter_by(
            character_id=env.character_id,
        ).count() == 0


def test_accept_rejects_stale_context_revision(wish_env):
    """M03 stale accept: the stored context revision must be revalidated.

    Peer MAJOR (W2-B): ``accept_wish`` ignores ``wish.context_revision``.
    No live context-revision source exists in the runtime yet (the value is
    written by propose and read by nothing), so this pins the
    command-supplied contract: ``accept_wish`` carries the caller's live
    ``context_revision`` and must refuse when it differs from the revision
    stored on the wish.  The refusal creates no task and never accepts the
    wish; a matching revision on a fresh wish still accepts exactly once.
    """
    env = wish_env
    epoch = _join(env)
    wish_id = _propose(env, game=100, epoch=epoch, context_revision=1)

    refused = False
    try:
        outcome = _accept(
            env, wish_id, key="stale-context", epoch=epoch, game=100,
            context_revision=2,
        )
    except PresenceError:
        refused = True
    else:
        refused = (
            outcome["task_id"] is None
            and outcome["status"] in {
                "proposed", "superseded", "unavailable", "expired",
            }
        )
    assert refused, "accept ignored the caller's live context revision"

    row = _wish_row(env, wish_id)
    assert row.status not in {"accepted", "running"}
    assert row.task_id is None
    assert _task_count(env) == 0

    fresh_id = _propose(
        env, key="social", action_type="IDLE", game=100, epoch=epoch,
        context_revision=1,
    )
    outcome = _accept(
        env, fresh_id, key="fresh-context", epoch=epoch, game=100,
        context_revision=1,
    )
    assert outcome["task_id"] is not None
    assert _wish_row(env, fresh_id).status == "accepted"


def test_no_execution_after_leave(wish_env, monkeypatch):
    """M02-D1: leave must not activate a player-sourced wish task.

    Peer MAJOR (W2-B): after the last tab leaves (POST /presence/leave,
    PRESENT -> ABSENT) the next tick still activated the accepted wish's
    planned ``player`` task through the unfiltered ``activate`` query.  The
    wish stays ``accepted`` and its task stays ``planned``; only offline
    planning may pick new work.
    """
    env = wish_env
    epoch = _join(env)
    # Pin the AI decision so the tick cannot add unrelated churn: a long
    # SLEEP with no move is never preempted and never completes in-window.
    monkeypatch.setattr(
        "app.actions.lifecycle.choose_action",
        lambda *args, **kwargs: ("SLEEP", {}, None),
    )
    # A completed prior task dates the next activation at `now` (100), so a
    # wrongly activated wish task is observed ACTIVE, not already completed.
    with env.factory() as session:
        session.add(CharacterTask(
            character_id=env.character_id,
            priority=10,
            task_type="IDLE",
            status="completed",
            source="need",
            parameters='{"action":"idle"}',
            created_at=0,
            started_at=0,
            ends_at=100,
        ))
        session.commit()

    wish_id = _propose(env, action_type="EAT", game=100, epoch=epoch)
    outcome = _accept(env, wish_id, key="leave-1", epoch=epoch, game=100)
    task_id = outcome["task_id"]
    assert task_id is not None

    # The ticker publishes the runtime generation; the leave route needs it.
    with env.factory() as session:
        session.merge(PresenceRuntimeState(
            id=1, generation="runtime-1", published_at=0.0,
        ))
        session.commit()

    app = create_app(env.settings, env.factory)
    client = auth_client(app, env.settings, env.owner)
    try:
        response = client.post("/presence/leave", json={
            "character_id": env.character_id,
            "client_instance_id": "tab-a",
            "authority_epoch": epoch,
        })
    finally:
        client.close()
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "ABSENT"

    # Next tick: no live lease, so the owner's unstarted wish work is fenced.
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        _advance_character(session, env.world_id, character, 100, env.settings)
        session.commit()

    with env.factory() as session:
        task = session.get(CharacterTask, task_id)
        wish = session.get(_wish_model(), wish_id)
    assert task.status == "planned"
    assert wish.status == "accepted"
    assert wish.task_id == task_id
