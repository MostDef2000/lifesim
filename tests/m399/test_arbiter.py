"""#399 PR3 step 3 — serialized arbiter authority (RED acceptance).

Contract this module pins (expected production shape, flag-gated):

* ``enqueue_task`` and ``activate`` accept the caller's current authority as
  keyword-only ``authority_epoch``, ``session_generation``,
  ``idempotency_key`` (enqueue only) and ``now_utc``.  With
  ``world.presence_authority_enabled`` ON those calls validate the live
  ``PRESENT`` lease under ``BEGIN IMMEDIATE`` before mutating; a missing,
  stale-epoch or stale-session caller is rejected with
  ``presence.lease.PresenceError`` and writes nothing.
* A command carrying ``idempotency_key`` replays the recorded outcome for the
  same payload (one ``CharacterTask``), and rejects a different payload with
  ``COMMAND_CONFLICT`` / ``IDEMPOTENCY_CONFLICT`` without a second write.
* Accepted tasks carry a ``CharacterTaskAuthority`` fencing row.
* With the flag ON every listed direct writer (AI worker ``STARTED``, NPC-trip
  ``planned``, ``/build`` ``planned``) either routes through the arbiter and
  stamps authority or is rejected; no raw task may appear.
* IDLE preemption may replace an active IDLE only through an arbiter decision
  (replacement carries authority); active non-IDLE work is never cancelled.
* Flag OFF keeps legacy behaviour byte-for-byte: no authority required and no
  authority row written.

These tests intentionally fail against the pre-PR3-step-3 tree (no arbiter,
direct STARTED/planned writes) and are expected RED until the production gate
lands.  They use real file-backed SQLite, app/lifecycle paths and a
deterministic clock; nothing mocks away authority behaviour.
"""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from tests.helpers import auth_client

from app.actions import lifecycle
from app.actions.lifecycle import activate, enqueue_task
from app.ai.worker import _apply_decision
from app.api.app import create_app
from app.db.models import (
    Character,
    CharacterCommandReceipt,
    CharacterHealth,
    CharacterNeeds,
    CharacterTask,
    CharacterTaskAuthority,
    ExternalLocation,
    ExternalService,
    Location,
    User,
    bootstrap,
    create_engine_factory,
)
from app.external.npc_trips import run_npc_trip_phase
from app.presence import lease as lease_module
from app.presence.lease import (
    COMMAND_CONFLICT,
    PresenceError,
    join,
    serialized,
)

_IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
_AUTHORITY_ONLY = {COMMAND_CONFLICT, _IDEMPOTENCY_CONFLICT}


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


def _settings(default_settings, *, flag: bool):
    return default_settings.model_copy(update={
        "world": default_settings.world.model_copy(update={
            "presence_authority_enabled": flag,
            "live_tick_enabled": False,
        }),
        "external": default_settings.external.model_copy(update={
            "npc_utility": True,
        }),
    })


@pytest.fixture
def arbiter_env(tmp_path, default_settings, monkeypatch):
    settings = _settings(default_settings, flag=True).model_copy(update={
        "persistence": default_settings.persistence.model_copy(update={
            "db_path": str(tmp_path / "arbiter.db"),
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
            name="Arbiter island",
            capacity=100,
            access_level="public",
        ))
        owner = User(
            username="arbiter-owner",
            email="arbiter-owner@example.test",
            created_at=0,
            session_generation="owner-gen",
        )
        session.add(owner)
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
                id="owner-a", type="player", first_name="Owner", last_name="A",
                user_id=owner.id, control_mode="AUTONOMOUS", **common,
            ),
            Character(
                id="npc-a", type="npc", first_name="Npc", last_name="A",
                user_id=None, **common,
            ),
        ])
        session.add(CharacterNeeds(
            character_id="owner-a",
            hunger=50.0, thirst=50.0, energy=50.0, hygiene=50.0,
            comfort=50.0, social=50.0, safety=50.0, entertainment=50.0,
            privacy=50.0, updated_at=0,
        ))
        session.add(CharacterHealth(
            character_id="npc-a", health=20.0, body_temperature=36.6, stress=0.0,
        ))
        session.add(ExternalLocation(
            id=1, world_id=settings.world.world_id, name="Mainland clinic",
            ext_type="hospital",
        ))
        session.add(ExternalService(
            id=1, world_id=settings.world.world_id, external_location_id=1,
            service_type="treatment", price=10, heal_amount=50.0,
            duration_minutes=30, price_multiplier=1.0,
        ))
        session.commit()
        owner_id = owner.id

    env = SimpleNamespace(
        settings=settings,
        engine=engine,
        factory=factory,
        clock=clock,
        owner=owner,
        owner_id=owner_id,
        world_id=settings.world.world_id,
        character_id="owner-a",
        npc_id="npc-a",
    )
    try:
        yield env
    finally:
        engine.dispose()


