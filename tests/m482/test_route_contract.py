"""#479 PR-4D: authoritative route contract (quote, confirm, stop, reroute).

Backend-only suite on real file-backed SQLite sessions. Quote is a pure
preview (zero writes); MOVE confirm validates an optional quote_context in
the same writer transaction as the enqueue; stop/reroute reuse the #461
interrupt machinery (character stays at origin) under the command-receipt
contract. PR-4D adds no client changes; the m307/m452/m453/m461 suites keep
their exact-body pins untouched.
"""

from __future__ import annotations

import json
from uuid import uuid4

from fastapi.testclient import TestClient
from tests.helpers import auth_client
from tests.m399.test_arbiter import arbiter_env
from tests.m399.test_takeover_b4 import _joined, tick_env

from app.actions.lifecycle import activate
from app.api.app import create_app
from app.db.models import (
    Character,
    CharacterCommandReceipt,
    CharacterTask,
    CommandReceipt,
    Location,
    LocationLink,
    WorldClock,
    WorldEvent,
)

__all__ = ["arbiter_env", "tick_env"]

CHARACTER = "owner-a"
NOW = 110


def _seed_world(env):
    """Locations 1 (origin) -> 2 (eta 10), 1 -> 3 (eta 20), 2 -> 3 (eta 5)."""
    with env.factory() as session:
        session.add_all([
            Location(
                id=2, world_id=env.world_id, type="pier", name="Pier",
                capacity=10, access_level="public",
            ),
            Location(
                id=3, world_id=env.world_id, type="market", name="Market",
                capacity=10, access_level="public",
            ),
            Location(
                id=4, world_id=env.world_id, type="islet", name="Isolated",
                capacity=10, access_level="public",
            ),
        ])
        session.flush()
        session.add_all([
            LocationLink(
                world_id=env.world_id, from_location_id=1, to_location_id=2,
                travel_minutes=10,
            ),
            LocationLink(
                world_id=env.world_id, from_location_id=1, to_location_id=3,
                travel_minutes=20,
            ),
            LocationLink(
                world_id=env.world_id, from_location_id=2, to_location_id=3,
                travel_minutes=5,
            ),
        ])
        session.get(Character, CHARACTER).control_mode = "DIRECT"
        session.get(WorldClock, env.world_id).game_timestamp = NOW
        session.commit()


def _flag_off_settings(env):
    return env.settings.model_copy(update={
        "world": env.settings.world.model_copy(
            update={"presence_authority_enabled": False}
        ),
    })


def _client(env, *, flag: bool):
    settings = env.settings if flag else _flag_off_settings(env)
    app = create_app(settings, env.factory)
    return auth_client(app, settings, env.owner)


def _set_location(env, location_id):
    with env.factory() as session:
        session.get(Character, CHARACTER).location_id = location_id
        session.commit()


def _counts(env):
    with env.factory() as session:
        return {
            "tasks": session.query(CharacterTask).count(),
            "events": session.query(WorldEvent).count(),
            "receipts": session.query(CommandReceipt).count(),
            "command_receipts": session.query(CharacterCommandReceipt).count(),
            "location": session.get(Character, CHARACTER).location_id,
        }


def _seed_active_move(env, *, path=(1, 2), total_minutes=10, ends_at=200):
    with env.factory() as session:
        task = CharacterTask(
            character_id=CHARACTER,
            priority=0,
            task_type="MOVE",
            status="active",
            source="ai",
            parameters=json.dumps({
                "path": list(path),
                "total_minutes": total_minutes,
                "from": 1,
            }),
            created_at=100,
            started_at=100,
            ends_at=ends_at,
        )
        session.add(task)
        session.commit()
        return task.id


def _seed_active_other(env, task_type="WORK"):
    with env.factory() as session:
        task = CharacterTask(
            character_id=CHARACTER,
            priority=0,
            task_type=task_type,
            status="active",
            source="ai",
            parameters="{}",
            created_at=100,
            started_at=100,
            ends_at=200,
        )
        session.add(task)
        session.commit()
        return task.id


