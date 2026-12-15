"""#401 W2-C -- one pure Tier-0 candidate ranker for offline decisions and
online proposals/warnings (M01/M04).

RED acceptance: this module pins the expected production shape and is expected
to fail until W2-C lands.  No ``skip``/``xfail``: every test either passes
against the implemented contract or fails loudly.

Pinned contract
===============

Ranker (W2-C) -- ``app.actions.ranker``
---------------------------------------
``RANKER_WEIGHTS_VERSION: int``
    Version of the scoring weights; recorded on every candidate.

``@dataclass RankedCandidate`` with fields:
    ``action_type: str``, ``params: dict``, ``score: float``,
    ``reason: str`` (verifiable facts, never hidden thoughts of others),
    ``needs_move_location_id: int | None``, ``critical: bool``
    (True iff the candidate answers a need below its configured
    ``needs.critical_thresholds`` value), ``dedup_key: str`` (semantic
    identity, stable across calls), ``weights_version: int``.

``rank_candidates(session, world_id, character, timestamp, settings)``
    -> ``list[RankedCandidate]``
    * Hard feasibility comes from the existing registry validators; MOVE is
      never a candidate (it stays a precondition).
    * Pure: reads persisted facts through the session, never writes/commits,
      never calls the LLM, and never uses RNG, the wall clock, the network or
      ``uuid4``.  The list is explicitly ordered (score desc, then registry
      order), so it cannot depend on implicit query row order.
    * Offline: a critical need dominates the ranking even when another
      candidate has a higher raw need score.
    * The SAME function feeds the offline decision point and online
      warning/proposal generation; with ``world.presence_authority_enabled``
      ON ``app.actions.utility.choose_action`` is the thin adapter over its
      top candidate.  The ranker itself never enqueues or mutates.

Lifecycle integration
---------------------
* Offline (ABSENT) tick: the survival action is executed through the
  deterministic ranker fallback; no synchronous LLM inference happens in the
  tick (``llm.enabled`` default False).
* Online (live PRESENT lease): the ranker marks the critical candidate, but
  the tick enqueues nothing and cancels no active work.
* After the last leave, the next tick decides again through the SAME ranker;
  an accepted wish's planned task is never activated while ABSENT.

All fixtures are real file-backed WAL SQLite databases built with
``create_engine_factory``; nothing mocks the ranker's inputs away.
"""

from __future__ import annotations

import os
import random
import socket
import time
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from app.actions.lifecycle import _advance_character
from app.actions.utility import choose_action
from app.actions.wishes import accept_wish, propose_wish
from app.db.models import (
    Character,
    CharacterNeeds,
    CharacterPersonality,
    CharacterTask,
    CharacterWish,
    Location,
    User,
    bootstrap,
    create_engine_factory,
)
from app.presence import lease as lease_module
from app.presence.lease import join, leave, serialized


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


# ---------- lazy contract seam (RED: the module does not exist yet) ----------

def _ranker():
    from app.actions import ranker

    return ranker


def _rank(env, character_id, *, timestamp=100):
    ranker = _ranker()

    with env.factory() as session:
        character = session.get(Character, character_id)
        return ranker.rank_candidates(
            session, env.world_id, character, timestamp, env.settings,
        )


# ---------- purity pins ----------

@contextmanager
def _forbidden_sources(monkeypatch):
    """Fail the ranker if it touches RNG, the wall clock, network or uuid4."""

    def _boom(*args, **kwargs):
        raise AssertionError(
            "Tier-0 ranker used an ambient source (RNG/clock/network/uuid)"
        )

    targets = (
        (random, "random"), (random, "randint"), (random, "choice"),
        (random, "uniform"), (random, "shuffle"), (random, "sample"),
        (time, "time"), (time, "monotonic"), (time, "perf_counter"),
        (socket, "socket"), (socket, "create_connection"),
        (uuid, "uuid4"), (os, "urandom"),
    )
    for module, name in targets:
        if hasattr(module, name):
            monkeypatch.setattr(module, name, _boom)
    yield


# ---------- world fixture ----------