def _join(env, *, clock=None, generation="owner-gen"):
    clock = clock or env.clock
    with env.factory() as session:
        with serialized(session):
            state = join(
                session,
                world_id=env.world_id,
                character_id=env.character_id,
                owner_id=env.owner_id,
                session_generation=generation,
                client_instance_id="tab-a",
                runtime_generation="runtime-1",
                game_timestamp=100,
                event_cursor=10,
                clock=clock,
            )
        session.commit()
    return state


def _authority(env, epoch, *, key="cmd-1", generation="owner-gen"):
    return {
        "authority_epoch": epoch,
        "session_generation": generation,
        "idempotency_key": key,
        "now_utc": env.clock.utc,
    }


def _enqueue(env, *, authority=True, epoch=1, key="cmd-1", generation="owner-gen",
             params=None, task_type="EAT", settings=None, timestamp=100):
    settings = settings or env.settings
    params = {} if params is None else params
    kwargs = _authority(env, epoch, key=key, generation=generation) if authority else {}
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        task = enqueue_task(
            session, env.world_id, character, task_type, "player", params,
            timestamp, settings, **kwargs,
        )
        session.commit()
        return None if task is None else task.id


def _enqueue_error(env, **overrides):
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        with pytest.raises(PresenceError) as caught:
            _enqueue_into(session, env, character, **overrides)
        session.rollback()
        return caught.value


def _enqueue_into(session, env, character, *, authority=True, epoch=1,
                  key="cmd-1", generation="owner-gen", params=None,
                  task_type="EAT", settings=None, timestamp=100):
    settings = settings or env.settings
    params = {} if params is None else params
    kwargs = _authority(env, epoch, key=key, generation=generation) if authority else {}
    return enqueue_task(
        session, env.world_id, character, task_type, "player", params,
        timestamp, settings, **kwargs,
    )


def _task_rows(env, character_id=None):
    with env.factory() as session:
        return (
            session.query(CharacterTask)
            .filter_by(character_id=character_id or env.character_id)
            .order_by(CharacterTask.id)
            .all()
        )


def _authority_for(env, task_id):
    with env.factory() as session:
        return session.get(CharacterTaskAuthority, task_id)


def _seed_planned(env, *, task_type="EAT"):
    with env.factory() as session:
        task = CharacterTask(
            character_id=env.character_id,
            priority=0,
            task_type=task_type,
            status="planned",
            source="player",
            parameters=json.dumps({}),
            created_at=0,
        )
        session.add(task)
        session.commit()
        return task.id


def _seed_active(env, *, task_type, started_at, ends_at):
    with env.factory() as session:
        task = CharacterTask(
            character_id=env.character_id,
            priority=0,
            task_type=task_type,
            status="active",
            source="need",
            parameters=json.dumps({}),
            created_at=started_at,
            started_at=started_at,
            ends_at=ends_at,
        )
        session.add(task)
        session.commit()
        return task.id


def _activate(env, task_id, *, epoch=1, generation="owner-gen", settings=None):
    settings = settings or env.settings
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        result = activate(
            session, character, 100, settings,
            authority_epoch=epoch, session_generation=generation,
            now_utc=env.clock.utc,
        )
        session.commit()
        return None if result is None else result.id


def _activate_error(env, task_id, *, epoch=1, generation="owner-gen"):
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        with pytest.raises(PresenceError):
            activate(
                session, character, 100, env.settings,
                authority_epoch=epoch, session_generation=generation,
                now_utc=env.clock.utc,
            )
        session.rollback()


# ---------------------------------------------------------------------------
# enqueue authority gate
# ---------------------------------------------------------------------------

def test_flag_on_enqueue_without_authority_is_rejected_without_mutation(arbiter_env):
    _join(arbiter_env)

    _enqueue_error(arbiter_env, authority=False)

    assert _task_rows(arbiter_env) == []


def test_flag_on_enqueue_with_stale_epoch_is_rejected_without_mutation(arbiter_env):
    state = _join(arbiter_env)

    _enqueue_error(arbiter_env, epoch=state["epoch"] + 1)

    assert _task_rows(arbiter_env) == []


def test_flag_on_enqueue_with_stale_session_is_rejected_without_mutation(arbiter_env):
    state = _join(arbiter_env)

    _enqueue_error(arbiter_env, epoch=state["epoch"], generation="stale-gen")

    assert _task_rows(arbiter_env) == []


