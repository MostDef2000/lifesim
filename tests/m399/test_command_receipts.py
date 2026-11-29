"""#399 PR2 — command receipt replay, conflict, and authority fencing."""

from __future__ import annotations

import hashlib
import json
import math

import pytest
from tests.m399.test_lease_service import FakeClock, lease_env

from app.db.models import CharacterCommandReceipt
from app.presence.lease import (
    CLOCK_UNAVAILABLE,
    COMMAND_CONFLICT,
    LEASE_TTL_SEC,
    PRESENCE_EXPIRED,
    PRESENCE_STALE,
    PRESENCE_UNAVAILABLE,
    PresenceError,
    get_receipt,
    join,
    put_receipt,
    serialized,
)

__all__ = ["FakeClock", "lease_env"]

_RECEIPT_FIELDS = (
    "id", "character_id", "owner_id", "session_generation", "authority_epoch",
    "idempotency_key", "payload_hash", "outcome_json", "created_at",
)


def _join(env, clock: FakeClock, **overrides):
    params = {
        "world_id": env.world_id,
        "character_id": env.character_id,
        "owner_id": env.owner_id,
        "session_generation": "genA",
        "client_instance_id": "tab-a",
        "runtime_generation": "runtime-1",
        "game_timestamp": 100,
        "event_cursor": 10,
        "clock": clock,
    }
    params.update(overrides)
    with env.factory() as session:
        with serialized(session):
            state = join(session, **params)
        session.commit()
    return state


def _put(env, clock: FakeClock, **overrides):
    params = {
        "character_id": env.character_id,
        "owner_id": env.owner_id,
        "session_generation": "genA",
        "authority_epoch": 1,
        "idempotency_key": "command-1",
        "payload": {"action": "eat", "item": "bread"},
        "outcome": {"status": "accepted", "task_id": 42},
        "now_utc": clock.utc,
    }
    params.update(overrides)
    with env.factory() as session:
        with serialized(session):
            receipt = put_receipt(session, **params)
        session.commit()
    return receipt


def _get(env, clock: FakeClock, **overrides):
    params = {
        "character_id": env.character_id,
        "idempotency_key": "command-1",
        "owner_id": env.owner_id,
        "session_generation": "genA",
        "authority_epoch": 1,
        "now_utc": clock.utc,
    }
    params.update(overrides)
    with env.factory() as session:
        return get_receipt(session, **params)


def _receipts(factory, character_id: str):
    with factory() as session:
        rows = (
            session.query(CharacterCommandReceipt)
            .filter_by(character_id=character_id)
            .order_by(CharacterCommandReceipt.id)
            .all()
        )
        return [tuple(getattr(row, field) for field in _RECEIPT_FIELDS) for row in rows]


def test_same_character_key_payload_and_authority_replays_one_outcome(lease_env):
    clock = FakeClock()
    state = _join(lease_env, clock)
    first = _put(lease_env, clock, authority_epoch=state["epoch"])
    clock.advance(1)
    second = _put(lease_env, clock, authority_epoch=state["epoch"])

    assert first["replayed"] is False
    assert second["replayed"] is True
    assert second["receipt_id"] == first["receipt_id"]
    assert second["outcome"] == first["outcome"]
    assert second["payload_hash"] == first["payload_hash"]
    assert len(_receipts(lease_env.factory, lease_env.character_id)) == 1


def test_same_key_with_conflicting_payload_is_rejected_without_second_row(lease_env):
    clock = FakeClock()
    state = _join(lease_env, clock)
    first = _put(lease_env, clock, authority_epoch=state["epoch"])
    before = _receipts(lease_env.factory, lease_env.character_id)

    with pytest.raises(PresenceError) as caught:
        _put(
            lease_env, clock, authority_epoch=state["epoch"],
            payload={"action": "drink", "item": "water"},
            outcome={"status": "accepted", "task_id": 99},
        )
    assert caught.value.code == COMMAND_CONFLICT
    assert _receipts(lease_env.factory, lease_env.character_id) == before
    assert first["outcome"] == {"status": "accepted", "task_id": 42}


def test_new_receipt_with_stale_authority_epoch_is_rejected_without_row(lease_env):
    clock = FakeClock()
    state = _join(lease_env, clock)
    with pytest.raises(PresenceError) as caught:
        _put(lease_env, clock, authority_epoch=state["epoch"] - 1)
    assert caught.value.code == PRESENCE_STALE
    assert _receipts(lease_env.factory, lease_env.character_id) == []


@pytest.mark.parametrize("fence", ["owner", "session"])
def test_new_receipt_with_wrong_owner_or_session_is_rejected_without_row(lease_env, fence):
    clock = FakeClock()
    state = _join(lease_env, clock)
    overrides = {"authority_epoch": state["epoch"]}
    if fence == "owner":
        overrides["owner_id"] = lease_env.other_owner_id
    else:
        overrides["session_generation"] = "stale-session"

    with pytest.raises(PresenceError) as caught:
        _put(lease_env, clock, **overrides)
    assert caught.value.code in {PRESENCE_STALE, PRESENCE_UNAVAILABLE}
    assert _receipts(lease_env.factory, lease_env.character_id) == []