def _task(env, task_id):
    with env.factory() as session:
        return session.get(CharacterTask, task_id)


def _quote(env, client, location_id=3):
    response = client.post("/travel/quote", json={
        "character_id": CHARACTER, "location_id": location_id,
    })
    assert response.status_code == 200, response.text
    return response.json()


def _completed_move_events(env):
    with env.factory() as session:
        rows = (
            session.query(WorldEvent)
            .filter_by(
                actor_id=CHARACTER,
                event_type="TASK_COMPLETED",
            )
            .all()
        )
        return [
            json.loads(row.payload) for row in rows
            if json.loads(row.payload).get("task_type") == "MOVE"
        ]


# ------------------------------ quote ------------------------------


def test_quote_happy_path_exact_fields_and_zero_writes(arbiter_env):
    env = arbiter_env
    _seed_world(env)
    before = _counts(env)
    with _client(env, flag=True) as client:
        quote = _quote(env, client, 3)
    assert set(quote) == {
        "destination_id", "origin_id", "path", "price", "price_unit",
        "eta_game_minutes", "obstacles", "alternatives", "quote_context",
    }
    assert quote["destination_id"] == 3
    assert quote["origin_id"] == 1
    assert quote["path"] == [1, 3]
    assert quote["price"] == 0
    assert quote["price_unit"] == "free"
    assert quote["eta_game_minutes"] == 20
    assert quote["obstacles"] == []
    assert quote["alternatives"] == [
        {"location_id": 2, "eta_game_minutes": 10},
    ]
    context = quote["quote_context"]
    assert set(context) == {
        "origin_location_id", "destination_id", "price", "path_hash",
    }
    assert context["origin_location_id"] == 1
    assert context["destination_id"] == 3
    assert context["price"] == 0
    assert isinstance(context["path_hash"], str)
    assert len(context["path_hash"]) == 64
    assert _counts(env) == before, "quote must be side-effect free"


def test_quote_unreachable_ownership_and_auth(arbiter_env):
    env = arbiter_env
    _seed_world(env)
    before = _counts(env)
    settings = env.settings
    app = create_app(settings, env.factory)
    with auth_client(app, settings, env.owner) as client:
        for target in (4, 999, 1):
            response = client.post("/travel/quote", json={
                "character_id": CHARACTER, "location_id": target,
            })
            assert response.status_code == 422, (target, response.text)
            assert response.json() == {"detail": "ROUTE_UNREACHABLE"}
        foreign = client.post("/travel/quote", json={
            "character_id": "npc-a", "location_id": 2,
        })
        assert foreign.status_code == 403, foreign.text
        unknown = client.post("/travel/quote", json={
            "character_id": "ghost", "location_id": 2,
        })
        assert unknown.status_code == 404, unknown.text
    with TestClient(app) as anonymous:
        unauth = anonymous.post("/travel/quote", json={
            "character_id": CHARACTER, "location_id": 2,
        })
        assert unauth.status_code == 401
    assert _counts(env) == before


# ------------------------------ confirm ------------------------------


def test_confirm_matching_quote_enqueues_once_and_legacy_still_works(arbiter_env):
    env = arbiter_env
    _seed_world(env)
    with _client(env, flag=False) as client:
        quote = _quote(env, client, 3)
        response = client.post("/actions", json={
            "character_id": CHARACTER,
            "action_type": "MOVE",
            "params": {"location_id": 3},
            "quote_context": quote["quote_context"],
        })
        assert response.status_code == 201, response.text
        assert response.json()["task_type"] == "MOVE"
        assert response.json()["status"] == "planned"
        task = _task(env, response.json()["task_id"])
        assert json.loads(task.parameters)["path"] == [1, 3]
        assert json.loads(task.parameters)["total_minutes"] == 20
        with env.factory() as session:
            assert session.query(CharacterTask).count() == 1
    # Legacy no-quote MOVE body keeps working without any new required field.
    with _client(env, flag=False) as client:
        legacy = client.post("/actions", json={
            "character_id": CHARACTER,
            "action_type": "MOVE",
            "params": {"location_id": 2},
        })
        assert legacy.status_code == 201, legacy.text
        assert _task(env, legacy.json()["task_id"]).status == "planned"


