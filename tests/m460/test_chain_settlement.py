"""RED acceptance tests for #460 (A06) dependency-chain settlement.

The base schema stores ``chain_id`` on ``CharacterTaskAuthority`` and has no
writer for it.  The fixtures below therefore persist the same chain id on the
two real tasks produced by the existing lifecycle enqueue paths; this keeps the
scenarios about settlement/revalidation rather than about adjacent queue rows.
"""

from __future__ import annotations

import json

from tests.m399.test_takeover_b4 import (
    _joined,
    _task,
    _tasks,
    _tick,
    arbiter_env,
    tick_env,
)

from app.actions.lifecycle import _convert_queued_goal, _enqueue_decision
from app.db.models import (
    Character,
    CharacterGoal,
    CharacterTask,
    CharacterTaskAuthority,
    Location,
    LocationLink,
    Organization,
    WorldObject,
)
from app.economy import open_account

__all__ = ["arbiter_env", "tick_env"]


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


def _link_chain(session, env, tasks, chain_id):
    """Persist the chain metadata that the base production code does not write."""
    for task in tasks:
        session.add(CharacterTaskAuthority(
            task_id=task.id,
            character_id=env.character_id,
            # The first real join in this fixture has epoch 1.  These rows are
            # fixture metadata, not a claim that the base wrote the chain.
            authority_epoch=1,
            chain_id=chain_id,
            source=task.source,
            created_at=0.0,
        ))


def _make_goal_chain(env):
    _seed_shop(env)
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        character.control_mode = "GUIDED"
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
        assert [task.task_type for task in tasks] == ["MOVE", "BUY_ITEM"]
        _link_chain(session, env, tasks, f"goal-chain-{goal.id}")
        session.commit()
        return goal.id, tasks[0].id, action.id


def _make_decision_chain(env):
    shop_id, object_id, origin_id = _seed_shop(env)
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        # DIRECT prevents an unrelated autonomous decision after the dependent
        # step is correctly refused; the pair itself is made by the real path.
        character.control_mode = "DIRECT"
        _enqueue_decision(
            session,
            env.world_id,
            character,
            "BUY_ITEM",
            {"object_id": object_id, "price": 2},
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
        assert [task.task_type for task in tasks] == ["MOVE", "BUY_ITEM"]
        _link_chain(session, env, tasks, "decision-chain")
        root = tasks[0]
        root.status = "cancelled"
        root.ends_at = 0
        root.completed_at = 0
        session.commit()
        return root.id, tasks[1].id, origin_id


def _reason(task):
    return json.loads(task.parameters).get("reason")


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
        rows = {row.id: row for row in _tasks(env)}
        assert not [
            row for row in rows.values()
            if row.source in {"ai", "goal"} and row.status == "active"
        ], "a planned AI/goal step activated while the owner is PRESENT"
        assert rows[action_id].status == "cancelled", (
            f"dependent goal step was not settled on takeover: "
            f"{rows[action_id].status}"
        )
        assert _reason(rows[action_id]) == "takeover", (
            f"dependent goal step has no takeover reason: "
            f"{rows[action_id].parameters}"
        )
        with env.factory() as session:
            goal = session.get(CharacterGoal, goal_id)
            assert (goal.status, goal.task_id) == ("queued", None), (
                f"goal was left falsely active with a dead task: "
                f"{(goal.status, goal.task_id)}"
            )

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


def test_activation_revalidates_cancelled_prerequisite(tick_env):
    env = tick_env
    move_id, action_id, origin_id = _make_decision_chain(env)

    # No join in this scenario: the owner remains ABSENT.
    _tick(env)
    rows = {row.id: row for row in _tasks(env)}
    assert rows[move_id].status == "cancelled", "the root MOVE was resurrected"
    dependent = rows[action_id]
    assert dependent.status not in {"active", "STARTED"}, (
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