@pytest.mark.parametrize("fence", ["owner", "session", "epoch"])
def test_replay_with_wrong_authority_fails_closed_without_disclosure(lease_env, fence):
    clock = FakeClock()
    state = _join(lease_env, clock)
    stored = _put(lease_env, clock, authority_epoch=state["epoch"])
    before = _receipts(lease_env.factory, lease_env.character_id)
    overrides = {"authority_epoch": state["epoch"]}
    if fence == "owner":
        overrides["owner_id"] = lease_env.other_owner_id
    elif fence == "session":
        overrides["session_generation"] = "stale-session"
    else:
        overrides["authority_epoch"] = state["epoch"] - 1

    with pytest.raises(PresenceError) as caught:
        _put(lease_env, clock, **overrides)
    assert caught.value.code in {PRESENCE_STALE, PRESENCE_UNAVAILABLE}
    assert _receipts(lease_env.factory, lease_env.character_id) == before
    assert stored["outcome"] == {"status": "accepted", "task_id": 42}


def test_receipt_records_current_present_lease_and_canonical_hash(lease_env):
    clock = FakeClock()
    state = _join(lease_env, clock)
    assert state["state"] == "PRESENT"
    payload = {"action": "eat", "item": "хлеб", "options": {"amount": 2}}
    outcome = {"status": "accepted", "task_id": 42, "details": ["queued"]}
    receipt = _put(
        lease_env, clock, authority_epoch=state["epoch"], idempotency_key="lease-bound",
        payload=payload, outcome=outcome,
    )

    rows = _receipts(lease_env.factory, lease_env.character_id)
    assert len(rows) == 1
    row = rows[0]
    values = dict(zip(_RECEIPT_FIELDS, row, strict=True))
    expected_hash = hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    assert values["character_id"] == lease_env.character_id
    assert values["owner_id"] == state["owner_id"] == lease_env.owner_id
    assert values["session_generation"] == state["session_generation"] == "genA"
    assert values["authority_epoch"] == state["epoch"]
    assert values["idempotency_key"] == "lease-bound"
    assert values["payload_hash"] == expected_hash
    assert json.loads(values["outcome_json"]) == outcome
    assert values["created_at"] == clock.utc
    assert receipt["outcome"] == outcome


def test_put_receipt_at_exact_expiry_is_rejected_without_row(lease_env):
    clock = FakeClock()
    state = _join(lease_env, clock)
    before = _receipts(lease_env.factory, lease_env.character_id)
    clock.advance(LEASE_TTL_SEC)

    with pytest.raises(PresenceError) as caught:
        _put(lease_env, clock, authority_epoch=state["epoch"])

    assert caught.value.code == PRESENCE_EXPIRED
    assert _receipts(lease_env.factory, lease_env.character_id) == before


@pytest.mark.parametrize(
    "now_utc",
    [math.nan, math.inf, -math.inf],
    ids=["nan", "positive-infinity", "negative-infinity"],
)
def test_put_receipt_rejects_non_finite_time_without_row(lease_env, now_utc):
    clock = FakeClock()
    state = _join(lease_env, clock)
    before = _receipts(lease_env.factory, lease_env.character_id)

    with pytest.raises(PresenceError) as caught:
        _put(lease_env, clock, authority_epoch=state["epoch"], now_utc=now_utc)

    assert caught.value.code == CLOCK_UNAVAILABLE
    assert _receipts(lease_env.factory, lease_env.character_id) == before


def test_put_receipt_rejects_regressed_time_without_row(lease_env):
    clock = FakeClock()
    state = _join(lease_env, clock)
    before = _receipts(lease_env.factory, lease_env.character_id)

    with pytest.raises(PresenceError) as caught:
        _put(lease_env, clock, authority_epoch=state["epoch"], now_utc=clock.utc - 1)

    assert caught.value.code == CLOCK_UNAVAILABLE
    assert _receipts(lease_env.factory, lease_env.character_id) == before


def test_stored_receipt_authority_mismatch_is_stale_without_disclosure(lease_env):
    clock = FakeClock()
    first = _join(lease_env, clock)
    stored = _put(lease_env, clock, authority_epoch=first["epoch"])
    before = _receipts(lease_env.factory, lease_env.character_id)
    clock.advance(1)
    current = _join(
        lease_env,
        clock=clock,
        session_generation="genB",
        client_instance_id="tab-b",
        game_timestamp=200,
        event_cursor=20,
    )
    assert current["epoch"] == first["epoch"] + 1

    with pytest.raises(PresenceError) as caught:
        _put(
            lease_env,
            clock,
            session_generation="genB",
            authority_epoch=current["epoch"],
        )

    assert caught.value.code == PRESENCE_STALE
    assert json.dumps(stored["outcome"], sort_keys=True) not in str(caught.value)
    assert _receipts(lease_env.factory, lease_env.character_id) == before
    assert len(before) == 1


