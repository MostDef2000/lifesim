"""RED acceptance tests for #461: explicit player interruption (A04).

The scenarios use the real flag-on ``POST /actions`` route, the real lifecycle
and file-backed SQLite fixtures.  They intentionally fail on the base tree,
where ``interrupt`` is not yet part of the command contract.
"""

from __future__ import annotations

import json

import pytest
from tests.m399.test_takeover_b4 import (
    _joined,
    _seed_task,
    _task,
    _tasks,
    _tick,
    arbiter_env,
    tick_env,
)
from tests.m460.test_chain_settlement import _reason, _seed_shop

from app.actions.lifecycle import (
    _convert_queued_goal,
    activate,
    interrupt_active_task,
    progress_tick,
)
from app.db.models import (
    Account,
    Character,
    CharacterCommandReceipt,
    CharacterGoal,
    CharacterNeeds,
    CharacterTask,
    CharacterTaskAuthority,
    Location,
    LocationLink,
    Organization,
    ResourceBalance,
    Transaction,
    WorldClock,
    WorldEvent,
    WorldObject,
)
from app.economy import open_account
from app.presence.lease import _payload_hash, serialized

__all__ = ["arbiter_env", "tick_env"]

CHARACTER = "owner-a"
INTERRUPT_AT = 110
NEED_NAMES = (
    "hunger",
    "thirst",
    "energy",
    "hygiene",
    "comfort",
    "social",
    "safety",
    "entertainment",
    "privacy",
)


def _set_game_time(env, timestamp):
    with env.factory() as session:
        session.get(WorldClock, env.world_id).game_timestamp = timestamp
        session.commit()


def _seed_active(env, task_type, *, parameters=None, started_at=100, ends_at=580):
    task_id = _seed_task(
        env,
        task_type=task_type,
        status="active",
        source="ai",
        started_at=started_at,
        ends_at=ends_at,
    )
    if parameters is not None:
        with env.factory() as session:
            task = session.get(CharacterTask, task_id)
            task.parameters = json.dumps(parameters)
            session.commit()
    return task_id


def _seed_destination(env):
    """Make a real, reachable MOVE command available to the API validator."""
    with env.factory() as session:
        session.add(Location(
            id=2,
            world_id=env.world_id,
            type="pier",
            name="Interrupt pier",
            capacity=10,
            access_level="public",
        ))
        session.add(LocationLink(
            world_id=env.world_id,
            from_location_id=1,
            to_location_id=2,
            travel_minutes=10,
        ))
        session.commit()


def _seed_drink_prerequisites(env):
    """Provide the community water and well required by DRINK validation."""
    with env.factory() as session:
        well = Location(
            world_id=env.world_id,
            type="well",
            name="Interrupt well",
            capacity=10,
        )
        community = Organization(
            world_id=env.world_id,
            name="Interrupt community",
            type="community",
            location_id=1,
        )
        session.add_all([well, community])
        session.flush()
        session.add(ResourceBalance(
            world_id=env.world_id,
            resource_key="water",
            owner_type="organization",
            owner_id=str(community.id),
            quantity=10.0,
        ))
        session.commit()
        return well.id


def _progress(env, timestamp):
    """Run the real action-progress seam at an exact game timestamp."""
    with env.factory() as session:
        with serialized(session):
            progress_tick(session, env.world_id, timestamp, env.settings)
        session.commit()


def _needs(env):
    with env.factory() as session:
        needs = session.get(CharacterNeeds, CHARACTER)
        return tuple(getattr(needs, name) for name in NEED_NAMES)


def _location(env):
    with env.factory() as session:
        return session.get(Character, CHARACTER).location_id


def _task_snapshot(env, task_id):
    task = _task(env, task_id)
    return (
        task.status,
        task.started_at,
        task.ends_at,
        task.completed_at,
        task.parameters,
    )


def _receipt_count(env):
    with env.factory() as session:
        return session.query(CharacterCommandReceipt).filter_by(
            character_id=CHARACTER,
        ).count()


def _event_count(env, event_type):
    with env.factory() as session:
        return session.query(WorldEvent).filter_by(
            actor_id=CHARACTER,
            event_type=event_type,
        ).count()


def _facts(env):
    """Observable owner state used for zero-mutation assertions."""
    with env.factory() as session:
        character = session.get(Character, CHARACTER)
        needs = session.get(CharacterNeeds, CHARACTER)
        tasks = (
            session.query(CharacterTask)
            .filter_by(character_id=CHARACTER)
            .order_by(CharacterTask.id)
            .all()
        )
        return (
            character.location_id,
            tuple(getattr(needs, name) for name in NEED_NAMES),
            tuple(
                (
                    task.id,
                    task.status,
                    task.started_at,
                    task.ends_at,
                    task.completed_at,
                    task.parameters,
                )
                for task in tasks
            ),
            session.query(CharacterCommandReceipt).filter_by(
                character_id=CHARACTER,
            ).count(),
            session.query(CharacterTaskAuthority).count(),
            session.query(WorldEvent).filter_by(actor_id=CHARACTER).count(),
        )


def _assert_player_interrupt(task):
    # #460 stores cancellation reasons in task parameters.  Accept the
    # terminal_reason spelling too if the implementation exposes it there or
    # as a task attribute; the required reason itself remains exact.
    params = json.loads(task.parameters)
    reason = _reason(task)
    if reason is None:
        reason = params.get("terminal_reason")
    if reason is None:
        reason = getattr(task, "terminal_reason", None)
    assert reason == "player_interrupt"


def _command(epoch, key, *, action_type="SLEEP", params=None, interrupt=True):
    return {
        "character_id": CHARACTER,
        "action_type": action_type,
        "params": {} if params is None else params,
        "expected_epoch": epoch,
        "idempotency_key": key,
        "interrupt": interrupt,
    }