def test_confirm_stale_origin_price_and_path_refuse_with_zero_tasks(arbiter_env):
    env = arbiter_env
    _seed_world(env)
    with _client(env, flag=False) as client:
        # Stale price (tampered quote_context): fresh quote price is 0.
        quote = _quote(env, client, 3)
        stale_price = {**quote["quote_context"], "price": 5}
        bad = client.post("/actions", json={
            "character_id": CHARACTER,
            "action_type": "MOVE",
            "params": {"location_id": 3},
            "quote_context": stale_price,
        })
        assert bad.status_code == 409, bad.text
        assert bad.json()["detail"] == "ROUTE_STALE"
        assert bad.json()["quote"]["price"] == 0
        assert bad.json()["quote"]["quote_context"]["price"] == 0
        with env.factory() as session:
            assert session.query(CharacterTask).count() == 0

        # Stale path/ETA: the graph edge changes between quote and confirm.
        quote = _quote(env, client, 3)
        with env.factory() as session:
            link = session.query(LocationLink).filter_by(
                from_location_id=1, to_location_id=3,
            ).one()
            link.travel_minutes = 15
            session.commit()
        changed = client.post("/actions", json={
            "character_id": CHARACTER,
            "action_type": "MOVE",
            "params": {"location_id": 3},
            "quote_context": quote["quote_context"],
        })
        assert changed.status_code == 409, changed.text
        assert changed.json()["detail"] == "ROUTE_STALE"
        assert changed.json()["quote"]["eta_game_minutes"] == 15
        with env.factory() as session:
            assert session.query(CharacterTask).count() == 0

        # Stale origin: the character moved between quote and confirm.
        quote = _quote(env, client, 3)
        _set_location(env, 2)
        moved = client.post("/actions", json={
            "character_id": CHARACTER,
            "action_type": "MOVE",
            "params": {"location_id": 3},
            "quote_context": quote["quote_context"],
        })
        assert moved.status_code == 409, moved.text
        assert moved.json()["detail"] == "ROUTE_STALE"
        fresh = moved.json()["quote"]
        assert fresh["origin_id"] == 2
        assert fresh["path"] == [2, 3]
        assert fresh["eta_game_minutes"] == 5
        assert fresh["quote_context"]["origin_location_id"] == 2
        with env.factory() as session:
            assert session.query(CharacterTask).count() == 0
            assert session.get(Character, CHARACTER).location_id == 2


def test_confirm_flag_on_stale_and_replay_returns_original(arbiter_env):
    env = arbiter_env
    _seed_world(env)
    with _joined(env) as joined:
        quote = _quote(env, joined.client, 3)
        payload = {
            "character_id": CHARACTER,
            "action_type": "MOVE",
            "params": {"location_id": 3},
            "quote_context": quote["quote_context"],
            "expected_epoch": joined.epoch,
            "idempotency_key": "confirm-on-1",
        }
        first = joined.client.post("/actions", json=payload)
        assert first.status_code == 201, first.text
        first_body = first.json()
        task_id = first_body["task_id"]
        assert first_body["task_type"] == "MOVE"
        with env.factory() as session:
            assert session.query(CharacterTask).count() == 1

        # World moves on; replay with the SAME key+payload returns the stored
        # snapshot (receipt replay precedes the stale check) and one task.
        _set_location(env, 3)
        with env.factory() as session:
            session.query(LocationLink).filter_by(
                from_location_id=1, to_location_id=3,
            ).one().travel_minutes = 5
            session.commit()
        replay = joined.client.post("/actions", json=payload)
        assert replay.status_code in (200, 201), replay.text
        assert replay.json() == first_body
        with env.factory() as session:
            assert session.query(CharacterTask).count() == 1
            assert session.get(CharacterTask, task_id).task_type == "MOVE"

        # A fresh key with the now-stale quote is refused with a fresh quote
        # and zero writes (no task, no receipt).
        _set_location(env, 1)
        stale_payload = {
            **payload,
            "idempotency_key": "confirm-on-stale",
        }
        with env.factory() as session:
            before_receipts = session.query(CharacterCommandReceipt).count()
        stale = joined.client.post("/actions", json=stale_payload)
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"] == "ROUTE_STALE"
        assert stale.json()["quote"]["eta_game_minutes"] == 5
        assert stale.json()["quote"]["origin_id"] == 1
        with env.factory() as session:
            assert session.query(CharacterTask).count() == 1
            assert (
                session.query(CharacterCommandReceipt).count()
                == before_receipts
            )