def test_get_receipt_rejects_receipt_from_rotated_authority_without_disclosure(lease_env):
    clock = FakeClock()
    first = _join(lease_env, clock)
    assert first["epoch"] == 1
    stored = _put(lease_env, clock, authority_epoch=first["epoch"])
    clock.advance(1)
    current = _join(
        lease_env,
        clock=clock,
        session_generation="genB",
        client_instance_id="tab-b",
        game_timestamp=200,
        event_cursor=20,
    )
    assert current["epoch"] == 2
    before = _receipts(lease_env.factory, lease_env.character_id)

    with pytest.raises(PresenceError) as caught:
        _get(
            lease_env,
            clock,
            session_generation="genB",
            authority_epoch=current["epoch"],
            idempotency_key="command-1",
        )

    assert caught.value.code == PRESENCE_STALE
    assert json.dumps(stored["outcome"], sort_keys=True) not in str(caught.value)
    assert _receipts(lease_env.factory, lease_env.character_id) == before


def test_get_receipt_returns_outcome_with_current_authority(lease_env):
    clock = FakeClock()
    state = _join(lease_env, clock)
    stored = _put(lease_env, clock, authority_epoch=state["epoch"])

    fetched = _get(lease_env, clock, authority_epoch=state["epoch"])

    assert fetched is not None
    assert fetched["receipt_id"] == stored["receipt_id"]
    assert fetched["outcome"] == stored["outcome"]
    assert fetched["payload_hash"] == stored["payload_hash"]
    assert fetched["replayed"] is True


def test_get_receipt_returns_none_for_missing_key_with_current_authority(lease_env):
    clock = FakeClock()
    state = _join(lease_env, clock)

    assert _get(
        lease_env,
        clock,
        authority_epoch=state["epoch"],
        idempotency_key="missing-command",
    ) is None


@pytest.mark.parametrize("fence", ["owner", "session", "epoch"])
def test_get_receipt_rejects_wrong_authority_without_disclosure(lease_env, fence):
    clock = FakeClock()
    state = _join(lease_env, clock)
    stored = _put(lease_env, clock, authority_epoch=state["epoch"])
    before = _receipts(lease_env.factory, lease_env.character_id)
    overrides = {"authority_epoch": state["epoch"]}
    if fence == "owner":
        overrides["owner_id"] = lease_env.other_owner_id
    elif fence == "session":
        overrides["session_generation"] = "stale-session"
    else:
        overrides["authority_epoch"] = state["epoch"] - 1

    with pytest.raises(PresenceError) as caught:
        _get(lease_env, clock, **overrides)

    assert caught.value.code == PRESENCE_STALE
    assert json.dumps(stored["outcome"], sort_keys=True) not in str(caught.value)
    assert _receipts(lease_env.factory, lease_env.character_id) == before


def test_get_receipt_at_exact_expiry_is_rejected_without_disclosure(lease_env):
    clock = FakeClock()
    state = _join(lease_env, clock)
    stored = _put(lease_env, clock, authority_epoch=state["epoch"])
    before = _receipts(lease_env.factory, lease_env.character_id)
    clock.advance(LEASE_TTL_SEC)

    with pytest.raises(PresenceError) as caught:
        _get(lease_env, clock, authority_epoch=state["epoch"])

    assert caught.value.code == PRESENCE_EXPIRED
    assert json.dumps(stored["outcome"], sort_keys=True) not in str(caught.value)
    assert _receipts(lease_env.factory, lease_env.character_id) == before


@pytest.mark.parametrize(
    "now_utc",
    [math.nan, math.inf, -math.inf],
    ids=["nan", "positive-infinity", "negative-infinity"],
)
def test_get_receipt_rejects_non_finite_time_without_disclosure(lease_env, now_utc):
    clock = FakeClock()
    state = _join(lease_env, clock)
    stored = _put(lease_env, clock, authority_epoch=state["epoch"])
    before = _receipts(lease_env.factory, lease_env.character_id)

    with pytest.raises(PresenceError) as caught:
        _get(lease_env, clock, authority_epoch=state["epoch"], now_utc=now_utc)

    assert caught.value.code == CLOCK_UNAVAILABLE
    assert json.dumps(stored["outcome"], sort_keys=True) not in str(caught.value)
    assert _receipts(lease_env.factory, lease_env.character_id) == before


def test_get_receipt_rejects_regressed_time_without_disclosure(lease_env):
    clock = FakeClock()
    state = _join(lease_env, clock)
    stored = _put(lease_env, clock, authority_epoch=state["epoch"])
    before = _receipts(lease_env.factory, lease_env.character_id)

    with pytest.raises(PresenceError) as caught:
        _get(lease_env, clock, authority_epoch=state["epoch"], now_utc=clock.utc - 1)

    assert caught.value.code == CLOCK_UNAVAILABLE
    assert json.dumps(stored["outcome"], sort_keys=True) not in str(caught.value)
    assert _receipts(lease_env.factory, lease_env.character_id) == before