@pytest.mark.parametrize("task_type", ["WORK", "SLEEP"])
def test_interrupt_cancels_active_work_and_restores_exactly_once(tick_env, task_type):
    env = tick_env
    _seed_destination(env)
    old_id = _seed_active(env, task_type)
    _set_game_time(env, INTERRUPT_AT)
    with env.factory() as session:
        needs = session.get(CharacterNeeds, CHARACTER)
        needs.energy = 50.0
        needs.hunger = 50.0
        session.commit()
    before_needs = _needs(env)
    before_completed = _event_count(env, "TASK_COMPLETED")

    with _joined(env) as joined:
        response = joined.client.post(
            "/actions",
            json=_command(
                joined.epoch,
                f"interrupt-{task_type}",
                action_type="MOVE",
                params={"location_id": 2},
            ),
        )

    assert response.status_code == 201, response.text
    new_id = response.json()["task_id"]
    old = _task(env, old_id)
    assert old.status == "cancelled"
    _assert_player_interrupt(old)
    assert json.loads(old.parameters)["restored_until"] == INTERRUPT_AT
    assert _event_count(env, "TASK_COMPLETED") == before_completed

    # WORK has no recovery rate in this fixture; SLEEP restores energy for
    # exactly the ten elapsed game minutes, never for the whole task.
    rate = (
        env.settings.needs.recovery_rates.SLEEP["energy"]
        if task_type == "SLEEP" else 0.0
    )
    after_needs = _needs(env)
    assert after_needs[NEED_NAMES.index("energy")] == pytest.approx(
        before_needs[NEED_NAMES.index("energy")] + 10 * rate
    )

    # Activation of the replacement is allowed to happen on the next real
    # lifecycle pass.  MOVE has no recovery rate, so this also isolates the
    # interrupted task's exactly-once restore from the replacement's effects.
    _progress(env, INTERRUPT_AT)
    assert _task(env, new_id).status == "active"
    old_after_activation = _task_snapshot(env, old_id)
    needs_after_activation = _needs(env)
    _progress(env, INTERRUPT_AT + 1)
    assert _task_snapshot(env, old_id) == old_after_activation
    assert _needs(env) == needs_after_activation
    assert _task(env, old_id).status == "cancelled"
    assert _event_count(env, "TASK_COMPLETED") == before_completed


def test_interrupt_move_is_not_interruptible_and_false_is_busy(tick_env):
    env = tick_env
    old_id = _seed_active(env, "MOVE", ends_at=200)
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        before = _facts(env)
        not_interruptible = joined.client.post(
            "/actions",
            json=_command(joined.epoch, "move-interrupt"),
        )
        assert not_interruptible.status_code == 409, not_interruptible.text
        assert not_interruptible.json()["detail"] == "NOT_INTERRUPTIBLE"
        assert _facts(env) == before

        busy = joined.client.post(
            "/actions",
            json=_command(joined.epoch, "move-busy", interrupt=False),
        )
        assert busy.status_code == 409, busy.text
        assert busy.json()["detail"] == "BUSY"
        assert _facts(env) == before

        # Omitting the new field has the same default-false behavior.
        default_payload = _command(joined.epoch, "move-default-busy")
        del default_payload["interrupt"]
        default_busy = joined.client.post("/actions", json=default_payload)
        assert default_busy.status_code == 409, default_busy.text
        assert default_busy.json()["detail"] == "BUSY"
        assert _facts(env) == before

    assert _task(env, old_id).status == "active"


def test_invalid_interrupt_command_refuses_before_cancellation(tick_env):
    env = tick_env
    old_id = _seed_active(env, "WORK")
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        before = _task_snapshot(env, old_id)
        invalid = joined.client.post(
            "/actions",
            json=_command(
                joined.epoch,
                "invalid-interrupt",
                action_type="MOVE",
                params={},
            ),
        )
        assert invalid.status_code == 422, invalid.text
        assert _task_snapshot(env, old_id) == before
        assert len(_tasks(env)) == 1

        # A valid command after the refusal must still be able to interrupt;
        # this also keeps the RED test from passing on the base's busy path.
        valid = joined.client.post(
            "/actions",
            json=_command(joined.epoch, "valid-after-invalid"),
        )
        assert valid.status_code == 201, valid.text
        assert _task(env, old_id).status == "cancelled"
        _assert_player_interrupt(_task(env, old_id))
        assert len(_tasks(env)) == 2


def test_interrupt_replay_is_idempotent_and_flag_flip_conflicts(tick_env):
    env = tick_env
    _seed_destination(env)
    old_id = _seed_active(env, "SLEEP")
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        payload = _command(
            joined.epoch,
            "replay-interrupt",
            action_type="MOVE",
            params={"location_id": 2},
        )
        first = joined.client.post("/actions", json=payload)
        assert first.status_code == 201, first.text
        new_id = first.json()["task_id"]
        old_after_first = _task_snapshot(env, old_id)
        needs_after_first = _needs(env)
        task_count = len(_tasks(env))
        receipt_count = _receipt_count(env)

        replay = joined.client.post("/actions", json=payload)
        assert replay.status_code in (200, 201), replay.text
        assert replay.json() == first.json()
        assert _task_snapshot(env, old_id) == old_after_first
        assert _needs(env) == needs_after_first
        assert len(_tasks(env)) == task_count
        assert _receipt_count(env) == receipt_count

        # The replacement may activate, but the cancelled old task must not
        # be resurrected or restored a second time by later ticks/replays.
        _progress(env, INTERRUPT_AT + 1)
        assert _task(env, new_id).status == "active"
        old_after_tick = _task_snapshot(env, old_id)
        needs_after_tick = _needs(env)
        replay_after_tick = joined.client.post("/actions", json=payload)
        assert replay_after_tick.status_code in (200, 201), replay_after_tick.text
        assert replay_after_tick.json()["task_id"] == new_id
        assert _task_snapshot(env, old_id) == old_after_tick
        assert _needs(env) == needs_after_tick
        _progress(env, INTERRUPT_AT + 2)
        assert _task(env, old_id).status == "cancelled"
        assert _task_snapshot(env, old_id) == old_after_tick
        assert _needs(env) == needs_after_tick

        conflict = joined.client.post(
            "/actions",
            json={**payload, "interrupt": False},
        )
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["detail"] == "COMMAND_CONFLICT"
        assert _task_snapshot(env, old_id) == old_after_tick
        assert _needs(env) == needs_after_tick
        assert len(_tasks(env)) == task_count
        assert _receipt_count(env) == receipt_count


