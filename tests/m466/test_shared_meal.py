"""RED acceptance tests for #466: the SHARED_MEAL pilot."""

from __future__ import annotations

import json

from tests.m399.test_takeover_b4 import (
    _joined,
    _seed_task,
    _task,
    _tasks,
    _tick,
    arbiter_env,
    tick_env,
)

from app.db.models import (
    Character,
    CharacterNeeds,
    Location,
    Organization,
    Relationship,
    WorldEvent,
    WorldObject,
)
from app.inventory import create_object

__all__ = ["arbiter_env", "tick_env"]

CHARACTER = "owner-a"
NPC = "npc-a"
DURATION_MINUTES = 45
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


def _command(epoch, key, *, interrupt=False):
    return {
        "character_id": CHARACTER,
        "action_type": "SHARED_MEAL",
        "params": {},
        "expected_epoch": epoch,
        "idempotency_key": key,
        "interrupt": interrupt,
    }


def _seed_meal(env, *, food_quantity=4, npc_at_kitchen=True):
    """Seed a real kitchen, community food, and two alive participants."""
    env.settings = env.settings.model_copy(update={
        "social": env.settings.social.model_copy(update={"enabled": True}),
    })
    with env.factory() as session:
        kitchen = Location(
            world_id=env.world_id,
            type="kitchen",
            name="Shared meal kitchen",
            capacity=20,
        )
        session.add(kitchen)
        session.flush()
        community = Organization(
            world_id=env.world_id,
            name="Shared meal community",
            type="community",
            location_id=kitchen.id,
        )
        session.add(community)
        session.flush()
        session.get(Character, CHARACTER).location_id = kitchen.id
        session.get(Character, NPC).location_id = (
            kitchen.id if npc_at_kitchen else 1
        )

        # Keep the fixture NPC from starting unrelated autonomous work while
        # the player's command is being ticked.  The owner remains at 30 so
        # the meal has observable hunger/social restoration to apply.
        for name in NEED_NAMES:
            setattr(session.get(CharacterNeeds, NPC), name, 100.0)
        owner_needs = session.get(CharacterNeeds, CHARACTER)
        owner_needs.hunger = 30.0
        owner_needs.social = 30.0

        food = create_object(
            session,
            env.world_id,
            "food_bread",
            kitchen.id,
            food_quantity,
            owner_organization_id=community.id,
        )
        session.commit()
        return kitchen.id, food.id


def _seed_relationship(env, affection=10.0):
    with env.factory() as session:
        a, b = sorted((CHARACTER, NPC))
        relationship = session.query(Relationship).filter_by(
            world_id=env.world_id,
            character_a=a,
            character_b=b,
        ).first()
        if relationship is None:
            relationship = Relationship(
                world_id=env.world_id,
                character_a=a,
                character_b=b,
                affection=affection,
                updated_at=0,
            )
            session.add(relationship)
        else:
            relationship.affection = affection
        session.commit()


def _food_quantity(env, kitchen_id):
    with env.factory() as session:
        return sum(
            row.quantity
            for row in session.query(WorldObject).filter(
                WorldObject.world_id == env.world_id,
                WorldObject.location_id == kitchen_id,
                WorldObject.object_type.like("food%"),
            ).all()
        )


def _needs_snapshot(env):
    with env.factory() as session:
        return {
            character_id: (
                session.get(CharacterNeeds, character_id).hunger,
                session.get(CharacterNeeds, character_id).social,
            )
            for character_id in (CHARACTER, NPC)
        }


def _affection(env):
    with env.factory() as session:
        a, b = sorted((CHARACTER, NPC))
        return session.query(Relationship).filter_by(
            world_id=env.world_id,
            character_a=a,
            character_b=b,
        ).one().affection


def _event_watermark(env):
    with env.factory() as session:
        row = session.query(WorldEvent.id).filter_by(
            world_id=env.world_id,
        ).order_by(WorldEvent.id.desc()).first()
        return row[0] if row else 0


def _event_count(env):
    with env.factory() as session:
        return session.query(WorldEvent).filter_by(
            world_id=env.world_id,
        ).count()


def _complete(env, task_id):
    _tick(env)  # activate at the current game minute
    task = _task(env, task_id)
    assert task.status == "active", task
    assert task.ends_at - task.started_at == DURATION_MINUTES
    _tick(env, carry=DURATION_MINUTES - 1)
    assert _task(env, task_id).status == "completed"