def _settings(default_settings, tmp_path):
    return default_settings.model_copy(update={
        "world": default_settings.world.model_copy(update={
            "presence_authority_enabled": True,
            "live_tick_enabled": False,
        }),
        "persistence": default_settings.persistence.model_copy(update={
            "db_path": str(tmp_path / "ranker.db"),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
        "social": default_settings.social.model_copy(update={"enabled": True}),
        "utility": default_settings.utility.model_copy(update={
            "weights": default_settings.utility.weights.model_copy(update={
                "energy": 0.5, "social": 0.5,
            }),
        }),
        "llm": default_settings.llm.model_copy(update={"enabled": False}),
    })


def _needs(character_id, *, energy, social, hunger=100.0, thirst=100.0):
    return CharacterNeeds(
        character_id=character_id,
        hunger=hunger, thirst=thirst, energy=energy, hygiene=50.0,
        comfort=50.0, social=social, safety=50.0, entertainment=50.0,
        privacy=50.0, updated_at=0,
    )


def _personality(character_id, *, axes, interests):
    return CharacterPersonality(
        character_id=character_id,
        schema_version=1,
        sociability=axes["sociability"],
        openness=axes["openness"],
        organization=axes["organization"],
        ambition=axes["ambition"],
        interests=list(interests),
        source="custom",
        source_preset_id=None,
        model_version=1,
        rules_version=1,
        revision=1,
        created_at=0,
        updated_at=0,
    )


@pytest.fixture
def rank_env(tmp_path, default_settings, monkeypatch):
    """File-backed WAL world with paired personalities and owned characters."""
    settings = _settings(default_settings, tmp_path)
    settings_off = settings.model_copy(update={
        "world": settings.world.model_copy(update={
            "presence_authority_enabled": False,
        }),
    })
    engine = create_engine_factory(settings)
    bootstrap(engine, settings, seed=42)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    clock = _Clock()
    monkeypatch.setattr(lease_module, "_DEFAULT_CLOCK", clock)
    world_id = settings.world.world_id

    with factory() as session:
        session.add(Location(
            id=1, world_id=world_id, type="house", name="Rank home",
            capacity=10, access_level="public",
        ))
        owner = User(
            username="rank-owner",
            email="rank-owner@example.test",
            created_at=0,
            session_generation="rank-gen",
        )
        session.add(owner)
        session.flush()

        def _character(cid, user_id=None):
            return Character(
                id=cid, world_id=world_id,
                type="player" if user_id is not None else "npc",
                first_name="Rank", last_name=cid, birth_date="1990-01-01",
                age=30, sex="F", alive=True, location_id=1,
                home_location_id=1, user_id=user_id,
                control_mode="AUTONOMOUS", created_at=0, updated_at=0,
            )

        # Twin ids are inserted in reverse id order on purpose: identical
        # facts must rank identically whatever the query returns.
        session.add_all([
            _character("rank-twin-z"), _character("rank-twin-a"),
            _character("rank-socialite"), _character("rank-homebody"),
            _character("rank-starving"), _character("rank-owned", owner.id),
            _character("rank-leaver", owner.id),
        ])
        session.add_all([
            _needs("rank-socialite", energy=40.0, social=39.0),
            _needs("rank-homebody", energy=40.0, social=39.0),
            _needs("rank-twin-z", energy=40.0, social=100.0),
            _needs("rank-twin-a", energy=40.0, social=100.0),
            # energy is critical (<10) while SOCIALIZE has the higher raw
            # need term (0.5*100+0.3 > 0.5*91+1): survival must still win.
            _needs("rank-starving", energy=9.0, social=0.0),
            _needs("rank-owned", energy=5.0, social=100.0),
            _needs("rank-leaver", energy=5.0, social=100.0,
                   hunger=50.0, thirst=50.0),
        ])
        session.add_all([
            _personality(
                "rank-socialite",
                axes={"sociability": 95, "openness": 90,
                      "organization": 30, "ambition": 50},
                interests=["communication"],
            ),
            _personality(
                "rank-homebody",
                axes={"sociability": 5, "openness": 20,
                      "organization": 70, "ambition": 20},
                interests=["home"],
            ),
        ])
        session.commit()
        owner_id = owner.id

    env = SimpleNamespace(
        settings=settings,
        settings_off=settings_off,
        engine=engine,
        factory=factory,
        clock=clock,
        world_id=world_id,
        owner_id=owner_id,
    )
    try:
        yield env
    finally:
        engine.dispose()


def _tick(env, character_id, now):
    with env.factory() as session:
        character = session.get(Character, character_id)
        _advance_character(session, env.world_id, character, now, env.settings)
        session.commit()


def _tasks(env, character_id):
    with env.factory() as session:
        return (
            session.query(CharacterTask)
            .filter_by(character_id=character_id)
            .order_by(CharacterTask.id)
            .all()
        )


# ---------- 1. pure, versioned, deterministic ranker (M01) ----------

def test_ranker_is_versioned_pure_and_deterministic(rank_env, monkeypatch):
    env = rank_env
    with env.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
    with _forbidden_sources(monkeypatch):
        first = _rank(env, "rank-socialite")
        second = _rank(env, "rank-socialite")

    assert first, "ranker returned no feasible candidates"
    assert first == second, "same facts must produce the same ranked list"

    ranker = _ranker()
    version = ranker.RANKER_WEIGHTS_VERSION
    assert isinstance(version, int) and version >= 1
    for candidate in first:
        assert candidate.weights_version == version
        assert candidate.action_type != "MOVE"
        assert candidate.reason
        assert candidate.dedup_key
    actions = [c.action_type for c in first]
    assert len(actions) == len(set(actions)), "duplicate action candidates"
    keys = [c.dedup_key for c in first]
    assert len(keys) == len(set(keys)), "dedup keys are not unique"
    scores = [c.score for c in first]
    assert scores == sorted(scores, reverse=True), "not explicitly ordered"

    # Identical facts, ids inserted in reverse order -> identical ranking.
    def _shape(character_id):
        return [
            (c.action_type, c.params, c.score, c.critical)
            for c in _rank(env, character_id)
        ]

    assert _shape("rank-twin-a") == _shape("rank-twin-z"), (
        "ranking depends on implicit query row order"
    )


# ---------- 2. two personalities diverge reproducibly (M01) ----------

def test_two_personalities_make_different_offline_choices(rank_env):
    env = rank_env
    socialite = _rank(env, "rank-socialite")
    homebody = _rank(env, "rank-homebody")

    assert socialite[0].action_type == "SOCIALIZE", (
        [c.action_type for c in socialite]
    )
    assert homebody[0].action_type == "SLEEP", (
        [c.action_type for c in homebody]
    )
    assert socialite != homebody, "personalities produced identical rankings"

    # With the flag ON the offline decision point IS this ranker.
    with env.factory() as session:
        for character_id, ranked in (
            ("rank-socialite", socialite), ("rank-homebody", homebody),
        ):
            character = session.get(Character, character_id)
            choice = choose_action(
                session, env.world_id, character, 100, env.settings,
            )
            assert choice == (
                ranked[0].action_type,
                ranked[0].params,
                ranked[0].needs_move_location_id,
            )

    # The difference is a real offline decision, not just proposal text.
    _tick(env, "rank-socialite", 0)
    _tick(env, "rank-homebody", 0)
    socialite_task = [t for t in _tasks(env, "rank-socialite") if t.status == "active"]
    homebody_task = [t for t in _tasks(env, "rank-homebody") if t.status == "active"]
    assert [t.task_type for t in socialite_task] == ["SOCIALIZE"]
    assert [t.task_type for t in homebody_task] == ["SLEEP"]
    assert socialite_task[0].task_type != homebody_task[0].task_type

    # Reproducible: the same facts rank the same way again.
    assert _rank(env, "rank-socialite") == socialite
    assert _rank(env, "rank-homebody") == homebody


# ---------- 3. survival first offline (M04) ----------

def test_offline_critical_need_outranks_higher_scored_candidate(rank_env):
    env = rank_env
    ranked = _rank(env, "rank-starving")
    assert ranked[0].action_type == "SLEEP", [c.action_type for c in ranked]
    assert ranked[0].critical is True

    _tick(env, "rank-starving", 0)
    tasks = _tasks(env, "rank-starving")
    assert [t.task_type for t in tasks] == ["SLEEP"]
    assert tasks[0].source == "need"


def test_offline_survival_tick_runs_with_llm_disabled(rank_env, monkeypatch):
    env = rank_env
    assert env.settings.llm.enabled is False

    def _no_inference(*args, **kwargs):
        raise AssertionError("offline tick performed synchronous LLM inference")

    from app.ai import transports
    monkeypatch.setattr(transports, "build_transport", _no_inference)

    _tick(env, "rank-starving", 0)
    tasks = _tasks(env, "rank-starving")
    assert [t.task_type for t in tasks] == ["SLEEP"], (
        "deterministic Tier-0 fallback did not choose the survival action"
    )


# ---------- 4. online warning without takeover (M04) ----------

def test_online_present_character_warns_without_takeover(rank_env):
    env = rank_env
    with env.factory() as session:
        session.add(CharacterTask(
            character_id="rank-owned", priority=0, task_type="WORK",
            status="active", source="need", parameters="{}",
            created_at=0, started_at=0, ends_at=500,
        ))
        session.commit()

    with env.factory() as session:
        with serialized(session):
            join(
                session, world_id=env.world_id,
                character_id="rank-owned", owner_id=env.owner_id,
                session_generation="rank-gen", client_instance_id="tab-a",
                runtime_generation="runtime-1", game_timestamp=100,
                event_cursor=10, clock=env.clock,
            )
        session.commit()

    before = _tasks(env, "rank-owned")
    assert [(t.task_type, t.status) for t in before] == [("WORK", "active")]

    # The ranker emits a critical warning candidate, repeatedly and without
    # spamming duplicate proposals.
    ranked = _rank(env, "rank-owned")
    assert ranked[0].action_type == "SLEEP"
    assert ranked[0].critical is True
    assert _rank(env, "rank-owned") == ranked
    critical = [c for c in ranked if c.critical]
    assert critical and len({c.dedup_key for c in critical}) == len(critical)

    # The online tick takes nothing over: no enqueue, no cancellation.
    _tick(env, "rank-owned", 100)
    after = _tasks(env, "rank-owned")
    assert [(t.id, t.task_type, t.status, t.ends_at) for t in after] == [
        (t.id, t.task_type, t.status, t.ends_at) for t in before
    ]
    with env.factory() as session:
        running_wishes = (
            session.query(CharacterWish)
            .filter_by(character_id="rank-owned")
            .filter(CharacterWish.task_id.isnot(None))
            .count()
        )
    assert running_wishes == 0


# ---------- 5. departure: same ranker, no old-wish execution ----------

def test_after_leave_next_tick_uses_ranker_and_old_wish_is_not_executed(rank_env):
    env = rank_env
    with env.factory() as session:
        with serialized(session):
            state = join(
                session, world_id=env.world_id,
                character_id="rank-leaver", owner_id=env.owner_id,
                session_generation="rank-gen", client_instance_id="tab-a",
                runtime_generation="runtime-1", game_timestamp=100,
                event_cursor=10, clock=env.clock,
            )
        session.commit()
    epoch = state["epoch"]

    with env.factory() as session:
        with serialized(session):
            character = session.get(Character, "rank-leaver")
            wish = propose_wish(
                session, env.world_id, character, action_type="EAT",
                params={}, source_text="Хочу есть", reason="Голод",
                dedup_key="hunger", context_revision=1,
                authority_epoch=epoch, session_generation="rank-gen",
                game_timestamp=100, settings=env.settings,
            )
        session.commit()
        wish_id = wish.id
    with env.factory() as session:
        with serialized(session):
            character = session.get(Character, "rank-leaver")
            outcome = accept_wish(
                session, env.world_id, character, wish_id, 100, env.settings,
                authority_epoch=epoch, session_generation="rank-gen",
                idempotency_key="leave-accept", now_utc=env.clock.utc,
            )
        session.commit()
    wish_task_id = outcome["task_id"]
    assert wish_task_id is not None

    with env.factory() as session:
        with serialized(session):
            leave(
                session, character_id="rank-leaver", owner_id=env.owner_id,
                session_generation="rank-gen", client_instance_id="tab-a",
                runtime_generation="runtime-1", game_timestamp=100,
                event_cursor=20, clock=env.clock,
            )
        session.commit()

    # The next offline tick decides again through the SAME ranker.
    expected = _rank(env, "rank-leaver")[0].action_type
    _tick(env, "rank-leaver", 100)

    tasks = _tasks(env, "rank-leaver")
    wish_task = next(t for t in tasks if t.id == wish_task_id)
    assert wish_task.status == "planned", "old accepted wish was executed"
    with env.factory() as session:
        wish_row = session.get(CharacterWish, wish_id)
    assert wish_row.status == "accepted"
    assert wish_row.task_id == wish_task_id

    new_tasks = [t for t in tasks if t.id != wish_task_id]
    assert len(new_tasks) == 1, "expected exactly one new decision task"
    assert new_tasks[0].task_type == expected == "SLEEP"
    assert new_tasks[0].source == "need"


# ---------- 6. flag OFF keeps the legacy chooser ----------

def test_flag_off_chooser_keeps_legacy_pinned_choice(rank_env, monkeypatch):
    env = rank_env
    with _forbidden_sources(monkeypatch):
        with env.factory() as session:
            character = session.get(Character, "rank-homebody")
            choice = choose_action(
                session, env.world_id, character, 100, env.settings_off,
            )
    assert choice == ("SLEEP", {}, None)
