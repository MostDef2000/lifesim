"""Acceptance tests for #460 (A06) dependency-chain settlement.

The lifecycle writers stamp ``chain_id`` into task parameters.  The main
scenarios use those real writer-produced links; authority rows are used only
in the dedicated precedence test below.
"""

from __future__ import annotations

import json

import pytest
from tests.m399.test_takeover_b4 import (
    _authority_body,
    _joined,
    _task,
    _tasks,
    _tick,
    arbiter_env,
    tick_env,
)
from tests.m400.test_wish_activation import (
    _accept,
    _join,
    _propose,
    wish_env,
)

from app.actions.lifecycle import (
    WISH_STATUS_CANCELLED,
    _advance_character,
    _convert_queued_goal,
    _enqueue_decision,
    activate,
    cancel_chain_for_task,
    enqueue_task,
)
from app.db.models import (
    Character,
    CharacterGoal,
    CharacterNeeds,
    CharacterTask,
    CharacterTaskAuthority,
    CharacterWish,
    Location,
    LocationLink,
    Organization,
    WorldObject,
)
from app.economy import open_account

__all__ = ["arbiter_env", "tick_env", "wish_env"]


def _seed_shop(env):
    """Add a reachable shop, stock, and a funded character account."""
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        origin_id = character.location_id
        shop = Location(
            id=2,
            world_id=env.world_id,
            type="shop",
            name="Chain shop",
            capacity=20,
        )
        organization = Organization(
            id=1,
            world_id=env.world_id,
            name="Chain shop organization",
            type="business",
            location_id=shop.id,
        )
        session.add_all([shop, organization])
        session.flush()
        session.add(LocationLink(
            world_id=env.world_id,
            from_location_id=origin_id,
            to_location_id=shop.id,
            travel_minutes=5,
        ))
        stock = WorldObject(
            world_id=env.world_id,
            object_type="food_bread",
            owner_organization_id=organization.id,
            location_id=shop.id,
            condition=100,
            quantity=1,
            object_metadata="{}",
        )
        session.add(stock)
        session.flush()
        account = open_account(
            session, env.world_id, "character", env.character_id,
        )
        account.balance = 100
        session.commit()
        return shop.id, stock.id, origin_id


def _assert_writer_linked(tasks, action_type="BUY_ITEM"):
    """The real enqueue/conversion writers must link both steps by parameters."""
    assert [task.task_type for task in tasks] == ["MOVE", action_type]
    chain_id = str(tasks[0].id)
    for task in tasks:
        assert json.loads(task.parameters).get("chain_id") == chain_id, (
            f"task {task.id} has no writer-stamped chain id: {task.parameters}"
        )


def _make_goal_chain(env, *, control_mode="GUIDED"):
    _seed_shop(env)
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        character.control_mode = control_mode
        goal = CharacterGoal(
            world_id=env.world_id,
            character_id=env.character_id,
            goal_type="acquire_items",
            params={"item_key": "food_bread"},
            status="queued",
            source_text="buy bread",
            created_at=0,
            updated_at=0,
        )
        session.add(goal)
        session.flush()
        action = _convert_queued_goal(
            session, env.world_id, character, 0, env.settings,
        )
        assert action is not None, "goal conversion did not create an action"
        tasks = (
            session.query(CharacterTask)
            .filter_by(character_id=env.character_id)
            .order_by(CharacterTask.id)
            .all()
        )
        _assert_writer_linked(tasks)
        session.commit()
        return goal.id, tasks[0].id, action.id