def test_interrupt_without_active_task_is_normal_and_hashed(tick_env):
    env = tick_env
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        assert not [task for task in _tasks(env) if task.status == "active"]
        payload = _command(joined.epoch, "idle-interrupt")
        first = joined.client.post("/actions", json=payload)
        assert first.status_code == 201, first.text
        task_id = first.json()["task_id"]

        # A normal command still goes through the ordinary tick activation.
        _tick(env)
        assert _task(env, task_id).status == "active"
        replay = joined.client.post("/actions", json=payload)
        assert replay.status_code in (200, 201), replay.text
        assert replay.json()["task_id"] == task_id

        # interrupt is part of the stable receipt payload, not an ignored
        # extra field: flipping only this bit must conflict with the receipt.
        conflict = joined.client.post(
            "/actions",
            json={**payload, "interrupt": False},
        )
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["detail"] == "COMMAND_CONFLICT"
        assert len(_tasks(env)) == 1
        assert _receipt_count(env) == 1


def test_interrupt_eat_withholds_completion_only_effects(tick_env):
    env = tick_env
    with env.factory() as session:
        food = WorldObject(
            world_id=env.world_id,
            object_type="food_bread",
            owner_character_id=CHARACTER,
            location_id=1,
            quantity=2,
            object_metadata="{}",
        )
        session.add(food)
        session.flush()
        food_id = food.id
        needs = session.get(CharacterNeeds, CHARACTER)
        needs.hunger = 50.0
        needs.energy = 50.0
        session.commit()
    old_id = _seed_active(
        env,
        "EAT",
        parameters={"object_id": food_id},
        ends_at=115,
    )
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        before_consumed = _event_count(env, "ITEM_CONSUMED")
        before_completed = _event_count(env, "TASK_COMPLETED")
        response = joined.client.post(
            "/actions",
            json=_command(joined.epoch, "interrupt-eat"),
        )
        assert response.status_code == 201, response.text

    old = _task(env, old_id)
    assert old.status == "cancelled"
    _assert_player_interrupt(old)
    with env.factory() as session:
        assert session.get(WorldObject, food_id).quantity == 2
        needs = session.get(CharacterNeeds, CHARACTER)
        rate = env.settings.needs.recovery_rates.EAT["hunger"]
        assert needs.hunger == pytest.approx(50 + 10 * rate)
    assert _event_count(env, "ITEM_CONSUMED") == before_consumed
    assert _event_count(env, "TASK_COMPLETED") == before_completed


def test_invalid_replacement_params_cannot_commit_cancellation(tick_env):
    env = tick_env
    _seed_destination(env)
    old_id = _seed_active(env, "SLEEP")
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        before = _facts(env)
        response = joined.client.post(
            "/actions",
            json=_command(
                joined.epoch,
                "invalid-replacement-params",
                action_type="MOVE",
                params={"location_id": 2, "total_minutes": "not-a-number"},
            ),
        )
        assert response.status_code in (201, 422), response.text
        if response.status_code == 422:
            # A refused replacement must leave the running task and all
            # observable state untouched, including its restore marker.
            assert _facts(env) == before
            assert len(_tasks(env)) == 1
            return

        new_id = response.json()["task_id"]
        persisted_params = json.loads(_task(env, new_id).parameters)
        # On the unfixed tree this tick raises while adding the poisoned
        # string duration to the timestamp, after SLEEP was cancelled.
        _progress(env, INTERRUPT_AT)
        assert _task(env, new_id).status == "active"
        assert persisted_params["path"] == [1, 2]
        assert persisted_params["from"] == 1
        assert persisted_params["total_minutes"] == 10
        assert isinstance(persisted_params["total_minutes"], int)
        old = _task(env, old_id)
        assert old.status == "cancelled"
        _assert_player_interrupt(old)


def test_interrupt_replay_returns_original_snapshot_after_completion(tick_env):
    env = tick_env
    _seed_destination(env)
    _seed_active(env, "WORK")
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        payload = _command(
            joined.epoch,
            "replay-original-snapshot",
            action_type="MOVE",
            params={"location_id": 2},
        )
        first = joined.client.post("/actions", json=payload)
        assert first.status_code == 201, first.text
        first_body = first.json()
        new_id = first_body["task_id"]

        _progress(env, INTERRUPT_AT)
        assert _task(env, new_id).status == "active"
        _progress(env, INTERRUPT_AT + 10)
        assert _task(env, new_id).status == "completed"

        replay = joined.client.post("/actions", json=payload)
        assert replay.status_code in (200, 201), replay.text
        # The receipt stores the original response snapshot, not the task's
        # current (now completed) status.
        assert replay.json() == first_body
        assert _task(env, new_id).status == "completed"


def test_interrupt_replacement_precedes_existing_planned_command(tick_env):
    env = tick_env
    well_id = _seed_drink_prerequisites(env)
    old_id = _seed_active(env, "WORK")
    with env.factory() as session:
        # Both the replacement and the older planned EAT are valid at the
        # well; precedence must not depend on an invalid remote activation.
        session.get(Character, CHARACTER).location_id = well_id
        food = WorldObject(
            world_id=env.world_id,
            object_type="food_bread",
            owner_character_id=CHARACTER,
            location_id=well_id,
            quantity=2,
            object_metadata="{}",
        )
        session.add(food)
        session.flush()
        food_id = food.id
        session.commit()
    eat_id = _seed_task(
        env, task_type="EAT", status="planned", source="player",
    )
    with env.factory() as session:
        eat = session.get(CharacterTask, eat_id)
        eat.parameters = json.dumps({"object_id": food_id})
        session.commit()
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        response = joined.client.post(
            "/actions",
            json=_command(
                joined.epoch,
                "replacement-drink",
                action_type="DRINK",
            ),
        )
        assert response.status_code == 201, response.text
        drink_id = response.json()["task_id"]

    _progress(env, INTERRUPT_AT)
    drink = _task(env, drink_id)
    assert drink.task_type == "DRINK"
    assert drink.status == "active"
    assert _task(env, eat_id).status == "planned"
    assert _task(env, old_id).status == "cancelled"


