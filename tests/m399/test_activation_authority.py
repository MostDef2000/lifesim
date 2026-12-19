"""M2: system activation cannot reuse a wish's expired authority epoch."""

import pytest
from tests.m399.test_takeover_b4 import (
    _authority_body,
    _flag_off,
    _join_body,
    _joined,
    _task,
    _tick,
    _with_tick_interval,
    arbiter_env,
    tick_env,
)

from app.db.models import Character, CharacterPresence, CharacterTaskAuthority, CharacterWish

__all__ = ["arbiter_env", "tick_env"]


def _accept_wish(env, joined, task_type):
    path = f"/characters/{env.character_id}/wishes"
    response = joined.client.post(path, json={
        "action_type": task_type, "source_text": task_type, "reason": "owner request",
        "dedup_key": task_type, "context_revision": 1, "authority_epoch": joined.epoch,
    })
    assert response.status_code == 201, response.text
    wish_id = response.json()["wish_id"]
    response = joined.client.post(f"{path}/{wish_id}/accept", json={
        "authority_epoch": joined.epoch, "idempotency_key": f"accept-{wish_id}",
    })
    assert response.status_code == 200, response.text
    accepted = response.json()
    assert accepted["status"] == "accepted"
    assert accepted["task_id"] is not None
    return wish_id, accepted["task_id"]


@pytest.mark.parametrize("flag", [True, False], ids=["on", "off"])
def test_reacquisition_does_not_rebind_accepted_planned_wish(tick_env, flag):
    env = tick_env
    settings = _with_tick_interval(env.settings if flag else _flag_off(env))
    with _joined(env) as joined:
        active_wish, active_id = _accept_wish(env, joined, "EAT")
        planned_wish, planned_id = _accept_wish(env, joined, "SLEEP")
        _tick(env)  # first wish starts at its original, still-live epoch
        active = _task(env, active_id)
        assert active.status == "active"
        assert _task(env, planned_id).status == "planned"
        with env.factory() as session:
            original = session.get(CharacterWish, planned_wish)

        left = joined.client.post("/presence/leave", json=_authority_body(joined.epoch))
        assert left.status_code == 200, left.text
        assert left.json()["state"] == "ABSENT"
        rejoined = joined.client.post("/presence/join", json=_join_body())
        assert rejoined.status_code == 200, rejoined.text
        new_epoch = rejoined.json()["authority_epoch"]
        assert new_epoch > joined.epoch

        _tick(env, settings=settings)
        continued = _task(env, active_id)
        assert (continued.status, continued.started_at, continued.ends_at) == (
            "active", active.started_at, active.ends_at,
        )
        _tick(env, settings=settings, carry=active.ends_at - active.started_at - 2)

    assert _task(env, active_id).completed_at == active.ends_at
    planned = _task(env, planned_id)
    with env.factory() as session:
        wish = session.get(CharacterWish, planned_wish)
        assert session.get(CharacterWish, active_wish).status == "completed"
        presence = session.get(CharacterPresence, env.character_id)
        assert (presence.state, presence.epoch) == ("PRESENT", new_epoch)
        assert session.get(CharacterTaskAuthority, planned_id).authority_epoch == joined.epoch
    assert (wish.task_id, wish.authority_epoch, wish.created_game) == (
        planned_id, joined.epoch, original.created_game,
    )
    if flag:
        assert (planned.status, planned.started_at, planned.ends_at) == ("planned", None, None)
        assert (wish.status, wish.terminal_reason, wish.updated_at) == (
            "accepted", "stale_authority", original.updated_at,
        )
    else:
        assert (planned.status, planned.started_at) == ("active", active.ends_at)
        assert (wish.status, wish.terminal_reason) == ("running", None)


@pytest.mark.parametrize(("flag", "ownerless"), [
    pytest.param(True, False, id="on"),
    pytest.param(False, False, id="off"),
    pytest.param(True, True, id="ownerless"),
])
def test_absent_owner_marks_wish_before_activation_fence(tick_env, flag, ownerless):
    env = tick_env
    settings = _with_tick_interval(env.settings if flag else _flag_off(env))
    with _joined(env) as joined:
        active_wish, active_id = _accept_wish(env, joined, "EAT")
        wish_id, planned_id = _accept_wish(env, joined, "SLEEP")
        _tick(env)
        active = _task(env, active_id)
        assert active.status == "active"
        assert _task(env, planned_id).status == "planned"
        with env.factory() as session:
            original = session.get(CharacterWish, wish_id)
            assert (original.status, original.terminal_reason) == ("accepted", None)

        left = joined.client.post("/presence/leave", json=_authority_body(joined.epoch))
        assert left.status_code == 200, left.text
        assert left.json()["state"] == "ABSENT"
        absent_epoch = left.json()["epoch"]
        assert absent_epoch > joined.epoch
        if ownerless:
            # Keep the actual accepted wish as history after removing its owner.
            with env.factory() as session:
                session.get(Character, env.character_id).user_id = None
                session.commit()

        # The first absent tick reaches the existing task's scheduled end.
        _tick(env, settings=settings, carry=active.ends_at - active.started_at - 1)

    finished = _task(env, active_id)
    assert (finished.status, finished.started_at, finished.completed_at) == (
        "completed", active.started_at, active.ends_at,
    )
    planned = _task(env, planned_id)
    with env.factory() as session:
        wish = session.get(CharacterWish, wish_id)
        assert session.get(CharacterWish, active_wish).status == "completed"
        presence = session.get(CharacterPresence, env.character_id)
        assert (presence.state, presence.epoch) == ("ABSENT", absent_epoch)
    assert (wish.task_id, wish.authority_epoch) == (planned_id, joined.epoch)
    if flag:
        assert (planned.status, planned.started_at, planned.ends_at) == ("planned", None, None)
        assert (wish.status, wish.terminal_reason, wish.updated_at) == (
            original.status, "stale_authority", original.updated_at,
        )
    else:
        assert (planned.status, planned.started_at) == ("active", active.ends_at)
        assert (wish.status, wish.terminal_reason) == ("running", None)