def _make_decision_chain(
    env, *, cancel_root=False, action_type="BUY_ITEM", params=None,
):
    shop_id, object_id, origin_id = _seed_shop(env)
    if params is None:
        params = {"object_id": object_id, "price": 2}
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        # DIRECT prevents an unrelated autonomous decision after the dependent
        # step is correctly refused; the pair itself is made by the real path.
        character.control_mode = "DIRECT"
        _enqueue_decision(
            session,
            env.world_id,
            character,
            action_type,
            params,
            shop_id,
            0,
            env.settings,
        )
        tasks = (
            session.query(CharacterTask)
            .filter_by(character_id=env.character_id)
            .order_by(CharacterTask.id)
            .all()
        )
        _assert_writer_linked(tasks, action_type)
        root = tasks[0]
        if cancel_root:
            root.status = "cancelled"
            root.ends_at = 0
            root.completed_at = 0
        session.commit()
        return root.id, tasks[1].id, origin_id


def _reason(task):
    return json.loads(task.parameters).get("reason")


def _assert_takeover_cancelled(env, move_id, action_id):
    """Both unstarted steps must have the exact takeover terminal outcome."""
    rows = {row.id: row for row in _tasks(env)}
    for task_id in (move_id, action_id):
        row = rows[task_id]
        assert row.status == "cancelled", (
            f"task {task_id} was not settled on takeover: {row.status}"
        )
        assert _reason(row) == "takeover", (
            f"task {task_id} has no takeover reason: {row.parameters}"
        )
        assert row.started_at is None, f"task {task_id} was started"
    return rows


def _assert_goal_queued(env, goal_id):
    with env.factory() as session:
        goal = session.get(CharacterGoal, goal_id)
        assert (goal.status, goal.task_id) == ("queued", None), (
            f"goal was left falsely active with a dead task: "
            f"{(goal.status, goal.task_id)}"
        )


def test_takeover_settles_linked_goal_chain(tick_env):
    env = tick_env
    goal_id, move_id, action_id = _make_goal_chain(env)

    # Sanity-check the genuine pre-takeover chain before joining presence.
    assert _task(env, move_id).status == "planned"
    assert _task(env, action_id).status == "planned"
    with env.factory() as session:
        goal = session.get(CharacterGoal, goal_id)
        assert goal.status == "active"
        assert goal.task_id is not None

    with _joined(env):
        _tick(env)
        rows = _assert_takeover_cancelled(env, move_id, action_id)
        assert not [
            row for row in rows.values()
            if row.source in {"ai", "goal"} and row.status == "active"
        ], "a planned AI/goal step activated while the owner is PRESENT"
        _assert_goal_queued(env, goal_id)

        before_second_tick = set(rows)
        _tick(env)
        after_second_tick = _tasks(env)
        new_ai_rows = [
            row for row in after_second_tick
            if row.id not in before_second_tick
            and row.source in {"ai", "goal", "need", "utility"}
        ]
        assert not new_ai_rows, (
            f"second PRESENT tick created new AI work: {new_ai_rows}"
        )


def test_takeover_settles_linked_decision_chain(tick_env):
    env = tick_env
    move_id, action_id, _ = _make_decision_chain(env)

    with _joined(env):
        _tick(env)
        _assert_takeover_cancelled(env, move_id, action_id)


def test_authority_chain_id_precedes_parameter_chain_id(tick_env):
    """An authority row's chain id wins over the parameters mirror."""
    env = tick_env
    move_id, action_id, _ = _make_decision_chain(env)
    authority_chain_id = "authority-chain"

    with env.factory() as session:
        move = session.get(CharacterTask, move_id)
        action = session.get(CharacterTask, action_id)
        parameter_chain_id = json.loads(move.parameters)["chain_id"]
        assert parameter_chain_id != authority_chain_id
        for task in (move, action):
            session.add(CharacterTaskAuthority(
                task_id=task.id,
                character_id=env.character_id,
                authority_epoch=1,
                chain_id=authority_chain_id,
                source=task.source,
                created_at=0.0,
            ))

        # This row belongs to the authority chain only through its parameters.
        # If parameters incorrectly override authority, it will not be cancelled.
        decoy = CharacterTask(
            character_id=env.character_id,
            priority=0,
            task_type="IDLE",
            status="planned",
            source="need",
            parameters=json.dumps({"chain_id": authority_chain_id}),
            created_at=0,
        )
        session.add(decoy)
        session.flush()
        decoy_id = decoy.id
        cancel_chain_for_task(session, move, "takeover", 0)
        session.commit()

    rows = {row.id: row for row in _tasks(env)}
    assert rows[move_id].status == "cancelled"
    assert rows[action_id].status == "cancelled"
    assert rows[decoy_id].status == "cancelled", (
        "parameter chain id overrode the authority chain id"
    )