def test_interrupt_due_sleep_is_busy_and_untouched(tick_env):
    env = tick_env
    old_id = _seed_active(env, "SLEEP", ends_at=INTERRUPT_AT)
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        before = _facts(env)
        response = joined.client.post(
            "/actions",
            json=_command(joined.epoch, "interrupt-due-sleep"),
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == "BUSY"
        assert _facts(env) == before

    assert _task(env, old_id).status == "active"


def test_interrupt_sleep_restores_only_to_interrupt_time(tick_env):
    env = tick_env
    _seed_destination(env)
    old_id = _seed_active(env, "SLEEP", ends_at=INTERRUPT_AT + 1)
    _set_game_time(env, INTERRUPT_AT)
    before_needs = _needs(env)

    with _joined(env) as joined:
        response = joined.client.post(
            "/actions",
            json=_command(
                joined.epoch,
                "interrupt-sleep-before-due",
                action_type="MOVE",
                params={"location_id": 2},
            ),
        )
        assert response.status_code == 201, response.text

    old = _task(env, old_id)
    assert old.status == "cancelled"
    _assert_player_interrupt(old)
    params = json.loads(old.parameters)
    assert params["restored_until"] == INTERRUPT_AT
    assert old.ends_at == INTERRUPT_AT
    rate = env.settings.needs.recovery_rates.SLEEP["energy"]
    energy_index = NEED_NAMES.index("energy")
    assert _needs(env)[energy_index] == pytest.approx(
        before_needs[energy_index] + 10 * rate
    )


def test_interrupt_idle_is_allowed(tick_env):
    env = tick_env
    _seed_destination(env)
    old_id = _seed_active(env, "IDLE")
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        response = joined.client.post(
            "/actions",
            json=_command(
                joined.epoch,
                "interrupt-idle",
                action_type="MOVE",
                params={"location_id": 2},
            ),
        )
        assert response.status_code == 201, response.text
        new_id = response.json()["task_id"]

    old = _task(env, old_id)
    assert old.status == "cancelled"
    _assert_player_interrupt(old)
    _progress(env, INTERRUPT_AT)
    assert _task(env, new_id).status == "active"


def test_interrupt_replacement_move_prerequisite_precedes_drink(tick_env):
    env = tick_env
    well_id = _seed_drink_prerequisites(env)
    with env.factory() as session:
        session.add(LocationLink(
            world_id=env.world_id,
            from_location_id=1,
            to_location_id=well_id,
            travel_minutes=10,
        ))
        session.commit()
    old_id = _seed_active(env, "WORK")
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        response = joined.client.post(
            "/actions",
            json=_command(
                joined.epoch,
                "interrupt-drink-with-move",
                action_type="DRINK",
            ),
        )
        assert response.status_code == 201, response.text

    tasks = _tasks(env)
    move = next((task for task in tasks if task.task_type == "MOVE"), None)
    drink = next((task for task in tasks if task.task_type == "DRINK"), None)
    assert move is not None
    assert drink is not None
    assert move.status == "active"
    assert drink.status == "planned"
    assert drink.id > move.id
    assert _task(env, old_id).status == "cancelled"
    assert _location(env) == 1

    # The interrupt and an ordinary lifecycle pass do not move the character;
    # only completion of the prerequisite MOVE changes the location.
    _progress(env, INTERRUPT_AT)
    assert _task(env, move.id).status == "active"
    assert _task(env, drink.id).status == "planned"
    assert _location(env) == 1

    _progress(env, INTERRUPT_AT + 10)
    assert _task(env, move.id).status == "completed"
    assert _task(env, drink.id).status == "active"
    assert _location(env) == well_id


def test_interrupt_prisoned_character_is_busy_and_untouched(tick_env):
    env = tick_env
    old_id = _seed_active(
        env, "WORK", parameters={"restored_until": 100},
    )
    _set_game_time(env, INTERRUPT_AT)
    with env.factory() as session:
        character = session.get(Character, CHARACTER)
        character.prison_until_day = INTERRUPT_AT // 1440 + 1
        session.commit()

    with _joined(env) as joined:
        before = _facts(env)
        response = joined.client.post(
            "/actions",
            json=_command(
                joined.epoch,
                "interrupt-while-prisoned",
                action_type="SLEEP",
            ),
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == "BUSY"
        assert _facts(env) == before

    assert _task(env, old_id).status == "active"
    assert len(_tasks(env)) == 1
    assert json.loads(_task(env, old_id).parameters)["restored_until"] == 100


def test_legacy_receipt_replay_without_interrupt_field(tick_env):
    env = tick_env
    existing_id = _seed_task(
        env,
        task_type="WORK",
        status="completed",
        source="player",
        started_at=100,
        ends_at=110,
        completed_at=110,
    )
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        payload = _command(
            joined.epoch, "legacy-replay", action_type="SLEEP",
        )
        del payload["interrupt"]
        legacy_payload = {
            "route": "actions",
            "character_id": CHARACTER,
            "action_type": payload["action_type"],
            "params": payload["params"],
        }
        with env.factory() as session:
            session.add(CharacterCommandReceipt(
                character_id=CHARACTER,
                owner_id=env.owner_id,
                session_generation=env.owner.session_generation,
                authority_epoch=joined.epoch,
                idempotency_key=payload["idempotency_key"],
                payload_hash=_payload_hash(legacy_payload),
                outcome_json=json.dumps({"task_id": existing_id}),
                created_at=env.clock.utc,
            ))
            session.commit()

        replay = joined.client.post("/actions", json=payload)
        assert replay.status_code == 201, replay.text
        assert replay.json() == {
            "task_id": existing_id,
            "task_type": "WORK",
            "status": "completed",
        }
        assert len(_tasks(env)) == 1
        assert _receipt_count(env) == 1


def _seed_reachable_drink_well(env):
    """Seed DRINK prerequisites and a route from the fixture origin."""
    well_id = _seed_drink_prerequisites(env)
    with env.factory() as session:
        session.add(LocationLink(
            world_id=env.world_id,
            from_location_id=1,
            to_location_id=well_id,
            travel_minutes=10,
        ))
        session.commit()
    return well_id


def test_interrupt_unreachable_drink_prerequisite_refuses_without_cancellation(tick_env):
    env = tick_env
    # Deliberately add no LocationLink: DRINK validates, but its well is
    # disconnected from the character's current location.
    _seed_drink_prerequisites(env)
    old_id = _seed_active(env, "WORK")
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        before = _facts(env)
        response = joined.client.post(
            "/actions",
            json=_command(
                joined.epoch,
                "interrupt-unreachable-drink",
                action_type="DRINK",
            ),
        )
        assert response.status_code == 422, response.text
        assert response.json()["detail"].startswith("action not possible")
        # _facts includes WORK's parameters, including restored_until.
        assert _facts(env) == before
        assert len(_tasks(env)) == 1

    assert _task(env, old_id).status == "active"


def test_interrupt_cancelled_move_cancels_linked_drink(tick_env):
    env = tick_env
    _seed_reachable_drink_well(env)
    old_id = _seed_active(env, "WORK")
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        response = joined.client.post(
            "/actions",
            json=_command(
                joined.epoch,
                "interrupt-cancelled-move-drink",
                action_type="DRINK",
            ),
        )
        assert response.status_code == 201, response.text
        drink_id = response.json()["task_id"]

    tasks = _tasks(env)
    move = next((task for task in tasks if task.task_type == "MOVE"), None)
    assert move is not None
    drink = _task(env, drink_id)
    assert move.status == "active"
    assert drink.status == "planned"
    assert drink.started_at is None
    assert _task(env, old_id).status == "cancelled"

    # Cancel only the prerequisite root.  The next lifecycle pass must settle
    # its dependent rather than activating DRINK from the old location.
    with env.factory() as session:
        move = session.get(CharacterTask, move.id)
        move.status = "cancelled"
        move.ends_at = INTERRUPT_AT
        session.commit()

    assert _task(env, drink_id).status == "planned"
    _progress(env, INTERRUPT_AT)
    drink = _task(env, drink_id)
    assert drink.status == "cancelled"
    assert drink.started_at is None
    assert _reason(drink) == "prerequisite_cancelled"


def test_interrupt_completed_move_prioritizes_drink_over_older_eat(tick_env):
    env = tick_env
    well_id = _seed_reachable_drink_well(env)
    old_id = _seed_active(env, "WORK")
    with env.factory() as session:
        food = WorldObject(
            world_id=env.world_id,
            object_type="food_bread",
            owner_character_id=CHARACTER,
            location_id=well_id,
            quantity=2,
            object_metadata="{}",
        )
        session.add(food)
        session.flush()
        food_id = food.id
        session.commit()
    eat_id = _seed_task(
        env, task_type="EAT", status="planned", source="player",
    )
    with env.factory() as session:
        eat = session.get(CharacterTask, eat_id)
        eat.parameters = json.dumps({"object_id": food_id})
        session.commit()
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        response = joined.client.post(
            "/actions",
            json=_command(
                joined.epoch,
                "interrupt-completed-move-drink",
                action_type="DRINK",
            ),
        )
        assert response.status_code == 201, response.text
        drink_id = response.json()["task_id"]

    tasks = _tasks(env)
    move = next((task for task in tasks if task.task_type == "MOVE"), None)
    assert move is not None
    assert eat_id < move.id
    assert move.status == "active"
    assert _task(env, drink_id).status == "planned"
    assert _task(env, eat_id).status == "planned"

    _progress(env, INTERRUPT_AT + 10)
    assert _task(env, move.id).status == "completed"
    assert _task(env, drink_id).status == "active"
    assert _task(env, eat_id).status == "planned"
    assert _location(env) == well_id
    assert _task(env, old_id).status == "cancelled"


@pytest.mark.parametrize("interrupt", ["false", 1], ids=["string-false", "integer-one"])
def test_interrupt_requires_json_true(tick_env, interrupt):
    env = tick_env
    old_id = _seed_active(env, "WORK")
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        before = _facts(env)
        response = joined.client.post(
            "/actions",
            json=_command(
                joined.epoch,
                "non-boolean-interrupt",
                interrupt=interrupt,
            ),
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == "BUSY"
        assert _facts(env) == before
        assert len(_tasks(env)) == 1

    # Successful interrupt tests above use JSON true; these values do not consent.
    assert _task(env, old_id).status == "active"


def test_interrupt_water_depletion_cancels_linked_drink(tick_env):
    env = tick_env
    well_id = _seed_reachable_drink_well(env)
    _seed_active(env, "WORK")
    _set_game_time(env, INTERRUPT_AT)

    with _joined(env) as joined:
        response = joined.client.post(
            "/actions",
            json=_command(
                joined.epoch,
                "interrupt-water-depletion-drink",
                action_type="DRINK",
            ),
        )
        assert response.status_code == 201, response.text
        drink_id = response.json()["task_id"]

    tasks = _tasks(env)
    move = next(task for task in tasks if task.task_type == "MOVE")
    assert move.status == "active"
    assert _task(env, drink_id).status == "planned"
    thirst_index = NEED_NAMES.index("thirst")
    thirst_before = _needs(env)[thirst_index]

    # The command was valid when enqueued, but the shared supply is exhausted
    # while its prerequisite MOVE is still running.
    with env.factory() as session:
        balances = session.query(ResourceBalance).filter_by(
            world_id=env.world_id,
            resource_key="water",
            owner_type="organization",
        ).all()
        assert balances
        for balance in balances:
            balance.quantity = 0.0
        session.commit()

    _progress(env, INTERRUPT_AT + 10)
    assert _task(env, move.id).status == "completed"
    assert _location(env) == well_id
    _progress(env, INTERRUPT_AT + 11)

    drink = _task(env, drink_id)
    assert drink.status == "cancelled"
    assert drink.started_at is None
    assert _reason(drink) in {
        "prerequisite_unavailable", "unavailable_at_activation",
    }, f"DRINK has no prerequisite-unavailable reason: {drink.parameters}"
    assert _needs(env)[thirst_index] == pytest.approx(thirst_before)
    assert _location(env) == well_id


def test_flag_off_completed_move_keeps_legacy_fifo(tick_env):
    env = tick_env
    well_id = _seed_reachable_drink_well(env)
    with env.factory() as session:
        character = session.get(Character, CHARACTER)
        character.control_mode = "DIRECT"
        food = WorldObject(
            world_id=env.world_id,
            object_type="food_bread",
            owner_character_id=CHARACTER,
            location_id=well_id,
            quantity=2,
            object_metadata="{}",
        )
        session.add(food)
        session.flush()
        food_id = food.id
        session.commit()

    # EAT is older than the chained DRINK.  The MOVE is already running, so
    # completing it makes DRINK a ready continuation of its chain.
    eat_id = _seed_task(
        env, task_type="EAT", status="planned", source="player",
    )
    move_id = _seed_task(
        env,
        task_type="MOVE",
        status="active",
        source="need",
        started_at=100,
        ends_at=110,
    )
    drink_id = _seed_task(
        env, task_type="DRINK", status="planned", source="need",
    )
    assert eat_id < drink_id
    with env.factory() as session:
        eat = session.get(CharacterTask, eat_id)
        eat.parameters = json.dumps({"object_id": food_id})
        move = session.get(CharacterTask, move_id)
        move.parameters = json.dumps({
            "path": [1, well_id],
            "total_minutes": 10,
            "from": 1,
            "chain_id": str(move_id),
        })
        drink = session.get(CharacterTask, drink_id)
        drink.parameters = json.dumps({"chain_id": str(move_id)})
        session.commit()

    _set_game_time(env, 110)
    settings = env.settings.model_copy(update={
        "world": env.settings.world.model_copy(
            update={"presence_authority_enabled": False}
        ),
    })
    with env.factory() as session:
        with serialized(session):
            progress_tick(session, env.world_id, 110, settings)
        session.commit()

    assert _task(env, move_id).status == "completed"
    assert _location(env) == well_id
    assert _task(env, eat_id).status == "active"
    assert _task(env, drink_id).status == "planned"
    assert _task(env, drink_id).started_at is None


def test_interrupt_move_eat_rebinds_to_available_food(tick_env):
    env = tick_env
    with env.factory() as session:
        kitchen = Location(
            world_id=env.world_id,
            type="kitchen",
            name="Interrupt rebind kitchen",
            capacity=10,
        )
        community = Organization(
            world_id=env.world_id,
            name="Interrupt rebind community",
            type="community",
            location_id=1,
        )
        session.add_all([kitchen, community])
        session.flush()
        session.add(LocationLink(
            world_id=env.world_id,
            from_location_id=1,
            to_location_id=kitchen.id,
            travel_minutes=10,
        ))
        food_a = WorldObject(
            world_id=env.world_id,
            object_type="food_bread",
            owner_organization_id=community.id,
            location_id=kitchen.id,
            quantity=1,
            object_metadata="{}",
        )
        food_b = WorldObject(
            world_id=env.world_id,
            object_type="food_bread",
            owner_organization_id=community.id,
            location_id=kitchen.id,
            quantity=2,
            object_metadata="{}",
        )
        session.add_all([food_a, food_b])
        session.flush()
        kitchen_id = kitchen.id
        food_a_id = food_a.id
        food_b_id = food_b.id
        session.get(CharacterNeeds, CHARACTER).hunger = 50.0
        session.commit()

    _seed_active(env, "WORK")
    _set_game_time(env, INTERRUPT_AT)
    hunger_before = _needs(env)[NEED_NAMES.index("hunger")]

    with _joined(env) as joined:
        response = joined.client.post(
            "/actions",
            json=_command(
                joined.epoch,
                "interrupt-rebind-eat",
                action_type="EAT",
            ),
        )
        assert response.status_code == 201, response.text
        eat_id = response.json()["task_id"]

    move = next(task for task in _tasks(env) if task.task_type == "MOVE")
    eat = _task(env, eat_id)
    assert move.status == "active"
    assert eat.status == "planned"
    assert json.loads(eat.parameters)["object_id"] == food_a_id

    # The originally validated item disappears while the prerequisite MOVE is
    # running; item B remains available at the destination kitchen.
    with env.factory() as session:
        session.delete(session.get(WorldObject, food_a_id))
        session.commit()
    failures_before = _event_count(env, "TASK_FAILED")

    _progress(env, INTERRUPT_AT + 10)
    assert _task(env, move.id).status == "completed"
    eat = _task(env, eat_id)
    assert eat.status == "active"
    assert eat.started_at is not None
    assert json.loads(eat.parameters)["object_id"] == food_b_id
    assert _location(env) == kitchen_id

    eat_duration = env.settings.actions.EAT.duration_minutes
    _progress(env, eat.ends_at)
    eat = _task(env, eat_id)
    assert eat.status == "completed"
    expected_hunger = min(
        100.0,
        hunger_before
        + eat_duration * env.settings.needs.recovery_rates.EAT["hunger"],
    )
    assert _needs(env)[NEED_NAMES.index("hunger")] == pytest.approx(
        expected_hunger
    )
    with env.factory() as session:
        assert session.get(WorldObject, food_b_id).quantity == 1
        assert session.query(WorldEvent).filter_by(
            actor_id=CHARACTER,
            event_type="ITEM_CONSUMED",
            target_id=str(food_b_id),
        ).count() == 1
    assert _event_count(env, "TASK_FAILED") == failures_before


def test_flag_off_dependent_drink_is_not_revalidated_at_activation(tick_env):
    env = tick_env
    well_id = _seed_reachable_drink_well(env)
    with env.factory() as session:
        session.get(Character, CHARACTER).control_mode = "DIRECT"
        food = WorldObject(
            world_id=env.world_id,
            object_type="food_bread",
            owner_character_id=CHARACTER,
            location_id=well_id,
            quantity=2,
            object_metadata="{}",
        )
        session.add(food)
        session.flush()
        food_id = food.id
        session.commit()

    # EAT is older than the chained DRINK.  The MOVE is already running, so
    # completing it makes DRINK a ready continuation of its chain.
    eat_id = _seed_task(
        env, task_type="EAT", status="planned", source="player",
    )
    move_id = _seed_task(
        env,
        task_type="MOVE",
        status="active",
        source="need",
        started_at=100,
        ends_at=110,
    )
    drink_id = _seed_task(
        env, task_type="DRINK", status="planned", source="need",
    )
    assert eat_id < drink_id
    with env.factory() as session:
        eat = session.get(CharacterTask, eat_id)
        eat.parameters = json.dumps({"object_id": food_id})
        move = session.get(CharacterTask, move_id)
        move.parameters = json.dumps({
            "path": [1, well_id],
            "total_minutes": 10,
            "from": 1,
            "chain_id": str(move_id),
        })
        drink = session.get(CharacterTask, drink_id)
        drink.parameters = json.dumps({"chain_id": str(move_id)})
        balances = session.query(ResourceBalance).filter_by(
            world_id=env.world_id,
            resource_key="water",
            owner_type="organization",
        ).all()
        assert balances
        for balance in balances:
            balance.quantity = 0.0
        session.commit()

    _set_game_time(env, 110)
    settings = env.settings.model_copy(update={
        "world": env.settings.world.model_copy(
            update={"presence_authority_enabled": False}
        ),
    })

    def progress(timestamp):
        with env.factory() as session:
            with serialized(session):
                progress_tick(session, env.world_id, timestamp, settings)
            session.commit()

    progress(110)
    assert _task(env, move_id).status == "completed"
    assert _location(env) == well_id
    assert _task(env, eat_id).status == "active"
    assert _task(env, drink_id).status == "planned"

    # Legacy FIFO finishes EAT before considering DRINK.  With the flag OFF,
    # depletion must not cancel that dependent during activation; the normal
    # completion-time supply check remains a separate concern.
    progress(_task(env, eat_id).ends_at)
    assert _task(env, eat_id).status == "completed"
    drink = _task(env, drink_id)
    assert drink.status == "active"
    assert drink.started_at is not None
    assert _reason(drink) != "prerequisite_unavailable"


def test_interrupt_goal_buy_keeps_exact_item_and_price(tick_env):
    env = tick_env
    bread_price = env.settings.economy.prices["food_bread"]
    item_b_price = bread_price + 5
    settings = env.settings.model_copy(update={
        "economy": env.settings.economy.model_copy(update={
            "prices": {
                **env.settings.economy.prices,
                "food_apple": item_b_price,
            },
        }),
    })
    env.settings = settings
    shop_id, bread_id, _ = _seed_shop(env)

    with env.factory() as session:
        bread = session.get(WorldObject, bread_id)
        organization_id = bread.owner_organization_id
        shop_account = open_account(
            session, env.world_id, "organization", str(organization_id),
        )
        shop_account.balance = 1000
        # Keep bread out of the goal conversion's stock snapshot.  It becomes
        # available while the prerequisite MOVE runs, which is the rebind case.
        bread.quantity = 0
        item_b = WorldObject(
            world_id=env.world_id,
            object_type="food_apple",
            owner_organization_id=organization_id,
            location_id=shop_id,
            condition=100,
            quantity=1,
            object_metadata="{}",
        )
        session.add(item_b)
        session.flush()
        item_b_id = item_b.id
        character = session.get(Character, CHARACTER)
        character.control_mode = "GUIDED"
        goal = CharacterGoal(
            world_id=env.world_id,
            character_id=CHARACTER,
            goal_type="acquire_items",
            params={"item_key": "food_apple"},
            status="queued",
            source_text="buy apple",
            created_at=0,
            updated_at=0,
        )
        session.add(goal)
        session.flush()
        action = _convert_queued_goal(
            session, env.world_id, character, 0, settings,
        )
        assert action is not None, "goal conversion did not create BUY_ITEM"
        buy_id = action.id
        move_id = int(json.loads(action.parameters)["chain_id"])
        goal_id = goal.id
        # DIRECT prevents unrelated autonomous work after the goal completes.
        character.control_mode = "DIRECT"
        session.commit()

    with env.factory() as session:
        account = session.query(Account).filter_by(
            owner_type="character", owner_id=CHARACTER,
        ).one()
        account_id = account.id
        initial_balance = account.balance
        # Bread is now in stock too, with a lower row id and a different price.
        session.get(WorldObject, bread_id).quantity = 1
        session.commit()

    work_id = _seed_active(env, "WORK", started_at=100, ends_at=580)
    _set_game_time(env, INTERRUPT_AT)

    # Use the lifecycle interrupt seam directly: joining presence would take
    # over and cancel this pre-existing goal chain before the regression runs.
    with env.factory() as session:
        with serialized(session):
            character = session.get(Character, CHARACTER)
            interrupt_active_task(
                session, character, session.get(CharacterTask, work_id),
                INTERRUPT_AT, settings,
            )
        session.commit()
    assert _task(env, work_id).status == "cancelled"

    with env.factory() as session:
        with serialized(session):
            move = activate(
                session, session.get(Character, CHARACTER), INTERRUPT_AT, settings,
            )
            assert move is not None
            assert move.id == move_id
            move_end = move.ends_at
        session.commit()
    assert _task(env, move_id).status == "active"
    assert _task(env, buy_id).status == "planned"

    _progress(env, move_end)
    assert _task(env, move_id).status == "completed"
    buy = _task(env, buy_id)
    assert buy.status == "active"
    buy_end = buy.ends_at

    _progress(env, buy_end)
    assert _task(env, move_id).status == "completed"
    assert _task(env, buy_id).status == "completed"

    with env.factory() as session:
        account = session.get(Account, account_id)
        assert account.balance == initial_balance - item_b_price
        purchases = session.query(Transaction).filter_by(
            from_account_id=account_id, reason="PURCHASE",
        ).all()
        assert [transaction.amount for transaction in purchases] == [item_b_price]

        bought_b = session.get(WorldObject, item_b_id)
        assert bought_b.owner_character_id == CHARACTER
        assert bought_b.object_type == "food_apple"
        assert bought_b.quantity == 1
        bread = session.get(WorldObject, bread_id)
        assert bread.owner_character_id is None
        assert bread.quantity == 1

        goal = session.get(CharacterGoal, goal_id)
        assert goal.status == "done"
        assert str(goal.task_id) == str(buy_id)

    buy_params = json.loads(_task(env, buy_id).parameters)
    assert buy_params["object_id"] == item_b_id
    assert buy_params["price"] == item_b_price


def test_interrupt_goal_buy_non_food_keeps_exact_item_and_price(tick_env):
    env = tick_env
    tool_price = 90
    settings = env.settings.model_copy(update={
        "economy": env.settings.economy.model_copy(update={
            "prices": {
                **env.settings.economy.prices,
                "tool_kit": tool_price,
            },
        }),
    })
    env.settings = settings
    shop_id, bread_id, _ = _seed_shop(env)

    with env.factory() as session:
        bread = session.get(WorldObject, bread_id)
        organization_id = bread.owner_organization_id
        shop_account = open_account(
            session, env.world_id, "organization", str(organization_id),
        )
        shop_account.balance = 1000
        # Keep the food decoy out of the goal conversion's stock snapshot.
        bread.quantity = 0
        tool = WorldObject(
            world_id=env.world_id,
            object_type="tool_kit",
            owner_organization_id=organization_id,
            location_id=shop_id,
            condition=100,
            quantity=1,
            object_metadata="{}",
        )
        session.add(tool)
        session.flush()
        tool_id = tool.id
        character = session.get(Character, CHARACTER)
        character.control_mode = "GUIDED"
        goal = CharacterGoal(
            world_id=env.world_id,
            character_id=CHARACTER,
            goal_type="acquire_items",
            params={"item_key": "tool_kit"},
            status="queued",
            source_text="buy tool kit",
            created_at=0,
            updated_at=0,
        )
        session.add(goal)
        session.flush()
        action = _convert_queued_goal(
            session, env.world_id, character, 0, settings,
        )
        assert action is not None, "goal conversion did not create BUY_ITEM"
        buy_id = action.id
        action_params = json.loads(action.parameters)
        move_id = int(action_params["chain_id"])
        assert action_params["object_id"] == tool_id
        assert action_params["price"] == tool_price
        goal_id = goal.id
        account = session.query(Account).filter_by(
            owner_type="character", owner_id=CHARACTER,
        ).one()
        account_id = account.id
        initial_balance = account.balance
        # Bread is now in stock too, with a lower row id and a different price.
        bread.quantity = 1
        # DIRECT prevents unrelated autonomous work after the goal completes.
        character.control_mode = "DIRECT"
        session.commit()

    work_id = _seed_active(env, "WORK", started_at=100, ends_at=580)
    _set_game_time(env, INTERRUPT_AT)

    # Use the lifecycle interrupt seam directly: joining presence would take
    # over and cancel this pre-existing goal chain before the regression runs.
    with env.factory() as session:
        with serialized(session):
            character = session.get(Character, CHARACTER)
            interrupt_active_task(
                session, character, session.get(CharacterTask, work_id),
                INTERRUPT_AT, settings,
            )
        session.commit()
    assert _task(env, work_id).status == "cancelled"

    with env.factory() as session:
        with serialized(session):
            move = activate(
                session, session.get(Character, CHARACTER), INTERRUPT_AT, settings,
            )
            assert move is not None
            assert move.id == move_id
            move_end = move.ends_at
        session.commit()
    assert _task(env, move_id).status == "active"
    assert _task(env, buy_id).status == "planned"

    _progress(env, move_end)
    assert _task(env, move_id).status == "completed"
    buy = _task(env, buy_id)
    assert buy.status == "active", buy.parameters
    buy_end = buy.ends_at

    _progress(env, buy_end)
    assert _task(env, move_id).status == "completed"
    assert _task(env, buy_id).status == "completed"

    with env.factory() as session:
        account = session.get(Account, account_id)
        assert account.balance == initial_balance - tool_price
        purchases = session.query(Transaction).filter_by(
            from_account_id=account_id, reason="PURCHASE",
        ).all()
        assert [transaction.amount for transaction in purchases] == [tool_price]

        bought_tool = session.get(WorldObject, tool_id)
        assert bought_tool.owner_character_id == CHARACTER
        assert bought_tool.object_type == "tool_kit"
        assert bought_tool.quantity == 1
        bread = session.get(WorldObject, bread_id)
        assert bread.owner_character_id is None
        assert bread.quantity == 1

        goal = session.get(CharacterGoal, goal_id)
        assert goal.status == "done"
        assert str(goal.task_id) == str(buy_id)

    buy_params = json.loads(_task(env, buy_id).parameters)
    assert buy_params["object_id"] == tool_id
    assert buy_params["price"] == tool_price
