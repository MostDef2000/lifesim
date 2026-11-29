"""#399 PR2 — lease and receipt races on real file-backed SQLite."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from tests.m399.test_lease_service import FakeClock, lease_env

from app.db.models import (
    CharacterCommandReceipt,
    CharacterPresence,
    CharacterPresenceEvent,
    CharacterPresenceParticipant,
)
from app.presence.lease import (
    COMMAND_CONFLICT,
    LEASE_TTL_SEC,
    PRESENCE_EXPIRED,
    PresenceError,
    expire,
    heartbeat,
    join,
    put_receipt,
    serialized,
)

__all__ = ["FakeClock", "lease_env"]


def _run_concurrently(*workers):
    barrier = threading.Barrier(len(workers))

    def started(worker):
        barrier.wait(timeout=10)
        return worker()

    with ThreadPoolExecutor(max_workers=len(workers)) as pool:
        futures = [pool.submit(started, worker) for worker in workers]
        return [future.result(timeout=20) for future in futures]


def _run_ordered(first, second):
    """Overlap two transactions while deterministically choosing the lock winner."""
    first_entered = threading.Event()
    second_ready = threading.Event()

    def run_first():
        try:
            with first["factory"]() as session:
                with serialized(session):
                    first_entered.set()
                    assert second_ready.wait(timeout=10), "second worker never started"
                    result = first["operation"](session)
                session.commit()
            return result
        except PresenceError as error:
            return error

    def run_second():
        assert first_entered.wait(timeout=10), "first worker never acquired the write lock"
        second_ready.set()
        try:
            with second["factory"]() as session:
                with serialized(session):
                    result = second["operation"](session)
                session.commit()
            return result
        except PresenceError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(run_first)
        second_future = pool.submit(run_second)
        return first_future.result(timeout=20), second_future.result(timeout=20)


def _join_params(env, client_instance_id):
    return {
        "world_id": env.world_id,
        "character_id": env.character_id,
        "owner_id": env.owner_id,
        "session_generation": "genA",
        "client_instance_id": client_instance_id,
        "runtime_generation": "runtime-1",
        "game_timestamp": 100,
        "event_cursor": 10,
    }


def _join_in_session(session, env, client_instance_id):
    return join(session, clock=FakeClock(), **_join_params(env, client_instance_id))


def _initial_join(env):
    with env.factory() as session:
        with serialized(session):
            state = _join_in_session(session, env, "tab-a")
        session.commit()
    return state


def test_concurrent_same_generation_joins_share_one_epoch_and_event(lease_env):
    def join_tab(tab):
        with lease_env.factory() as session:
            with serialized(session):
                state = _join_in_session(session, lease_env, tab)
            session.commit()
        return state

    states = _run_concurrently(lambda: join_tab("tab-a"), lambda: join_tab("tab-b"))

    assert len(states) == 2
    assert all(state["state"] == "PRESENT" for state in states)
    assert {state["epoch"] for state in states} == {1}
    assert all(state["session_generation"] == "genA" for state in states)

    with lease_env.factory() as session:
        presence = session.get(CharacterPresence, lease_env.character_id)
        assert presence is not None
        assert (presence.state, presence.epoch, presence.session_generation) == (
            "PRESENT",
            1,
            "genA",
        )
        participants = (
            session.query(CharacterPresenceParticipant)
            .filter_by(character_id=lease_env.character_id)
            .all()
        )
        events = (
            session.query(CharacterPresenceEvent)
            .filter_by(character_id=lease_env.character_id)
            .order_by(CharacterPresenceEvent.id)
            .all()
        )

    assert {participant.client_instance_id for participant in participants} == {"tab-a", "tab-b"}
    assert all(participant.left_at is None for participant in participants)
    assert len(events) == 1
    assert (
        events[0].from_state,
        events[0].to_state,
        events[0].epoch,
        events[0].reason,
    ) == ("ABSENT", "PRESENT", 1, "join")


@pytest.mark.parametrize("order", ["heartbeat-first", "expire-first"])
def test_heartbeat_expire_race_at_inclusive_ttl_boundary(lease_env, order):
    joined = _initial_join(lease_env)
    deadline = joined["expires_at"]
    heartbeat_clock = FakeClock(utc=deadline - 0.001, monotonic=500.0)
    expire_clock = FakeClock(utc=deadline, monotonic=500.0)

    def beat(session):
        return heartbeat(
            session,
            character_id=lease_env.character_id,
            owner_id=lease_env.owner_id,
            session_generation="genA",
            client_instance_id="tab-a",
            runtime_generation="runtime-1",
            clock=heartbeat_clock,
        )

    def sweep(session):
        return expire(
            session,
            runtime_generation="runtime-1",
            game_timestamp=100,
            event_cursor=10,
            clock=expire_clock,
        )

    heartbeat_worker = {"factory": lease_env.factory, "operation": beat}
    expire_worker = {"factory": lease_env.factory, "operation": sweep}
    if order == "heartbeat-first":
        heartbeat_result, expire_result = _run_ordered(heartbeat_worker, expire_worker)
    else:
        expire_result, heartbeat_result = _run_ordered(expire_worker, heartbeat_worker)

    with lease_env.factory() as session:
        presence = session.get(CharacterPresence, lease_env.character_id)
        assert presence is not None
        participants = (
            session.query(CharacterPresenceParticipant)
            .filter_by(character_id=lease_env.character_id)
            .all()
        )
        events = (
            session.query(CharacterPresenceEvent)
            .filter_by(character_id=lease_env.character_id)
            .order_by(CharacterPresenceEvent.id)
            .all()
        )
        final = {
            "state": presence.state,
            "epoch": presence.epoch,
            "last_heartbeat_at": presence.last_heartbeat_at,
            "expires_at": presence.expires_at,
            "participants": [(row.left_at, row.expires_at) for row in participants],
            "events": [
                (row.from_state, row.to_state, row.epoch, row.reason) for row in events
            ],
        }

    if isinstance(heartbeat_result, PresenceError):
        assert heartbeat_result.code == PRESENCE_EXPIRED
        assert expire_result and len(expire_result) == 1
        assert final["state"] == "ABSENT"
        assert final["epoch"] == joined["epoch"] + 1
        assert final["last_heartbeat_at"] is None
        assert final["expires_at"] is None
        assert final["participants"] == [(deadline, deadline)]
        assert final["events"] == [
            ("ABSENT", "PRESENT", 1, "join"),
            ("PRESENT", "ABSENT", 2, "expire"),
        ]
    else:
        assert expire_result == []
        assert heartbeat_result["state"] == "PRESENT"
        assert heartbeat_result["epoch"] == joined["epoch"]
        assert heartbeat_result["last_heartbeat_at"] == deadline - 0.001
        assert heartbeat_result["expires_at"] == deadline - 0.001 + LEASE_TTL_SEC
        assert final["state"] == "PRESENT"
        assert final["epoch"] == joined["epoch"]
        assert final["last_heartbeat_at"] == deadline - 0.001
        assert final["expires_at"] == deadline - 0.001 + LEASE_TTL_SEC
        assert final["participants"] == [(None, deadline - 0.001 + LEASE_TTL_SEC)]
        assert final["events"] == [("ABSENT", "PRESENT", 1, "join")]


def _receipt_params(env, payload, outcome):
    return {
        "character_id": env.character_id,
        "owner_id": env.owner_id,
        "session_generation": "genA",
        "authority_epoch": 1,
        "idempotency_key": "command-race",
        "payload": payload,
        "outcome": outcome,
        "now_utc": 1000.0,
    }


def _put_receipt(env, payload, outcome):
    try:
        with env.factory() as session:
            with serialized(session):
                receipt = put_receipt(session, **_receipt_params(env, payload, outcome))
            session.commit()
        return receipt
    except PresenceError as error:
        return error


def test_concurrent_identical_receipt_puts_replay_one_outcome(lease_env):
    _initial_join(lease_env)
    payload = {"action": "eat", "item": "bread"}
    outcome = {"status": "accepted", "task_id": 42}

    results = _run_concurrently(
        lambda: _put_receipt(lease_env, payload, outcome),
        lambda: _put_receipt(lease_env, payload, outcome),
    )

    assert all(isinstance(result, dict) for result in results)
    assert sorted(result["replayed"] for result in results) == [False, True]
    assert len({result["receipt_id"] for result in results}) == 1
    assert len({result["payload_hash"] for result in results}) == 1
    assert all(result["outcome"] == outcome for result in results)

    with lease_env.factory() as session:
        rows = session.query(CharacterCommandReceipt).all()
        assert len(rows) == 1
        assert json.loads(rows[0].outcome_json) == outcome


def test_concurrent_conflicting_receipt_puts_store_only_one_outcome(lease_env):
    _initial_join(lease_env)
    payloads = [
        {"action": "eat", "item": "bread"},
        {"action": "drink", "item": "water"},
    ]
    outcomes = [
        {"status": "accepted", "task_id": 42},
        {"status": "accepted", "task_id": 99},
    ]

    results = _run_concurrently(
        lambda: _put_receipt(lease_env, payloads[0], outcomes[0]),
        lambda: _put_receipt(lease_env, payloads[1], outcomes[1]),
    )

    successes = [result for result in results if isinstance(result, dict)]
    conflicts = [result for result in results if isinstance(result, PresenceError)]
    assert len(successes) == 1
    assert successes[0]["replayed"] is False
    assert len(conflicts) == 1
    assert conflicts[0].code == COMMAND_CONFLICT

    with lease_env.factory() as session:
        rows = session.query(CharacterCommandReceipt).all()
        assert len(rows) == 1
        assert rows[0].payload_hash == successes[0]["payload_hash"]
        assert json.loads(rows[0].outcome_json) == successes[0]["outcome"]