def test_join_leave_without_tick_settles_goal_chain(tick_env):
    env = tick_env
    # DIRECT keeps the ABSENT tick from converting the requeued goal into a
    # new chain; the original chain's settlement is the behavior under test.
    goal_id, move_id, action_id = _make_goal_chain(env, control_mode="DIRECT")

    with _joined(env) as joined:
        # Join itself, not a subsequent tick, must perform settlement.
        _assert_takeover_cancelled(env, move_id, action_id)
        _assert_goal_queued(env, goal_id)
        response = joined.client.post(
            "/presence/leave", json=_authority_body(joined.epoch),
        )
        assert response.status_code == 200, response.text

    # No tick occurred between join and leave.  The ABSENT tick must not
    # resurrect or activate the dependent step.
    _tick(env)
    rows = _assert_takeover_cancelled(env, move_id, action_id)
    assert rows[action_id].started_at is None
    _assert_goal_queued(env, goal_id)


def test_activation_revalidates_cancelled_prerequisite(tick_env):
    env = tick_env
    move_id, action_id, origin_id = _make_decision_chain(env, cancel_root=True)

    # No join in this scenario: the owner remains ABSENT.
    _tick(env)
    rows = {row.id: row for row in _tasks(env)}
    assert rows[move_id].status == "cancelled", "the root MOVE was resurrected"
    dependent = rows[action_id]
    assert dependent.status == "cancelled", (
        f"dependent action activated without its prerequisite: "
        f"{dependent.status}, {dependent.parameters}"
    )
    assert dependent.started_at is None, "dependent action has a start timestamp"
    assert _reason(dependent), (
        f"dependent action was skipped without a recorded reason: "
        f"{dependent.parameters}"
    )
    with env.factory() as session:
        assert session.get(Character, env.character_id).location_id == origin_id


def test_activation_failed_prerequisite_cancels_dependent_and_advances(tick_env):
    env = tick_env
    move_id, action_id, _ = _make_decision_chain(env)

    with env.factory() as session:
        character = session.get(Character, env.character_id)
        root = session.get(CharacterTask, move_id)
        root.status = "failed"
        next_task = enqueue_task(
            session, env.world_id, character, "WORK", "need", {}, 0, env.settings,
        )
        assert next_task is not None
        next_id = next_task.id
        activated = activate(session, character, 10, env.settings)
        session.commit()

    assert activated is not None
    assert activated.id == next_id, "activation did not advance past the dependent"
    rows = {row.id: row for row in _tasks(env)}
    dependent = rows[action_id]
    assert dependent.status == "cancelled"
    assert _reason(dependent), (
        f"dependent action was skipped without a recorded reason: "
        f"{dependent.parameters}"
    )
    assert dependent.started_at is None
    assert rows[next_id].status == "active"
    assert rows[next_id].started_at == 10


def test_activation_completed_prerequisite_allows_dependent(tick_env):
    env = tick_env
    move_id, action_id, _ = _make_decision_chain(env)

    with env.factory() as session:
        character = session.get(Character, env.character_id)
        root = session.get(CharacterTask, move_id)
        root.status = "completed"
        root.ends_at = 0
        root.completed_at = 0
        character.location_id = json.loads(root.parameters)["path"][-1]
        activated = activate(session, character, 10, env.settings)
        session.commit()

    assert activated is not None
    assert activated.id == action_id
    dependent = _task(env, action_id)
    assert dependent.status == "active"
    assert dependent.started_at == 10