def test_flag_on_enqueue_stamps_authority_on_accepted_task(arbiter_env):
    state = _join(arbiter_env)

    task_id = _enqueue(arbiter_env, epoch=state["epoch"])

    rows = _task_rows(arbiter_env)
    assert [row.id for row in rows] == [task_id]
    assert rows[0].status == "planned"
    authority = _authority_for(arbiter_env, task_id)
    assert authority is not None
    assert authority.authority_epoch == state["epoch"]


def test_flag_on_duplicate_key_and_payload_replays_one_task(arbiter_env):
    state = _join(arbiter_env)

    first = _enqueue(arbiter_env, epoch=state["epoch"], key="repeat")
    second = _enqueue(arbiter_env, epoch=state["epoch"], key="repeat")

    assert first == second
    assert len(_task_rows(arbiter_env)) == 1


def test_flag_on_duplicate_key_with_new_payload_conflicts_without_second_task(
    arbiter_env,
):
    state = _join(arbiter_env)
    _enqueue(arbiter_env, epoch=state["epoch"], key="clash", params={"object_id": 1})

    error = _enqueue_error(
        arbiter_env, epoch=state["epoch"], key="clash", params={"object_id": 2}
    )

    assert error.code in _AUTHORITY_ONLY
    assert len(_task_rows(arbiter_env)) == 1


# ---------------------------------------------------------------------------
# activate authority gate
# ---------------------------------------------------------------------------

def test_flag_on_activate_with_stale_epoch_is_rejected_without_mutation(arbiter_env):
    state = _join(arbiter_env)
    task_id = _seed_planned(arbiter_env)

    _activate_error(arbiter_env, task_id, epoch=state["epoch"] + 1)

    with arbiter_env.factory() as session:
        assert session.get(CharacterTask, task_id).status == "planned"


def test_flag_on_activate_with_current_epoch_activates_task(arbiter_env):
    state = _join(arbiter_env)
    task_id = _seed_planned(arbiter_env)

    activated = _activate(arbiter_env, task_id, epoch=state["epoch"])

    assert activated == task_id
    with arbiter_env.factory() as session:
        assert session.get(CharacterTask, task_id).status == "active"


# ---------------------------------------------------------------------------
# direct writer bypass closure
# ---------------------------------------------------------------------------

def test_flag_on_ai_worker_does_not_write_started_task(arbiter_env):
    # Pass the real flag-ON settings: the worker must hit its flag branch and
    # skip the legacy direct write, not silently fall back to
    # ``settings is None`` (which also fails closed and would mask a regression).
    assert arbiter_env.settings.world.presence_authority_enabled is True
    request = SimpleNamespace(
        id=1,
        character_id=arbiter_env.character_id,
        result={"decision": "socialize_with", "target_character_id": arbiter_env.npc_id},
        game_timestamp=100,
        processed_at=100,
    )
    # Control: the same request with the flag OFF is a real trigger and writes
    # the legacy STARTED task, so the flag-ON assertions below are non-vacuous.
    legacy = _settings(arbiter_env.settings, flag=False)
    with arbiter_env.factory() as session:
        assert _apply_decision(
            session, arbiter_env.world_id, request, legacy
        ) is True
        session.commit()
    assert [row.status for row in _task_rows(arbiter_env)] == ["STARTED"]
    with arbiter_env.factory() as session:
        session.query(CharacterTask).filter_by(
            character_id=arbiter_env.character_id
        ).delete()
        session.commit()

    with arbiter_env.factory() as session:
        applied = _apply_decision(
            session, arbiter_env.world_id, request, arbiter_env.settings
        )
        session.commit()

    assert applied is False
    rows = _task_rows(arbiter_env)
    assert not any(row.status == "STARTED" for row in rows), (
        "AI worker still writes the legacy direct STARTED task; it must route "
        "through the arbiter or be rejected"
    )
    # Flag ON: the ownerless worker has no authority, so it writes no task at
    # all (and therefore no unstamped one).
    assert rows == []