def test_confirm_flag_off_replay_precedes_stale_check(arbiter_env):
    env = arbiter_env
    _seed_world(env)
    key = str(uuid4())
    headers = {"Idempotency-Key": key}
    with _client(env, flag=False) as client:
        quote = _quote(env, client, 3)
        payload = {
            "character_id": CHARACTER,
            "action_type": "MOVE",
            "params": {"location_id": 3},
            "quote_context": quote["quote_context"],
        }
        first = client.post("/actions", headers=headers, json=payload)
        assert first.status_code == 201, first.text
        first_body = first.json()
        task_id = first_body["task_id"]
        with env.factory() as session:
            assert session.query(CharacterTask).count() == 1
            assert session.query(CommandReceipt).filter_by(
                character_id=CHARACTER, idempotency_key=key,
            ).count() == 1

        # The same committed command must replay its receipt even though the
        # quote would now be stale; replay happens before route validation.
        with env.factory() as session:
            session.query(LocationLink).filter_by(
                from_location_id=1, to_location_id=3,
            ).one().travel_minutes = 15
            session.commit()
        replay = client.post("/actions", headers=headers, json=payload)
        assert replay.status_code in (200, 201), replay.text
        assert replay.json() == first_body
        assert replay.json()["task_id"] == task_id
        with env.factory() as session:
            assert session.query(CharacterTask).count() == 1
            assert session.query(CommandReceipt).filter_by(
                character_id=CHARACTER, idempotency_key=key,
            ).count() == 1


# ------------------------------ stop ------------------------------


def test_stop_active_move_flag_on_is_terminal_at_origin_and_replays(arbiter_env):
    env = arbiter_env
    _seed_world(env)
    old_id = _seed_active_move(env, path=(1, 2), total_minutes=10)
    with _joined(env) as joined:
        payload = {
            "character_id": CHARACTER,
            "expected_epoch": joined.epoch,
            "idempotency_key": "stop-1",
        }
        response = joined.client.post("/travel/stop", json=payload)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result == {
            "task_id": old_id,
            "task_type": "MOVE",
            "status": "cancelled",
            "location_id": 1,
        }
        task = _task(env, old_id)
        assert task.status == "cancelled"
        assert json.loads(task.parameters)["reason"] == "player_interrupt"
        assert task.ends_at == NOW
        assert _completed_move_events(env) == []
        with env.factory() as session:
            assert session.get(Character, CHARACTER).location_id == 1

        replay = joined.client.post("/travel/stop", json=payload)
        assert replay.status_code == 200, replay.text
        assert replay.json() == result
        task = _task(env, old_id)
        assert json.loads(task.parameters)["reason"] == "player_interrupt"
        assert task.ends_at == NOW
        assert _completed_move_events(env) == []
        with env.factory() as session:
            assert session.query(CharacterTask).count() == 1