def test_takeover_settles_move_work_chain(tick_env):
    env = tick_env
    move_id, work_id, _ = _make_decision_chain(
        env, action_type="WORK", params={},
    )
    assert _task(env, move_id).status == "planned"
    assert _task(env, work_id).status == "planned"

    with _joined(env):
        _tick(env)
        # WORK is not independently takeover-cancelled: it must be settled
        # through the writer-stamped MOVE -> WORK chain linkage.
        _assert_takeover_cancelled(env, move_id, work_id)


@pytest.mark.parametrize("case", ["forged", "dict", "list", "bool"])
def test_player_params_chain_id_is_ignored(tick_env, case):
    env = tick_env
    object_id = _seed_shop(env)[1]
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        # Keep an incorrectly cancelled dependent from being replaced by an
        # unrelated autonomous decision during the ABSENT tick.
        character.control_mode = "DIRECT"
        root = CharacterTask(
            character_id=env.character_id,
            priority=0,
            task_type="MOVE",
            status="cancelled",
            source="need",
            parameters=json.dumps({}),
            created_at=0,
            ends_at=0,
            completed_at=0,
        )
        session.add(root)
        session.flush()
        if case == "forged":
            chain_id = str(root.id)
        elif case == "dict":
            chain_id = {"root": str(root.id)}
        elif case == "list":
            chain_id = [str(root.id)]
        else:
            chain_id = True
        dependent = CharacterTask(
            character_id=env.character_id,
            priority=0,
            task_type="BUY_ITEM",
            status="planned",
            source="player",
            parameters=json.dumps({
                "chain_id": chain_id,
                "object_id": object_id,
                "price": 2,
            }),
            created_at=0,
        )
        session.add(dependent)
        session.commit()
        root_id = root.id
        dependent_id = dependent.id

    # No join: the owner remains ABSENT for this tick.
    _tick(env)

    assert _task(env, root_id).status == "cancelled"
    dependent = _task(env, dependent_id)
    assert dependent.status == "active", (
        f"player chain metadata was honored ({case}): "
        f"{dependent.status}, {dependent.parameters}"
    )
    assert dependent.started_at is not None


def test_need_corrupt_parameters_are_settled_and_tick_advances(tick_env):
    env = tick_env
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        # Do not let an unrelated autonomous decision obscure the queue's
        # progress after the malformed task is settled.
        character.control_mode = "DIRECT"
        corrupt = CharacterTask(
            character_id=env.character_id,
            priority=0,
            task_type="WORK",
            status="planned",
            source="need",
            parameters="not json{{{",
            created_at=0,
        )
        following = CharacterTask(
            character_id=env.character_id,
            priority=0,
            task_type="WORK",
            status="planned",
            source="need",
            parameters=json.dumps({}),
            created_at=0,
        )
        session.add_all([corrupt, following])
        session.commit()
        corrupt_id = corrupt.id
        following_id = following.id

    # No join: the owner remains ABSENT for this tick.
    _tick(env)

    corrupt = _task(env, corrupt_id)
    assert corrupt.status == "cancelled"
    assert corrupt.started_at is None
    assert _reason(corrupt), (
        f"corrupt parameters were not replaced with a recorded reason: "
        f"{corrupt.parameters}"
    )
    following = _task(env, following_id)
    assert following.status == "active"
    assert following.started_at is not None