def test_flag_on_npc_trip_planned_task_is_arbiter_stamped(arbiter_env):
    # Prove the fixture actually triggers a trip: with the flag OFF the exact
    # same phase writes the legacy unstamped ``planned`` task.
    legacy = _settings(arbiter_env.settings, flag=False)
    with arbiter_env.factory() as session:
        created_off = run_npc_trip_phase(
            session, arbiter_env.world_id, 2, legacy
        )
        session.commit()
    assert created_off == 1
    legacy_rows = _task_rows(arbiter_env, arbiter_env.npc_id)
    assert [row.status for row in legacy_rows] == ["planned"]
    assert _authority_for(arbiter_env, legacy_rows[0].id) is None

    # Reset the overlap so the flag-ON run is gated by authority, not by the
    # active-trip check.
    with arbiter_env.factory() as session:
        session.query(CharacterTask).filter_by(
            character_id=arbiter_env.npc_id
        ).delete()
        session.commit()

    with arbiter_env.factory() as session:
        created_on = run_npc_trip_phase(
            session, arbiter_env.world_id, 2, arbiter_env.settings
        )
        session.commit()
    assert created_on == 0

    rows = _task_rows(arbiter_env, arbiter_env.npc_id)
    assert not any(
        row.status == "planned" and _authority_for(arbiter_env, row.id) is None
        for row in rows
    ), "NPC trip wrote an unstamped planned task under the flag ON"


def test_flag_on_build_task_is_arbiter_stamped_or_rejected(arbiter_env):
    app = create_app(arbiter_env.settings, arbiter_env.factory)
    client = auth_client(app, arbiter_env.settings, arbiter_env.owner)
    try:
        response = client.post("/build", json={"object_type": "shed"})
    finally:
        client.close()

    rows = (
        [row for row in _task_rows(arbiter_env) if row.task_type == "CONSTRUCT"]
    )
    if rows:
        assert all(_authority_for(arbiter_env, row.id) is not None for row in rows)
        assert response.status_code < 400, response.text
    else:
        assert response.status_code in (403, 409), response.text