def test_stop_flag_off_and_no_active_move(arbiter_env):
    env = arbiter_env
    _seed_world(env)
    with _client(env, flag=False) as client:
        empty = client.post("/travel/stop", json={"character_id": CHARACTER})
        assert empty.status_code == 409, empty.text
        assert empty.json() == {"detail": "NO_ACTIVE_MOVE"}
        other_id = _seed_active_other(env, "WORK")
        other = client.post("/travel/stop", json={"character_id": CHARACTER})
        assert other.status_code == 409, other.text
        assert _task(env, other_id).status == "active"
        with env.factory() as session:
            session.get(CharacterTask, other_id).status = "cancelled"
            session.commit()
        move_id = _seed_active_move(env, path=(1, 2), total_minutes=10)
        stopped = client.post("/travel/stop", json={"character_id": CHARACTER})
        assert stopped.status_code == 200, stopped.text
        assert stopped.json() == {
            "task_id": move_id,
            "task_type": "MOVE",
            "status": "cancelled",
            "location_id": 1,
        }
        assert _task(env, move_id).status == "cancelled"


# ------------------------------ reroute ------------------------------


def test_reroute_active_move_flag_on_stale_and_replay(arbiter_env):
    env = arbiter_env
    _seed_world(env)
    old_id = _seed_active_move(env, path=(1, 2), total_minutes=10)
    with _joined(env) as joined:
        quote = _quote(env, joined.client, 3)
        payload = {
            "character_id": CHARACTER,
            "location_id": 3,
            "quote_context": quote["quote_context"],
            "expected_epoch": joined.epoch,
            "idempotency_key": "reroute-1",
        }
        response = joined.client.post("/travel/reroute", json=payload)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["task_type"] == "MOVE"
        assert result["status"] == "active"
        assert result["destination_id"] == 3
        assert result["eta_game_minutes"] == 20
        assert result["interrupted_task_id"] == old_id
        old = _task(env, old_id)
        assert old.status == "cancelled"
        assert json.loads(old.parameters)["reason"] == "player_interrupt"
        new = _task(env, result["task_id"])
        assert new.status == "active"
        assert json.loads(new.parameters)["path"] == [1, 3]
        assert new.started_at == NOW
        assert new.ends_at == NOW + 20
        assert _completed_move_events(env) == []

        replay = joined.client.post("/travel/reroute", json=payload)
        assert replay.status_code == 200, replay.text
        assert replay.json() == result
        with env.factory() as session:
            assert session.query(CharacterTask).count() == 2
            assert session.get(CharacterTask, old_id).status == "cancelled"

        # Stale quote: graph edge changes; the active MOVE is untouched.
        quote2 = _quote(env, joined.client, 2)
        with env.factory() as session:
            session.query(LocationLink).filter_by(
                from_location_id=1, to_location_id=2,
            ).one().travel_minutes = 15
            session.commit()
        stale_payload = {
            **payload,
            "location_id": 2,
            "quote_context": quote2["quote_context"],
            "idempotency_key": "reroute-stale",
        }
        stale = joined.client.post("/travel/reroute", json=stale_payload)
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"] == "ROUTE_STALE"
        assert stale.json()["quote"]["eta_game_minutes"] == 15
        with env.factory() as session:
            assert session.query(CharacterTask).count() == 2
            assert session.get(CharacterTask, result["task_id"]).status == "active"