@pytest.mark.parametrize("chain_id", ["9" * 30, 2**63])
def test_need_oversized_chain_id_is_not_a_dependency(tick_env, chain_id):
    env = tick_env
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        character.control_mode = "DIRECT"
        root = CharacterTask(
            character_id=env.character_id,
            priority=0,
            task_type="MOVE",
            status="cancelled",
            source="need",
            parameters=json.dumps({}),
            created_at=0,
            ends_at=0,
            completed_at=0,
        )
        session.add(root)
        session.flush()
        dependent = CharacterTask(
            character_id=env.character_id,
            priority=0,
            task_type="WORK",
            status="planned",
            source="need",
            parameters=json.dumps({"chain_id": chain_id}),
            created_at=0,
        )
        # A same-chain bystander makes an accidental grouping cancellation
        # observable instead of merely checking the malformed row itself.
        bystander = CharacterTask(
            character_id=env.character_id,
            priority=0,
            task_type="WORK",
            status="planned",
            source="need",
            parameters=json.dumps({"chain_id": chain_id}),
            created_at=0,
        )
        session.add_all([dependent, bystander])
        session.commit()
        root_id = root.id
        dependent_id = dependent.id
        bystander_id = bystander.id

    # No join: the owner remains ABSENT for this tick.
    _tick(env)

    assert _task(env, root_id).status == "cancelled"
    dependent = _task(env, dependent_id)
    assert dependent.status in {"planned", "active"}, (
        f"oversized chain metadata cancelled the task as a dependent: "
        f"{dependent.status}, {dependent.parameters}"
    )
    if dependent.status == "active":
        assert dependent.started_at is not None
    bystander = _task(env, bystander_id)
    assert bystander.status == "planned", (
        f"oversized chain metadata grouped another task: "
        f"{bystander.status}, {bystander.parameters}"
    )
    assert bystander.started_at is None


def test_corrupt_root_cancels_dependent_instead_of_activating(tick_env):
    env = tick_env
    move_id, work_id, origin_id = _make_decision_chain(
        env, action_type="WORK", params={},
    )

    with env.factory() as session:
        move = session.get(CharacterTask, move_id)
        move.parameters = "not json{{{"
        session.commit()

    # No join: the owner remains ABSENT for this tick.
    _tick(env)

    rows = {row.id: row for row in _tasks(env)}
    move = rows[move_id]
    assert move.status == "cancelled"
    assert move.started_at is None
    assert _reason(move) == "corrupt_parameters"

    work = rows[work_id]
    assert work.status == "cancelled", (
        f"dependent activated after its corrupt prerequisite: "
        f"{work.status}, {work.parameters}"
    )
    assert work.started_at is None
    assert _reason(work), (
        f"dependent was cancelled without a recorded reason: {work.parameters}"
    )
    with env.factory() as session:
        assert session.get(Character, env.character_id).location_id == origin_id


def test_takeover_ignores_oversized_numeric_chain_id_for_dependent(tick_env):
    env = tick_env
    # INT64_MAX + 1: a 19-digit numeric string that cannot name a task row.
    chain_id = "9223372036854775808"
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        character.control_mode = "DIRECT"
        move = CharacterTask(
            character_id=env.character_id,
            priority=0,
            task_type="MOVE",
            status="planned",
            source="need",
            parameters=json.dumps({"chain_id": chain_id}),
            created_at=0,
        )
        work = CharacterTask(
            character_id=env.character_id,
            priority=0,
            task_type="WORK",
            status="planned",
            source="need",
            parameters=json.dumps({"chain_id": chain_id}),
            created_at=0,
        )
        session.add_all([move, work])
        session.commit()
        move_id, work_id = move.id, work.id

    with _joined(env):
        _tick(env)

    rows = {row.id: row for row in _tasks(env)}
    move = rows[move_id]
    assert move.status == "cancelled"
    assert _reason(move) == "takeover"
    assert move.started_at is None

    work = rows[work_id]
    assert work.status == "planned", (
        f"oversized chain id grouped WORK into takeover cancellation: "
        f"{work.status}, {work.parameters}"
    )
    assert work.started_at is None
    assert _reason(work) is None