def test_shared_meal_happy_path_applies_effects_for_both_participants(tick_env):
    env = tick_env
    kitchen_id, _food_id = _seed_meal(env)
    _seed_relationship(env)
    affection_before = _affection(env)
    watermark = _event_watermark(env)

    with _joined(env) as joined:
        response = joined.client.post(
            "/actions", json=_command(joined.epoch, "shared-meal-happy-path")
        )
        assert response.status_code == 201, response.text
        assert response.json()["task_type"] == "SHARED_MEAL"
        assert len(_tasks(env)) == 1
        task_id = response.json()["task_id"]
        task = _task(env, task_id)
        params = json.loads(task.parameters)
        assert (params.get("target_id") or task.target_id) == NPC
        # Like SOCIALIZE, the target is locked at decision time.  Moving the
        # NPC afterwards must not retarget or cancel the shared meal.
        with env.factory() as session:
            session.get(Character, NPC).location_id = 1
            session.commit()
        _tick(env)
        assert _task(env, task_id).status == "active"
        assert (
            _task(env, task_id).ends_at - _task(env, task_id).started_at
            == DURATION_MINUTES
        )
        needs_before = _needs_snapshot(env)
        _tick(env, carry=DURATION_MINUTES - 1)
        assert _task(env, task_id).status == "completed"

    assert _food_quantity(env, kitchen_id) == 2
    needs_after = _needs_snapshot(env)
    for character_id in (CHARACTER, NPC):
        assert needs_after[character_id][0] > needs_before[character_id][0]
        assert needs_after[character_id][1] > needs_before[character_id][1]
    assert _affection(env) > affection_before

    with env.factory() as session:
        social_events = session.query(WorldEvent).filter(
            WorldEvent.world_id == env.world_id,
            WorldEvent.event_type == "SOCIAL_INTERACTION",
            WorldEvent.id > watermark,
        ).all()
        meal_events = [
            event for event in social_events
            if json.loads(event.payload).get("activity") == "shared_meal"
        ]
        assert len(meal_events) == 1
        payload = json.loads(meal_events[0].payload)
        assert set(payload["participants"]) == {CHARACTER, NPC}

        consumed = session.query(WorldEvent).filter(
            WorldEvent.world_id == env.world_id,
            WorldEvent.event_type == "ITEM_CONSUMED",
            WorldEvent.id > watermark,
        ).all()
        assert len(consumed) == 2
        assert sum(json.loads(event.payload)["quantity"] for event in consumed) == 2

        completed = session.query(WorldEvent).filter(
            WorldEvent.world_id == env.world_id,
            WorldEvent.event_type == "TASK_COMPLETED",
            WorldEvent.id > watermark,
        ).all()
        meal_completed = [
            event for event in completed
            if json.loads(event.payload).get("task_type") == "SHARED_MEAL"
        ]
        assert len(meal_completed) == 1


def test_shared_meal_requires_colocated_alive_npc(tick_env):
    env = tick_env
    kitchen_id, _food_id = _seed_meal(env, npc_at_kitchen=False)

    with _joined(env) as joined:
        refused = joined.client.post(
            "/actions", json=_command(joined.epoch, "shared-meal-no-npc")
        )
        assert refused.status_code == 422, refused.text
        assert _tasks(env) == []
        assert _food_quantity(env, kitchen_id) == 4

        # Positive control: the same command is valid once an alive NPC is
        # co-located, so this cannot pass as an unknown-action 422 on base.
        with env.factory() as session:
            session.get(Character, NPC).location_id = kitchen_id
            session.commit()
        accepted = joined.client.post(
            "/actions", json=_command(joined.epoch, "shared-meal-with-npc")
        )
        assert accepted.status_code == 201, accepted.text
        assert len(_tasks(env)) == 1


def test_shared_meal_requires_two_food_units(tick_env):
    env = tick_env
    kitchen_id, food_id = _seed_meal(env, food_quantity=1)

    with _joined(env) as joined:
        refused = joined.client.post(
            "/actions", json=_command(joined.epoch, "shared-meal-one-food")
        )
        assert refused.status_code == 422, refused.text
        assert _tasks(env) == []
        assert _food_quantity(env, kitchen_id) == 1

        # Positive control: two units make the same action acceptable.
        with env.factory() as session:
            session.get(WorldObject, food_id).quantity = 2
            session.commit()
        accepted = joined.client.post(
            "/actions", json=_command(joined.epoch, "shared-meal-two-food")
        )
        assert accepted.status_code == 201, accepted.text
        assert len(_tasks(env)) == 1
        assert _food_quantity(env, kitchen_id) == 2


def test_shared_meal_replay_after_completion_is_idempotent(tick_env):
    env = tick_env
    kitchen_id, _food_id = _seed_meal(env)
    _seed_relationship(env)

    with _joined(env) as joined:
        payload = _command(joined.epoch, "shared-meal-replay")
        first = joined.client.post("/actions", json=payload)
        assert first.status_code == 201, first.text
        assert len(_tasks(env)) == 1
        task_id = first.json()["task_id"]
        _complete(env, task_id)

        stock_after = _food_quantity(env, kitchen_id)
        needs_after = _needs_snapshot(env)
        affection_after = _affection(env)
        tasks_after = [(row.id, row.status, row.parameters) for row in _tasks(env)]
        events_after = _event_count(env)

        replay = joined.client.post("/actions", json=payload)
        assert replay.status_code in (200, 201), replay.text
        assert replay.json() == first.json()

    assert _food_quantity(env, kitchen_id) == stock_after == 2
    assert _needs_snapshot(env) == needs_after
    assert _affection(env) == affection_after
    assert [(row.id, row.status, row.parameters) for row in _tasks(env)] == tasks_after
    assert _event_count(env) == events_after


def test_shared_meal_busy_without_interrupt(tick_env):
    env = tick_env
    kitchen_id, _food_id = _seed_meal(env)
    active_id = _seed_task(
        env,
        task_type="WORK",
        status="active",
        source="ai",
        started_at=0,
        ends_at=1000,
    )

    with _joined(env) as joined:
        response = joined.client.post(
            "/actions",
            json=_command(joined.epoch, "shared-meal-busy", interrupt=False),
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == "BUSY"

    assert [row.id for row in _tasks(env)] == [active_id]
    assert _task(env, active_id).status == "active"
    assert _food_quantity(env, kitchen_id) == 4