def test_reroute_flag_off_active_move_interrupts_once_and_replays(arbiter_env):
    env = arbiter_env
    _seed_world(env)
    move_key = str(uuid4())
    reroute_key = str(uuid4())
    with _client(env, flag=False) as client:
        enqueued = client.post("/actions", headers={
            "Idempotency-Key": move_key,
        }, json={
            "character_id": CHARACTER,
            "action_type": "MOVE",
            "params": {"location_id": 2},
        })
        assert enqueued.status_code == 201, enqueued.text
        old_id = enqueued.json()["task_id"]

        # Start the API-enqueued MOVE through the real lifecycle so reroute
        # exercises its active-MOVE interrupt path rather than a planned queue.
        with env.factory() as session:
            activate(
                session, session.get(Character, CHARACTER), NOW,
                _flag_off_settings(env), prefer_task_id=old_id,
            )
            session.commit()
        assert _task(env, old_id).status == "active"

        headers = {"Idempotency-Key": reroute_key}
        body = {"character_id": CHARACTER, "location_id": 3}
        first = client.post("/travel/reroute", headers=headers, json=body)
        assert first.status_code == 200, first.text
        result = first.json()
        assert result["task_type"] == "MOVE"
        assert result["status"] == "active"
        assert result["destination_id"] == 3
        assert result["eta_game_minutes"] == 20
        assert result["interrupted_task_id"] == old_id
        new_id = result["task_id"]
        assert new_id != old_id

        old = _task(env, old_id)
        assert old.status == "cancelled"
        assert json.loads(old.parameters)["reason"] == "player_interrupt"
        assert old.ends_at == NOW
        new = _task(env, new_id)
        assert new.status == "active"
        assert json.loads(new.parameters)["path"] == [1, 3]
        assert new.started_at == NOW
        assert new.ends_at == NOW + 20
        with env.factory() as session:
            assert session.get(Character, CHARACTER).location_id == 1
            assert session.query(CharacterTask).count() == 2
            assert session.query(CommandReceipt).filter_by(
                character_id=CHARACTER,
            ).count() == 2

        # Replaying the reroute returns the stored outcome and cannot cancel or
        # enqueue anything a second time.
        replay = client.post("/travel/reroute", headers=headers, json=body)
        assert replay.status_code == 200, replay.text
        assert replay.json() == result
        old_after_replay = _task(env, old_id)
        assert old_after_replay.status == "cancelled"
        assert old_after_replay.ends_at == NOW
        assert old_after_replay.parameters == old.parameters
        new_after_replay = _task(env, new_id)
        assert new_after_replay.status == "active"
        assert new_after_replay.parameters == new.parameters
        with env.factory() as session:
            assert session.get(Character, CHARACTER).location_id == 1
            assert session.query(CharacterTask).count() == 2
            assert session.query(CommandReceipt).filter_by(
                character_id=CHARACTER,
            ).count() == 2


def test_reroute_without_active_move_is_plain_enqueue_and_header_replay(arbiter_env):
    env = arbiter_env
    _seed_world(env)
    key = str(uuid4())
    with _client(env, flag=False) as client:
        quote = _quote(env, client, 2)
        headers = {"Idempotency-Key": key}
        body = {
            "character_id": CHARACTER,
            "location_id": 2,
            "quote_context": quote["quote_context"],
        }
        first = client.post("/travel/reroute", headers=headers, json=body)
        assert first.status_code == 200, first.text
        result = first.json()
        assert result["task_type"] == "MOVE"
        assert result["status"] == "planned"
        assert result["destination_id"] == 2
        assert result["eta_game_minutes"] == 10
        assert result["interrupted_task_id"] is None
        assert json.loads(_task(env, result["task_id"]).parameters)["path"] == [1, 2]

        replay = client.post("/travel/reroute", headers=headers, json=body)
        assert replay.status_code == 200, replay.text
        assert replay.json() == result
        with env.factory() as session:
            assert session.query(CharacterTask).count() == 1
            assert session.query(CommandReceipt).filter_by(
                character_id=CHARACTER, idempotency_key=key,
            ).count() == 1

        # Stale reroute with a fresh key: no changes, fresh quote in body.
        stale_body = {
            "character_id": CHARACTER,
            "location_id": 2,
            "quote_context": {**quote["quote_context"], "price": 3},
        }
        stale = client.post("/travel/reroute", json=stale_body)
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"] == "ROUTE_STALE"
        assert stale.json()["quote"]["price"] == 0
        with env.factory() as session:
            assert session.query(CharacterTask).count() == 1


def test_reroute_non_move_active_task_refuses_without_changes(arbiter_env):
    env = arbiter_env
    _seed_world(env)
    other_id = _seed_active_other(env, "WORK")
    with _client(env, flag=False) as client:
        response = client.post("/travel/reroute", json={
            "character_id": CHARACTER, "location_id": 2,
        })
        assert response.status_code == 409, response.text
        assert response.json() == {"detail": "NOT_INTERRUPTIBLE"}
        assert _task(env, other_id).status == "active"
        with env.factory() as session:
            assert session.query(CharacterTask).count() == 1