def test_corrupt_player_task_does_not_bypass_wish_revalidation(wish_env):
    """A corrupt queue head must not skip the next wish's activation checks."""
    env = wish_env
    epoch = _join(env)

    # The malformed player task is deliberately inserted first.  The accepted
    # EAT task is created through the real wish path immediately afterwards.
    with env.factory() as session:
        corrupt = CharacterTask(
            character_id=env.character_id,
            priority=0,
            task_type="WORK",
            status="planned",
            source="player",
            parameters="not json{{{",
            created_at=0,
        )
        session.add(corrupt)
        session.flush()
        food = WorldObject(
            world_id=env.world_id, location_id=1, object_type="food_bread",
            quantity=1, object_metadata="{}",
        )
        session.add(food)
        session.commit()
        corrupt_id = corrupt.id
        food_id = food.id

    eat_id = _propose(env, epoch=epoch, params={"object_id": food_id})
    eat_task_id = _accept(env, eat_id, epoch=epoch)["task_id"]
    assert corrupt_id < eat_task_id

    need_names = (
        "hunger", "thirst", "energy", "hygiene", "comfort", "social",
        "safety", "entertainment", "privacy",
    )
    with env.factory() as session:
        wish = session.get(CharacterWish, eat_id)
        assert (wish.status, wish.task_id, wish.terminal_reason) == (
            "accepted", eat_task_id, None,
        )
        session.get(WorldObject, food_id).quantity = 0
        character = session.get(Character, env.character_id)
        location_id = character.location_id
        needs = session.get(CharacterNeeds, env.character_id)
        needs_before = tuple(getattr(needs, name) for name in need_names)
        session.commit()

    # This is the same character-tick seam used by the depleted-food contract.
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        _advance_character(session, env.world_id, character, 101, env.settings)
        session.commit()

    corrupt = _task(env, corrupt_id)
    assert (corrupt.status, corrupt.started_at, _reason(corrupt)) == (
        "cancelled", None, "corrupt_parameters",
    )
    eat_task = _task(env, eat_task_id)
    assert (eat_task.status, eat_task.started_at) == ("planned", None)

    with env.factory() as session:
        wish = session.get(CharacterWish, eat_id)
        assert wish.status == "accepted"
        assert wish.terminal_reason == "unavailable_at_activation"
        active = session.query(CharacterTask).filter_by(
            character_id=env.character_id, status="active",
        ).all()
        assert not active, "another task activated after the corrupt queue head"
        character = session.get(Character, env.character_id)
        assert character.location_id == location_id
        needs = session.get(CharacterNeeds, env.character_id)
        assert tuple(getattr(needs, name) for name in need_names) == needs_before


def test_corrupt_accepted_wish_task_settles_wish_and_frees_dedup_key(wish_env):
    """A corrupt accepted task must not leave its wish blocking proposals."""
    env = wish_env
    epoch = _join(env)
    wish_id = _propose(
        env, epoch=epoch, action_type="IDLE", key="corrupt-wish",
    )
    task_id = _accept(
        env, wish_id, epoch=epoch, key="accept-corrupt-wish",
    )["task_id"]

    with env.factory() as session:
        task = session.get(CharacterTask, task_id)
        assert (task.source, task.status, task.started_at) == (
            "player", "planned", None,
        )
        first_planned = (
            session.query(CharacterTask)
            .filter_by(character_id=env.character_id, status="planned")
            .order_by(CharacterTask.id)
            .first()
        )
        assert first_planned.id == task_id
        task.parameters = "not json{{{"
        session.commit()

    # Use the same character-tick seam as the wish activation regressions.
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        _advance_character(session, env.world_id, character, 101, env.settings)
        session.commit()

    corrupt = _task(env, task_id)
    assert (corrupt.status, corrupt.started_at, _reason(corrupt)) == (
        "cancelled", None, "corrupt_parameters",
    )
    with env.factory() as session:
        wish = session.get(CharacterWish, wish_id)
        assert (wish.status, wish.terminal_reason) == (
            WISH_STATUS_CANCELLED, "corrupt_parameters",
        )

    # The dead wish must no longer suppress a same-key proposal.
    replacement_id = _propose(
        env, epoch=epoch, action_type="IDLE", key="corrupt-wish", game=101,
    )
    assert replacement_id is not None
    assert replacement_id != wish_id
