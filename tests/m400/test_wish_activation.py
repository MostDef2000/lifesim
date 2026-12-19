"""#441 M2: a valid lease does not override changed facts at activation."""

import pytest
from tests.m400.test_wish_acceptance import _accept, _join, _propose, wish_env

from app.actions.lifecycle import _advance_character, activate
from app.db.models import Character, CharacterTask, CharacterWish, WorldObject

__all__ = ["wish_env"]


def _activate(env, settings, game):
    with env.factory() as session:
        task = activate(session, session.get(Character, env.character_id), game, settings)
        session.commit()
        return task.id if task is not None else None


@pytest.mark.parametrize(
    ("changed_fact", "flag"),
    [("removed-action", True), ("unavailable-character", True), ("busy", True), ("busy", False)],
    ids=["removed-action", "unavailable-character", "busy", "busy-flag-off"],
)
def test_accepted_wish_is_revalidated_at_activation(wish_env, changed_fact, flag):
    env = wish_env
    epoch = _join(env)
    settings = env.settings if flag else env.settings_off
    active_task_id = None
    if changed_fact == "busy":
        active_wish_id = _propose(env, epoch=epoch, key="rest", action_type="SLEEP")
        active_task_id = _accept(env, active_wish_id, epoch=epoch, key="accept-rest")["task_id"]

    # MOVE can be started by the legacy path without consulting the action
    # config for duration, so removing its config tests the new gate alone.
    wish_id = _propose(
        env, epoch=epoch, action_type="MOVE", params={"total_minutes": 10},
    )
    accepted = _accept(env, wish_id, epoch=epoch)
    task_id = accepted["task_id"]
    assert accepted["status"] == "accepted"
    with env.factory() as session:
        original = session.get(CharacterWish, wish_id)
        planned = session.get(CharacterTask, task_id)
        assert (planned.source, planned.status, planned.started_at) == ("player", "planned", None)
        if changed_fact == "unavailable-character":
            session.get(Character, env.character_id).alive = False
            session.commit()

    if changed_fact == "removed-action":
        settings = settings.model_copy(update={
            "actions": settings.actions.model_copy(update={"MOVE": None}),
        })
    if active_task_id is not None:
        assert _activate(env, env.settings, 101) == active_task_id

    started_id = _activate(env, settings, 102)

    with env.factory() as session:
        wish = session.get(CharacterWish, wish_id)
        task = session.get(CharacterTask, task_id)
        assert (wish.task_id, wish.authority_epoch, wish.created_game) == (
            task_id, epoch, original.created_game,
        )
        if flag:
            assert (wish.status, wish.terminal_reason, wish.updated_at) == (
                "accepted", "unavailable_at_activation", original.updated_at,
            )
            assert (task.status, task.started_at, task.ends_at) == ("planned", None, None)
            assert started_id is None
        else:
            assert (wish.status, wish.terminal_reason) == ("running", None)
            assert (task.status, task.started_at, task.ends_at) == ("active", 102, 112)
            assert started_id == task_id
        if active_task_id is not None:
            active = session.get(CharacterTask, active_task_id)
            assert (active.status, active.started_at, active.ends_at, active.completed_at) == (
                "active", 101, 101 + env.settings.actions.SLEEP.duration_minutes, None,
            )
            assert session.get(CharacterWish, active_wish_id).status == "running"


def test_tick_skips_accepted_wish_with_depleted_target(wish_env):
    env = wish_env
    epoch = _join(env)
    with env.factory() as session:
        food = WorldObject(
            world_id=env.world_id, location_id=1, object_type="food_bread",
            quantity=1, object_metadata="{}",
        )
        session.add(food)
        session.commit()
        food_id = food.id

    eat_id = _propose(env, epoch=epoch, params={"object_id": food_id})
    eat_task_id = _accept(env, eat_id, epoch=epoch)["task_id"]
    sleep_id = _propose(env, epoch=epoch, key="rest", action_type="SLEEP")
    sleep_task_id = _accept(env, sleep_id, epoch=epoch, key="accept-rest")["task_id"]
    with env.factory() as session:
        eat = session.get(CharacterWish, eat_id)
        assert (eat.status, eat.task_id, eat.terminal_reason) == ("accepted", eat_task_id, None)
        accepted_at = eat.updated_at
        session.get(WorldObject, food_id).quantity = 0
        session.commit()

    # EAT is first in the queue; the later SLEEP must start and keep running.
    sleep_end = 101 + env.settings.actions.SLEEP.duration_minutes
    for now in (101, 102):
        with env.factory() as session:
            char = session.get(Character, env.character_id)
            _advance_character(session, env.world_id, char, now, env.settings)
            session.commit()
        with env.factory() as session:
            task = session.get(CharacterTask, eat_task_id)
            assert (task.status, task.started_at, task.ends_at) == ("planned", None, None)
            wish = session.get(CharacterWish, eat_id)
            assert wish.terminal_reason == "unavailable_at_activation"
            assert (wish.status, wish.task_id, wish.updated_at) == (
                "accepted", eat_task_id, accepted_at,
            )
            sleep = session.get(CharacterTask, sleep_task_id)
            assert (sleep.status, sleep.started_at, sleep.ends_at, sleep.completed_at) == (
                "active", 101, sleep_end, None,
            )
            assert session.get(CharacterWish, sleep_id).status == "running"

    with env.factory() as session:
        char = session.get(Character, env.character_id)
        _advance_character(session, env.world_id, char, sleep_end, env.settings_off)
        session.commit()
    with env.factory() as session:
        assert session.get(WorldObject, food_id).quantity == 0
        task = session.get(CharacterTask, eat_task_id)
        assert (task.status, task.started_at) == ("active", sleep_end)
        wish = session.get(CharacterWish, eat_id)
        assert (wish.status, wish.task_id) == ("running", eat_task_id)
