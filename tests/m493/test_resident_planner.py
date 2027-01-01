"""#529 (society S1) -- resident initiative: traits -> own goals -> action.

Acceptance (impersonal example): a circumstance changes in the world
(food appears), the resident's planner emits a RESIDENT_PLAN decision,
and the consequence lands as an ordinary ITEM_CONSUMED -- no dialogue,
no LLM, no player command involved. Fixtures are real file-backed WAL
SQLite databases; the planner runs only behind the presence flag, and
the flag-OFF legacy path stays byte-identical.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from app.actions.lifecycle import _advance_character, progress_tick
from app.characters import resident as resident_module
from app.db.models import (
    Character,
    CharacterNeeds,
    CharacterPersonality,
    CharacterTask,
    CharacterWish,
    Location,
    LocationLink,
    Organization,
    Relationship,
    ResidentState,
    User,
    WorldEvent,
    WorldObject,
    bootstrap,
    create_engine_factory,
)
from app.events.texts import render_event_texts

HOUSE, KITCHEN, WELL, SHOP, WORKSHOP, PIER = 1, 2, 3, 4, 5, 6
LOCATIONS = {
    "house": (HOUSE, "house"), "kitchen": (KITCHEN, "kitchen"),
    "well": (WELL, "well"), "shop": (SHOP, "shop"),
    "workshop": (WORKSHOP, "workshop"), "pier": (PIER, "pier"),
}
LINKS = [(1, 2, 10), (2, 1, 10), (2, 3, 5), (3, 2, 5), (2, 4, 10), (4, 2, 10),
         (1, 5, 15), (5, 1, 15), (2, 5, 15), (5, 2, 15), (1, 6, 20), (6, 1, 20)]


def _settings(default_settings, tmp_path, *, flag=True):
    return default_settings.model_copy(update={
        "world": default_settings.world.model_copy(update={
            "presence_authority_enabled": flag,
            "live_tick_enabled": False,
        }),
        "persistence": default_settings.persistence.model_copy(update={
            "db_path": str(tmp_path / "resident.db"),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
        "social": default_settings.social.model_copy(update={"enabled": True}),
        "llm": default_settings.llm.model_copy(update={"enabled": False}),
    })


@pytest.fixture
def env(tmp_path, default_settings):
    settings = _settings(default_settings, tmp_path, flag=True)
    settings_off = _settings(default_settings, tmp_path, flag=False)
    engine = create_engine_factory(settings)
    bootstrap(engine, settings, seed=42)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    wid = settings.world.world_id
    with factory() as session:
        for key, (loc_id, loc_type) in LOCATIONS.items():
            session.add(Location(
                id=loc_id, world_id=wid, type=loc_type, name=key,
                capacity=10, access_level="public",
            ))
        for a, b, minutes in LINKS:
            session.add(LocationLink(
                world_id=wid, from_location_id=a, to_location_id=b,
                travel_minutes=minutes,
            ))
        community = Organization(world_id=wid, name="Community", type="community")
        business = Organization(world_id=wid, name="Shop", type="business")
        session.add_all([community, business])
        session.flush()
        owner = User(
            username="resident-owner", email="resident-owner@example.test",
            created_at=0, session_generation="resident-gen",
        )
        session.add(owner)
        session.commit()
        org_ids = {"community": community.id, "business": business.id}
        owner_id = owner.id
    box = SimpleNamespace(
        settings=settings, settings_off=settings_off, engine=engine,
        factory=factory, world_id=wid, org_ids=org_ids, owner_id=owner_id,
    )
    try:
        yield box
    finally:
        engine.dispose()


def _restart(env):
    env.engine.dispose()
    env.engine = create_engine_factory(env.settings)
    env.factory = sessionmaker(bind=env.engine, expire_on_commit=False)


def _add_character(env, cid, loc, *, hunger=100.0, thirst=100.0, energy=100.0,
                   social=100.0, interests=(), user_id=None, control="AUTONOMOUS",
                   char_type="npc", created_at=0, home=HOUSE, sex="F"):
    with env.factory() as session:
        session.add(Character(
            id=cid, world_id=env.world_id, type=char_type,
            first_name="Res", last_name=cid, birth_date="1990-01-01",
            age=30, sex=sex, alive=True, location_id=loc,
            home_location_id=home, user_id=user_id, control_mode=control,
            created_at=created_at, updated_at=created_at,
        ))
        session.add(CharacterNeeds(
            character_id=cid, hunger=hunger, thirst=thirst, energy=energy,
            hygiene=50.0, comfort=50.0, social=social, safety=50.0,
            entertainment=50.0, privacy=50.0, updated_at=0,
        ))
        session.add(CharacterPersonality(
            character_id=cid, schema_version=1, sociability=50, openness=50,
            organization=50, ambition=50, interests=list(interests),
            source="custom", source_preset_id=None, model_version=1,
            rules_version=1, revision=1, created_at=0, updated_at=0,
        ))
        session.commit()
    return cid


def _add_food(env, loc, qty, *, org="community", owner_char=None,
              object_type="food_bread"):
    with env.factory() as session:
        obj = WorldObject(
            world_id=env.world_id, location_id=loc, object_type=object_type,
            quantity=qty, object_metadata="{}",
            owner_organization_id=env.org_ids[org] if org else None,
            owner_character_id=owner_char,
        )
        session.add(obj)
        session.commit()
        return obj.id


def _tick(env, cid, now, settings=None):
    with env.factory() as session:
        char = session.get(Character, cid)
        _advance_character(session, env.world_id, char, now, settings or env.settings)
        session.commit()


def _progress(env, now, settings=None):
    with env.factory() as session:
        progress_tick(session, env.world_id, now, settings or env.settings)
        session.commit()


def _tasks(env, cid):
    with env.factory() as session:
        return (
            session.query(CharacterTask)
            .filter_by(character_id=cid)
            .order_by(CharacterTask.id)
            .all()
        )


def _plan(env, cid):
    with env.factory() as session:
        state = session.get(ResidentState, cid)
        return dict(state.plan) if state is not None and state.plan else None


def _events(env, cid, event_type=None):
    with env.factory() as session:
        query = session.query(WorldEvent).filter_by(
            world_id=env.world_id, actor_id=cid
        )
        if event_type:
            query = query.filter_by(event_type=event_type)
        return query.order_by(WorldEvent.id).all()


def _payloads(env, cid, event_type):
    return [json.loads(e.payload or "{}") for e in _events(env, cid, event_type)]


def _step_results(env, cid):
    return [
        json.loads(e.payload or "{}")
        for e in _events(env, cid, "RESIDENT_PLAN")
        if json.loads(e.payload or "{}").get("kind") == "step_result"
    ]


def _consumed_qty(env, object_id):
    """Total units consumed of one object (bound meals log one event
    with quantity=2; single-unit eats log quantity=1)."""
    with env.factory() as session:
        rows = session.query(WorldEvent).filter_by(
            world_id=env.world_id, event_type="ITEM_CONSUMED",
            target_id=str(object_id),
        ).all()
    return sum(
        int(json.loads(e.payload or "{}").get("quantity", 1)) for e in rows
    )


def _needs(env, cid):
    with env.factory() as session:
        return session.get(CharacterNeeds, cid)


def _food_qty(env, object_id):
    with env.factory() as session:
        obj = session.get(WorldObject, object_id)
        return obj.quantity if obj is not None else 0


def _consumed_count(env, object_id):
    # consume_object logs ITEM_CONSUMED with target_id=str(object_id).
    with env.factory() as session:
        rows = session.query(WorldEvent).filter_by(
            world_id=env.world_id, event_type="ITEM_CONSUMED",
            target_id=str(object_id),
        ).all()
    return len(rows)


# ---------- two residents, different priorities, no dialogue ----------

def test_two_residents_different_priorities_auto_tasks(env):
    _add_character(env, "res-sleeper", HOUSE, energy=5.0)
    _add_character(env, "res-eater", KITCHEN, hunger=5.0)
    _add_food(env, KITCHEN, 5)

    _tick(env, "res-sleeper", 0)
    _tick(env, "res-eater", 0)

    assert [t.task_type for t in _tasks(env, "res-sleeper")] == ["SLEEP"]
    assert [t.task_type for t in _tasks(env, "res-eater")] == ["EAT"]
    assert _plan(env, "res-sleeper")["activity"] == "SLEEP"
    assert _plan(env, "res-eater")["activity"] == "EAT"
    for cid in ("res-sleeper", "res-eater"):
        decisions = [
            p for p in _payloads(env, cid, "RESIDENT_PLAN")
            if p.get("kind") == "decision"
        ]
        assert len(decisions) == 1, (cid, decisions)
    with env.factory() as session:
        assert session.query(CharacterWish).count() == 0


# ---------- circumstance change A/B + impersonal acceptance ----------

def test_event_decision_consequence_impersonal(env):
    _add_character(env, "res-waiter", HOUSE, hunger=10.0)
    _tick(env, "res-waiter", 0)
    plan = _plan(env, "res-waiter")
    assert plan["status"] == "waiting"
    assert _tasks(env, "res-waiter") == []
    retry_at = plan["retry_at_game"]

    # The circumstance changes: food arrives at the kitchen (world event
    # side), with no dialogue and no player command.
    food_id = _add_food(env, KITCHEN, 1)
    _tick(env, "res-waiter", retry_at)
    plan = _plan(env, "res-waiter")
    # Catch-up inside one tick: MOVE (0..10) and EAT (10..25) may already
    # be done by retry_at=30, with the next decision waiting on facts.
    assert plan["activity"] == "EAT"
    assert _tasks(env, "res-waiter")[0].task_type == "MOVE"

    _tick(env, "res-waiter", retry_at + 30)
    assert _step_results(env, "res-waiter"), "completed step_result expected"
    assert _consumed_count(env, food_id) == 1

    # event -> decision -> consequence ordering, public payload only.
    decisions = [
        e for e in _events(env, "res-waiter", "RESIDENT_PLAN")
        if json.loads(e.payload).get("kind") == "decision"
    ]
    consumed = [
        e for e in _events(env, "res-waiter", "ITEM_CONSUMED")
    ]
    assert decisions and consumed and decisions[0].id < consumed[0].id
    allowed = {"v", "kind", "plan_id", "revision", "task_id", "activity",
               "reason_code", "cause_event_id", "outcome_event_id",
               "retry_at_game"}
    for payload in _payloads(env, "res-waiter", "RESIDENT_PLAN"):
        assert set(payload) <= allowed, payload

    with env.factory() as session:
        rows = session.query(WorldEvent).filter_by(
            world_id=env.world_id, event_type="RESIDENT_PLAN",
            actor_id="res-waiter",
        ).order_by(WorldEvent.id).all()
        texts = render_event_texts(session, rows)
    assert any("решила" in texts[e.id] for e in rows)


# ---------- contention: exactly one consumption ----------

def test_contention_exactly_one_consumption(env):
    _add_character(env, "res-a", KITCHEN, hunger=10.0)
    _add_character(env, "res-b", KITCHEN, hunger=10.0)
    food_id = _add_food(env, KITCHEN, 1)

    _progress(env, 0)
    _progress(env, 20)

    assert _food_qty(env, food_id) == 0
    assert _consumed_count(env, food_id) == 1
    assert _step_results(env, "res-a"), "winner completed its step"
    plan_b = _plan(env, "res-b")
    assert plan_b["status"] == "waiting"
    assert plan_b["reason_code"] == "no_food"
    # The loser banked no EAT restore for the collapsed prerequisite.
    assert _needs(env, "res-b").hunger == 10.0
    assert _needs(env, "res-a").hunger > 10.0


# ---------- SOCIALIZE safeguards ----------

def _social_pair(env, partner_task=False, affection=None):
    _add_character(env, "res-actor", HOUSE, social=0.0)
    _add_character(env, "res-partner", HOUSE)
    if affection is not None:
        with env.factory() as session:
            a, b = sorted(["res-actor", "res-partner"])
            session.add(Relationship(
                world_id=env.world_id, character_a=a, character_b=b,
                affection=affection, updated_at=0,
            ))
            session.commit()
    if partner_task:
        with env.factory() as session:
            session.add(CharacterTask(
                character_id="res-partner", priority=0, task_type="WORK",
                status="active", source="need", parameters="{}",
                created_at=0, started_at=0, ends_at=480,
            ))
            session.commit()


def test_socialize_busy_partner_no_initiative(env):
    _social_pair(env, partner_task=True)
    _tick(env, "res-actor", 0)
    assert all(t.task_type != "SOCIALIZE" for t in _tasks(env, "res-actor"))
    assert _events(env, "res-actor", "SOCIAL_INTERACTION") == []


def test_socialize_refusing_partner_no_initiative(env):
    _social_pair(env, affection=-70.0)
    _tick(env, "res-actor", 0)
    assert all(t.task_type != "SOCIALIZE" for t in _tasks(env, "res-actor"))
    assert _events(env, "res-actor", "SOCIAL_INTERACTION") == []


def test_socialize_departed_partner_no_effect(env):
    _social_pair(env)
    _tick(env, "res-actor", 0)
    assert [t.task_type for t in _tasks(env, "res-actor")] == ["SOCIALIZE"]

    with env.factory() as session:
        partner = session.get(Character, "res-partner")
        partner.location_id = KITCHEN
        session.commit()

    _tick(env, "res-actor", 30)
    assert _events(env, "res-actor", "SOCIAL_INTERACTION") == []
    plan = _plan(env, "res-actor")
    assert plan["status"] == "waiting"
    assert plan["reason_code"] == "partner_unavailable"
    assert _needs(env, "res-actor").social == 0.0


# ---------- restart reconciliation ----------

def test_restart_during_move_and_after_completion(env):
    _add_character(env, "res-mover", HOUSE, hunger=10.0)
    food_id = _add_food(env, KITCHEN, 5)
    _tick(env, "res-mover", 0)
    plan_before = _plan(env, "res-mover")
    assert plan_before["status"] == "moving"
    plan_id = plan_before["id"]

    _restart(env)
    _tick(env, "res-mover", 20)
    plan = _plan(env, "res-mover")
    assert plan["id"] == plan_id and plan["status"] == "running"
    with env.factory() as session:
        assert session.get(Character, "res-mover").location_id == KITCHEN

    _tick(env, "res-mover", 30)
    assert any(p.get("plan_id") == plan_id for p in _step_results(env, "res-mover"))
    assert _consumed_count(env, food_id) == 1

    _restart(env)
    _tick(env, "res-mover", 30)
    # Identical linkage, one terminal effect: no second consumption.
    assert _consumed_count(env, food_id) == 1


def test_restart_during_running_and_waiting(env):
    _add_character(env, "res-runner", KITCHEN, hunger=10.0)
    own_food = _add_food(env, KITCHEN, 1, org=None, owner_char="res-runner")
    _tick(env, "res-runner", 0)
    assert _plan(env, "res-runner")["status"] == "running"

    _add_character(env, "res-waiter2", HOUSE, hunger=10.0)
    _tick(env, "res-waiter2", 0)
    waiting = _plan(env, "res-waiter2")
    assert waiting["status"] == "waiting"
    postponed_before = len(_events(env, "res-waiter2", "RESIDENT_PLAN"))

    _restart(env)
    _tick(env, "res-runner", 20)
    assert _step_results(env, "res-runner"), "runner completed after restart"
    assert _consumed_count(env, own_food) == 1

    _tick(env, "res-waiter2", waiting["retry_at_game"] - 1)
    assert _plan(env, "res-waiter2")["status"] == "waiting"
    assert len(_events(env, "res-waiter2", "RESIDENT_PLAN")) == postponed_before


# ---------- presence flags / ownership ----------

def test_flag_off_legacy_path_unchanged(env):
    _add_character(env, "res-legacy", KITCHEN, hunger=10.0)
    _add_food(env, KITCHEN, 5)
    _tick(env, "res-legacy", 0, settings=env.settings_off)
    assert [t.task_type for t in _tasks(env, "res-legacy")] == ["EAT"]
    with env.factory() as session:
        assert session.get(ResidentState, "res-legacy") is None
    assert _events(env, "res-legacy", "RESIDENT_PLAN") == []


def test_owned_characters_never_planned(env):
    _add_character(
        env, "plr-direct", KITCHEN, hunger=10.0, user_id=env.owner_id,
        control="DIRECT", char_type="player",
    )
    _add_character(
        env, "plr-auto", KITCHEN, hunger=10.0, user_id=env.owner_id,
        control="AUTONOMOUS", char_type="player",
    )
    _add_food(env, KITCHEN, 5)
    _tick(env, "plr-direct", 0)
    _tick(env, "plr-auto", 0)
    assert _tasks(env, "plr-direct") == []
    for cid in ("plr-direct", "plr-auto"):
        with env.factory() as session:
            assert session.get(ResidentState, cid) is None
        assert _events(env, cid, "RESIDENT_PLAN") == []


def test_no_player_property_consumption_and_no_wish(env):
    _add_character(
        env, "plr-owner", KITCHEN, user_id=env.owner_id,
        control="DIRECT", char_type="player",
    )
    _add_character(env, "res-hungry", KITCHEN, hunger=10.0)
    player_food = _add_food(
        env, KITCHEN, 2, org=None, owner_char="plr-owner"
    )
    _progress(env, 0)
    _progress(env, 30)
    assert _food_qty(env, player_food) == 2
    assert _consumed_count(env, player_food) == 0
    with env.factory() as session:
        assert session.query(CharacterWish).count() == 0


# ---------- scripted role (Anna) ----------

def test_anna_scripted_excluded(env):
    from app.simulation.engine import offer_anna_character_id

    anna_id = offer_anna_character_id(env.world_id)
    _add_character(
        env, anna_id, PIER, hunger=50.0, thirst=50.0, energy=50.0,
        social=50.0, control="DIRECT", home=PIER,
    )
    _tick(env, anna_id, 0)
    _tick(env, anna_id, 500)
    with env.factory() as session:
        assert session.get(ResidentState, anna_id) is None
        assert session.get(Character, anna_id).location_id == PIER
    assert _events(env, anna_id, "RESIDENT_PLAN") == []


# ---------- MOVE route invalidation ----------

def _delete_link(env, a, b):
    with env.factory() as session:
        session.query(LocationLink).filter_by(
            world_id=env.world_id, from_location_id=a, to_location_id=b
        ).delete()
        session.commit()


def test_move_route_invalidated_at_arrival_no_teleport(env):
    _add_character(env, "res-route", HOUSE, hunger=10.0)
    _add_food(env, KITCHEN, 5)
    _tick(env, "res-route", 0)
    assert _plan(env, "res-route")["status"] == "moving"

    _delete_link(env, HOUSE, KITCHEN)
    _tick(env, "res-route", 20)
    with env.factory() as session:
        assert session.get(Character, "res-route").location_id == HOUSE
    plan = _plan(env, "res-route")
    assert plan["status"] == "waiting"
    assert plan["reason_code"] == "route_unavailable"


def test_move_route_invalidated_at_activation(env):
    _add_character(env, "res-route2", HOUSE, hunger=10.0)
    _add_food(env, KITCHEN, 5)
    with env.factory() as session:
        char = session.get(Character, "res-route2")
        result = resident_module.decide(
            session, env.world_id, char, 0, env.settings, 0
        )
        session.commit()
    assert result["enqueued"] is True

    _delete_link(env, HOUSE, KITCHEN)
    _tick(env, "res-route2", 5)
    tasks = _tasks(env, "res-route2")
    assert tasks and tasks[0].task_type == "MOVE"
    assert tasks[0].status == "cancelled"
    with env.factory() as session:
        assert session.get(Character, "res-route2").location_id == HOUSE
    assert _plan(env, "res-route2")["status"] == "waiting"


# ---------- pause (frozen game time) ----------

def test_frozen_time_no_new_decisions(env):
    _add_character(env, "res-frozen", KITCHEN, hunger=10.0)
    _add_food(env, KITCHEN, 5)
    _tick(env, "res-frozen", 0)
    events_before = len(_events(env, "res-frozen"))
    tasks_before = len(_tasks(env, "res-frozen"))
    _tick(env, "res-frozen", 0)
    _tick(env, "res-frozen", 0)
    assert len(_events(env, "res-frozen")) == events_before
    assert len(_tasks(env, "res-frozen")) == tasks_before


# ---------- round 2: reconsider triggers ----------

def test_reconsider_on_resource_change_before_retry(env):
    _add_character(env, "res-reconsider", HOUSE, hunger=10.0)
    _tick(env, "res-reconsider", 0)
    plan = _plan(env, "res-reconsider")
    assert plan["status"] == "waiting"
    retry_at = plan["retry_at_game"]
    assert retry_at > 10

    # Food arrives long before retry_at: the resource_change trigger
    # re-evaluates immediately instead of waiting out the backoff.
    _add_food(env, KITCHEN, 2)
    _tick(env, "res-reconsider", 10)
    plan = _plan(env, "res-reconsider")
    assert plan["activity"] == "EAT"
    assert _tasks(env, "res-reconsider"), "reconsider must enqueue work"
    assert _tasks(env, "res-reconsider")[0].task_type == "MOVE"


# ---------- round 2: repeated-refusal escalation (bounded) ----------

def test_repeated_refusal_escalation_bounded(env):
    _add_character(env, "res-blocked", KITCHEN, hunger=10.0)
    food_id = _add_food(env, KITCHEN, 1, org=None, owner_char="res-blocked")
    _tick(env, "res-blocked", 0)
    assert [t.task_type for t in _tasks(env, "res-blocked")] == ["EAT"]

    # The prerequisite collapses before completion: refusal #1.
    with env.factory() as session:
        session.delete(session.get(WorldObject, food_id))
        session.commit()
    _tick(env, "res-blocked", 20)
    plan = _plan(env, "res-blocked")
    assert plan["status"] == "waiting" and plan["reason_code"] == "no_food"
    # The same tick re-decides once and silently extends the wait
    # (attempts may already be 2); crucially no extra events are emitted.
    assert plan["attempts"] >= 1
    events_after_refusal = len(_events(env, "res-blocked", "RESIDENT_PLAN"))
    assert events_after_refusal == 2  # decision + refusal

    # Unchanged facts: silent backoff extensions, no new events/tasks.
    retry = plan["retry_at_game"]
    for _ in range(3):
        _tick(env, "res-blocked", retry)
        plan = _plan(env, "res-blocked")
        retry = plan["retry_at_game"]
        assert len(_events(env, "res-blocked", "RESIDENT_PLAN")) == 2
    assert plan["attempts"] >= 3
    assert len(_tasks(env, "res-blocked")) == 1

    # Changed facts (food back) release the cap: reconsider + new decision.
    _add_food(env, KITCHEN, 1, org=None, owner_char="res-blocked")
    _tick(env, "res-blocked", retry - 1)
    assert [t.task_type for t in _tasks(env, "res-blocked")] == ["EAT", "EAT"]


# ---------- round 2: death settlement ----------

def test_death_settles_resident_plan(env):
    _add_character(env, "res-doomed", KITCHEN, hunger=10.0)
    _add_food(env, KITCHEN, 1, org=None, owner_char="res-doomed")
    _tick(env, "res-doomed", 0)
    assert _plan(env, "res-doomed")["status"] == "running"

    with env.factory() as session:
        char = session.get(Character, "res-doomed")
        char.alive = False
        char.death_game_timestamp = 5
        char.death_cause = "test"
        session.commit()

    _progress(env, 20)
    plan = _plan(env, "res-doomed")
    assert plan["status"] == "refused"
    assert plan["reason_code"] == "dead"
    refusals = [
        p for p in _payloads(env, "res-doomed", "RESIDENT_PLAN")
        if p.get("kind") == "refusal"
    ]
    assert refusals and refusals[-1].get("reason_code") == "dead"


# ---------- round 2: resident SHARED_MEAL ----------

def test_shared_meal_resident_bound_consumption(env):
    _add_character(env, "res-host", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "res-guest", KITCHEN, hunger=50.0, social=50.0)
    food_id = _add_food(env, KITCHEN, 3)

    _tick(env, "res-host", 0)
    assert [t.task_type for t in _tasks(env, "res-host")] == ["SHARED_MEAL"]

    _tick(env, "res-host", 45)
    assert _food_qty(env, food_id) == 1  # exactly the 2 bound units
    assert _consumed_qty(env, food_id) == 2
    meals = [
        json.loads(e.payload or "{}")
        for e in _events(env, "res-host", "SOCIAL_INTERACTION")
    ]
    assert any(p.get("activity") == "shared_meal" for p in meals)
    assert _needs(env, "res-guest").hunger > 50.0
    assert _needs(env, "res-host").social > 0.0


def test_shared_meal_never_player_stock(env):
    _add_character(
        env, "plr-stock", KITCHEN, user_id=env.owner_id,
        control="DIRECT", char_type="player",
    )
    _add_character(env, "res-host2", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "res-guest2", KITCHEN)
    player_food = _add_food(
        env, KITCHEN, 3, org=None, owner_char="plr-stock"
    )

    _tick(env, "res-host2", 0)
    _tick(env, "res-host2", 60)
    assert all(t.task_type != "SHARED_MEAL" for t in _tasks(env, "res-host2"))
    assert _food_qty(env, player_food) == 3
    assert _consumed_count(env, player_food) == 0


def test_shared_meal_double_spend_prevented(env):
    _add_character(env, "res-m1", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "res-m2", KITCHEN, hunger=100.0, social=0.0)
    # Id sorts first so the validator's affection tie-break picks the
    # partner (not the other host) as the locked meal target for both.
    _add_character(env, "res-apartner", KITCHEN)
    food_id = _add_food(env, KITCHEN, 2)

    _progress(env, 0)
    _progress(env, 45)

    assert _food_qty(env, food_id) == 0
    assert _consumed_qty(env, food_id) == 2  # one meal, never twice
    plan2 = _plan(env, "res-m2")
    assert plan2["status"] == "waiting"
    assert plan2["reason_code"] == "no_food"
    meals = [
        e for e in _events(env, "res-m1", "SOCIAL_INTERACTION")
        + _events(env, "res-m2", "SOCIAL_INTERACTION")
        if json.loads(e.payload or "{}").get("activity") == "shared_meal"
    ]
    assert len(meals) == 1


# ---------- round 2: DRINK / BUY_ITEM / CREATIVE_WORK paths ----------

def test_drink_resident_path(env):
    from app.db.models import ResourceBalance

    _add_character(env, "res-drinker", HOUSE, thirst=5.0)
    with env.factory() as session:
        session.add(ResourceBalance(
            world_id=env.world_id, resource_key="water",
            owner_type="organization",
            owner_id=str(env.org_ids["community"]), quantity=100.0,
        ))
        session.commit()

    _tick(env, "res-drinker", 0)
    _tick(env, "res-drinker", 20)  # MOVE 0..15 + DRINK 15..20 exactly
    assert _step_results(env, "res-drinker")
    with env.factory() as session:
        balance = (
            session.query(ResourceBalance)
            .filter_by(world_id=env.world_id, resource_key="water")
            .one()
        )
        assert balance.quantity == 99.5


def test_buy_item_resident_path(env):
    from app.economy import open_account

    _add_character(env, "res-buyer", SHOP, hunger=10.0)
    stock_id = _add_food(env, SHOP, 5, org="business")
    with env.factory() as session:
        acc = open_account(session, env.world_id, "character", "res-buyer")
        acc.balance = 100
        open_account(
            session, env.world_id, "organization",
            str(env.org_ids["business"]),
        )
        session.commit()

    _tick(env, "res-buyer", 0)
    assert [t.task_type for t in _tasks(env, "res-buyer")] == ["BUY_ITEM"]
    _tick(env, "res-buyer", 20)
    assert _step_results(env, "res-buyer")
    assert _food_qty(env, stock_id) == 4
    assert _events(env, "res-buyer", "PURCHASE")
    with env.factory() as session:
        acc = open_account(session, env.world_id, "character", "res-buyer")
        assert acc.balance == 98


def test_creative_work_resident_path(env):
    _add_character(
        env, "res-crafter", WORKSHOP, interests=["craft"]
    )
    _add_character(env, "res-nocraft", WORKSHOP)
    wood_id = _add_food(
        env, WORKSHOP, 1, org=None, owner_char="res-crafter",
        object_type="wood_pile",
    )
    _add_food(
        env, WORKSHOP, 1, org=None, owner_char="res-nocraft",
        object_type="wood_pile",
    )

    _tick(env, "res-crafter", 0)
    assert [t.task_type for t in _tasks(env, "res-crafter")] == ["CREATIVE_WORK"]
    _tick(env, "res-nocraft", 0)
    assert all(
        t.task_type != "CREATIVE_WORK" for t in _tasks(env, "res-nocraft")
    )

    _tick(env, "res-crafter", 130)
    assert _step_results(env, "res-crafter")
    assert _events(env, "res-crafter", "CREATIVE_WORK_COMPLETED")
    assert _food_qty(env, wood_id) == 0
    with env.factory() as session:
        keepsakes = session.query(WorldObject).filter_by(
            world_id=env.world_id, object_type="craft_keepsake",
            owner_character_id="res-crafter",
        ).count()
        assert keepsakes == 1