def test_flag_on_build_concurrent_same_key_replays_existing_task(arbiter_env):
    # Real same-key concurrency: two independent TestClient requests with the
    # same idempotency_key and payload start simultaneously (barrier) against
    # the real file-backed WAL database. The route serializes on
    # ``BEGIN IMMEDIATE``: the winner creates the CONSTRUCT task, records the
    # receipt and stamps authority in one transaction; the loser's
    # ``get_receipt`` then finds the committed receipt and replays the
    # winner's task. Both responses must return the same task_id, and exactly
    # one task, one receipt and one authority stamp may exist. Forcing an
    # interleaving inside the serialized block is impossible under
    # ``BEGIN IMMEDIATE`` (the second writer cannot even begin its
    # transaction until the first commits), so the barrier-based concurrent
    # start is the real race; no receipts are fabricated or monkeypatched.
    state = _join(arbiter_env)
    app = create_app(arbiter_env.settings, arbiter_env.factory)
    payload = {
        "object_type": "shed",
        "authority_epoch": state["epoch"],
        "idempotency_key": "build-race",
    }
    barrier = threading.Barrier(2)
    responses = {}
    errors = []

    def _post(name):
        client = auth_client(app, arbiter_env.settings, arbiter_env.owner)
        try:
            barrier.wait(timeout=15)
            responses[name] = client.post("/build", json=payload)
        except Exception as exc:
            errors.append(exc)
        finally:
            client.close()

    threads = [
        threading.Thread(target=_post, args=(name,)) for name in ("a", "b")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not any(thread.is_alive() for thread in threads), "request thread hung"
    assert not errors, errors
    first, second = responses["a"], responses["b"]
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json()["task_id"] == second.json()["task_id"], (
        "concurrent same-key commands returned different task ids"
    )
    task_id = first.json()["task_id"]

    constructs = [
        row for row in _task_rows(arbiter_env) if row.task_type == "CONSTRUCT"
    ]
    assert [row.id for row in constructs] == [task_id], (
        "concurrent same-key commands committed more than one CONSTRUCT task"
    )
    with arbiter_env.factory() as session:
        receipts = (
            session.query(CharacterCommandReceipt)
            .filter_by(character_id=arbiter_env.character_id)
            .all()
        )
        stamps = (
            session.query(CharacterTaskAuthority)
            .filter_by(character_id=arbiter_env.character_id)
            .all()
        )
    assert len(receipts) == 1, "expected exactly one command receipt"
    assert receipts[0].idempotency_key == "build-race"
    assert json.loads(receipts[0].outcome_json)["task_id"] == task_id
    assert [row.task_id for row in stamps] == [task_id], (
        "expected exactly one authority stamp, on the winner's task"
    )


def test_flag_on_idle_preemption_keeps_idle_when_no_authority(arbiter_env, monkeypatch):
    # Fail closed: the ownerless advance has no PRESENT authority, so the
    # preemption enqueue is rejected and the unit of work is discarded. The
    # active IDLE survives and no replacement task of any kind appears.
    idle_id = _seed_active(arbiter_env, task_type="IDLE", started_at=0, ends_at=200)
    monkeypatch.setattr(lifecycle, "choose_action", lambda *a, **k: ("EAT", {}, None))

    with arbiter_env.factory() as session:
        character = session.get(Character, arbiter_env.character_id)
        with pytest.raises(PresenceError):
            lifecycle._advance_character(
                session, arbiter_env.world_id, character, 100, arbiter_env.settings
            )
        session.rollback()

    with arbiter_env.factory() as session:
        assert session.get(CharacterTask, idle_id).status == "active"
        replacements = (
            session.query(CharacterTask)
            .filter(
                CharacterTask.character_id == arbiter_env.character_id,
                CharacterTask.id != idle_id,
            )
            .all()
        )
        assert replacements == [], (
            "IDLE preemption created a replacement without authority"
        )


def test_flag_on_idle_preemption_never_cancels_non_idle_work(arbiter_env, monkeypatch):
    work_id = _seed_active(arbiter_env, task_type="WORK", started_at=0, ends_at=500)
    monkeypatch.setattr(lifecycle, "choose_action", lambda *a, **k: ("EAT", {}, None))

    with arbiter_env.factory() as session:
        character = session.get(Character, arbiter_env.character_id)
        lifecycle._advance_character(
            session, arbiter_env.world_id, character, 100, arbiter_env.settings
        )
        session.commit()

    with arbiter_env.factory() as session:
        assert session.get(CharacterTask, work_id).status == "active"


# ---------------------------------------------------------------------------
# logout generation fence
# ---------------------------------------------------------------------------

def test_flag_on_logout_with_stale_generation_keeps_session_and_lease(
    arbiter_env,
):
    # A validly signed v2 token whose ``gen`` claim no longer matches the live
    # user row must not be allowed to rotate the session generation or revoke
    # the real lease: only the current generation may fence out the session.
    from app.api.app import get_secret
    from app.api.auth import sign_token
    from app.presence import lease as _lease

    app = create_app(arbiter_env.settings, arbiter_env.factory)
    cookie_name = arbiter_env.settings.api.cookie_name
    ttl = arbiter_env.settings.api.session_ttl_min

    def _client_with(generation):
        client = TestClient(app)
        client.cookies.set(cookie_name, sign_token(
            arbiter_env.owner_id,
            arbiter_env.owner.role,
            get_secret(arbiter_env.settings),
            ttl,
            generation,
        ))
        return client

    def _generation():
        with arbiter_env.factory() as session:
            return session.get(User, arbiter_env.owner_id).session_generation

    def _lease_state():
        with arbiter_env.factory() as session:
            return _lease.get_state(
                session, arbiter_env.character_id
            )["state"]

    # Control: a current-generation token does rotate the generation and
    # revoke the live lease, so the stale-token assertions are non-vacuous.
    _join(arbiter_env, generation="owner-gen")
    valid = _client_with("owner-gen")
    try:
        assert valid.post("/auth/logout").status_code == 200
    finally:
        valid.close()
    rotated = _generation()
    assert rotated != "owner-gen"
    assert _lease_state() == _lease.STATE_ABSENT

    # A token signed under the pre-rotation generation is still
    # signature-valid and carries the same version/sub, but its gen is stale.
    _join(arbiter_env, generation=rotated)
    assert _lease_state() == _lease.STATE_PRESENT
    stale = _client_with("owner-gen")
    try:
        response = stale.post("/auth/logout")
    finally:
        stale.close()

    assert response.status_code == 200
    assert _generation() == rotated, (
        "logout rotated the session generation for a token whose gen claim "
        "does not match the live session"
    )
    assert _lease_state() == _lease.STATE_PRESENT, (
        "logout revoked the live lease for a stale-generation token"
    )


# ---------------------------------------------------------------------------
# flag OFF keeps the legacy path
# ---------------------------------------------------------------------------

def test_flag_off_enqueue_keeps_legacy_planned_task_without_authority(arbiter_env):
    settings = _settings(arbiter_env.settings, flag=False)
    with arbiter_env.factory() as session:
        character = session.get(Character, arbiter_env.character_id)
        task = enqueue_task(
            session, arbiter_env.world_id, character, "EAT", "player", {},
            100, settings,
        )
        session.commit()
        task_id = task.id

    assert task_id is not None
    assert _authority_for(arbiter_env, task_id) is None


def test_flag_off_activate_keeps_legacy_path_without_authority(arbiter_env):
    settings = _settings(arbiter_env.settings, flag=False)
    task_id = _seed_planned(arbiter_env)

    with arbiter_env.factory() as session:
        character = session.get(Character, arbiter_env.character_id)
        task = activate(session, character, 100, settings)
        session.commit()
        assert task.id == task_id
        assert task.status == "active"
