"""RED acceptance tests for #465: the CREATIVE_WORK pilot."""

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

from app.db.models import Character, Location, WorldEvent, WorldObject
from app.inventory import create_object

__all__ = ["arbiter_env", "tick_env"]

CHARACTER = "owner-a"
DURATION_MINUTES = 120


def _seed_workshop(env):
    with env.factory() as session:
        workshop = Location(
            world_id=env.world_id,
            type="workshop",
            name="Creative workshop",
            capacity=20,
        )
        session.add(workshop)
        session.flush()
        session.get(Character, CHARACTER).location_id = workshop.id
        session.commit()
        return workshop.id


def _seed_wood(env, workshop_id, quantity=2):
    with env.factory() as session:
        wood = create_object(
            session,
            env.world_id,
            "wood_pile",
            workshop_id,
            quantity,
            owner_character_id=CHARACTER,
        )
        session.commit()
        return wood.id


def _command(epoch, key):
    return {
        "character_id": CHARACTER,
        "action_type": "CREATIVE_WORK",
        "params": {},
        "expected_epoch": epoch,
        "idempotency_key": key,
    }


def _complete(env, task_id):
    _tick(env)  # activate the planned command at the current game minute
    task = _task(env, task_id)
    assert task.status == "active", task
    assert task.ends_at - task.started_at == DURATION_MINUTES
    _tick(env, carry=DURATION_MINUTES - 1)
    assert _task(env, task_id).status == "completed"


def _keepsakes(env):
    with env.factory() as session:
        return session.query(WorldObject).filter_by(
            world_id=env.world_id,
            object_type="craft_keepsake",
        ).all()


def _wood_quantity(env):
    with env.factory() as session:
        return sum(
            row.quantity
            for row in session.query(WorldObject).filter_by(
                world_id=env.world_id,
                object_type="wood_pile",
                owner_character_id=CHARACTER,
            ).all()
        )


def test_creative_work_completes_with_wood_at_workshop(tick_env):
    env = tick_env
    workshop_id = _seed_workshop(env)
    _seed_wood(env, workshop_id)

    with _joined(env) as joined:
        response = joined.client.post(
            "/actions", json=_command(joined.epoch, "creative-happy-path")
        )
        assert response.status_code == 201, response.text
        _complete(env, response.json()["task_id"])

    keepsakes = _keepsakes(env)
    assert len(keepsakes) == 1
    keepsake = keepsakes[0]
    assert (
        keepsake.owner_character_id,
        keepsake.location_id,
        keepsake.quantity,
    ) == (CHARACTER, workshop_id, 1)
    assert _wood_quantity(env) == 1
    with env.factory() as session:
        events = session.query(WorldEvent).filter_by(
            world_id=env.world_id,
            actor_id=CHARACTER,
            event_type="CREATIVE_WORK_COMPLETED",
        ).all()
        assert len(events) == 1
        assert json.loads(events[0].payload)["object_id"] == keepsake.id


def test_creative_work_without_wood_is_refused_without_task(tick_env):
    env = tick_env
    workshop_id = _seed_workshop(env)

    with _joined(env) as joined:
        refused = joined.client.post(
            "/actions", json=_command(joined.epoch, "creative-no-wood")
        )
        assert refused.status_code == 422, refused.text
        assert _tasks(env) == []

        # Positive control: the same route must accept the action once the
        # material exists, rather than rejecting it as an unknown action.
        _seed_wood(env, workshop_id)
        accepted = joined.client.post(
            "/actions", json=_command(joined.epoch, "creative-with-wood")
        )
        assert accepted.status_code == 201, accepted.text


def test_creative_work_replay_after_completion_is_idempotent(tick_env):
    env = tick_env
    workshop_id = _seed_workshop(env)
    _seed_wood(env, workshop_id)

    with _joined(env) as joined:
        payload = _command(joined.epoch, "creative-replay")
        first = joined.client.post("/actions", json=payload)
        assert first.status_code == 201, first.text
        _complete(env, first.json()["task_id"])

        replay = joined.client.post("/actions", json=payload)
        assert replay.status_code in (200, 201), replay.text
        assert replay.json() == first.json()

    assert len(_tasks(env)) == 1
    assert len(_keepsakes(env)) == 1
    assert _wood_quantity(env) == 1
    with env.factory() as session:
        assert session.query(WorldEvent).filter_by(
            world_id=env.world_id,
            actor_id=CHARACTER,
            event_type="CREATIVE_WORK_COMPLETED",
        ).count() == 1


def test_creative_work_ignores_forged_workshop_id(tick_env):
    env = tick_env
    with env.factory() as session:
        forged_location_id = session.get(Character, CHARACTER).home_location_id

    workshop_id = _seed_workshop(env)
    _seed_wood(env, workshop_id)
    assert forged_location_id != workshop_id

    with _joined(env) as joined:
        payload = _command(joined.epoch, "creative-forged-workshop")
        payload["params"] = {"workshop_id": forged_location_id}
        response = joined.client.post("/actions", json=payload)
        assert response.status_code == 201, response.text
        _complete(env, response.json()["task_id"])

    keepsakes = _keepsakes(env)
    assert len(keepsakes) == 1
    keepsake = keepsakes[0]
    assert keepsake.location_id == workshop_id
    assert keepsake.location_id != forged_location_id
    assert _wood_quantity(env) == 1
    with env.factory() as session:
        events = session.query(WorldEvent).filter_by(
            world_id=env.world_id,
            actor_id=CHARACTER,
            event_type="CREATIVE_WORK_COMPLETED",
        ).all()
        assert len(events) == 1
        assert json.loads(events[0].payload)["object_id"] == keepsake.id
