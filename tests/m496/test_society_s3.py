"""#532 (society S3) — residents start conversations and agree on joint
matters: private proposals, invitee evaluation, two-task agreements.

LLM-off deterministic backend tests. Covers D7: NPC-NPC contact with
zero players, silent local/remote observers, free/busy/distrust
variants, refusal -> ordinary planning, player decline/leave/contact
disabled, food/partner competition (incl. reversed order), restart
mid-agreement, expiry equality, frozen clock, death/cancel release,
no private leakage or reply loops, exactly two food units and one
social consequence. m493 double-spend semantics are re-pinned here.
"""

from __future__ import annotations

import json
import time
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from app.actions.lifecycle import _advance_character, progress_tick
from app.api.app import create_app
from app.characters import resident as resident_module
from app.db.models import (
    Character,
    CharacterNeeds,
    CharacterPersonality,
    CharacterPresence,
    CharacterTask,
    Location,
    LocationLink,
    Message,
    Organization,
    Relationship,
    ResidentAttitude,
    ResidentKnowledge,
    ResidentProposal,
    ResidentState,
    User,
    WorldEvent,
    WorldObject,
    bootstrap,
    create_engine_factory,
)
from app.social import resident_proposals as proposals
from tests.helpers import auth_client, make_user

HOUSE, KITCHEN, WELL, SHOP, WORKSHOP, PIER = 1, 2, 3, 4, 5, 6
LOCATIONS = {
    "house": (HOUSE, "house"), "kitchen": (KITCHEN, "kitchen"),
    "well": (WELL, "well"), "shop": (SHOP, "shop"),
    "workshop": (WORKSHOP, "workshop"), "pier": (PIER, "pier"),
}
LINKS = [(1, 2, 10), (2, 1, 10), (2, 3, 5), (3, 2, 5), (2, 4, 10), (4, 2, 10),
         (1, 5, 15), (5, 1, 15), (1, 6, 20), (6, 1, 20)]


def _settings(default_settings, tmp_path):
    return default_settings.model_copy(update={
        "world": default_settings.world.model_copy(update={
            "presence_authority_enabled": True,
            "live_tick_enabled": False,
        }),
        "persistence": default_settings.persistence.model_copy(update={
            "db_path": str(tmp_path / "s3.db"),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
        "social": default_settings.social.model_copy(update={"enabled": True}),
        "llm": default_settings.llm.model_copy(update={"enabled": False}),
    })


@pytest.fixture
def env(tmp_path, default_settings):
    settings = _settings(default_settings, tmp_path)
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
            username="s3-owner", email="s3-owner@example.test",
            created_at=0, session_generation="s3-gen",
        )
        session.add(owner)
        session.commit()
        org_ids = {"community": community.id, "business": business.id}
        owner_id = owner.id
    box = SimpleNamespace(
        settings=settings, engine=engine, factory=factory, world_id=wid,
        org_ids=org_ids, owner_id=owner_id,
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
                   social=100.0, user_id=None, control="AUTONOMOUS",
                   char_type="npc", created_at=0):
    with env.factory() as session:
        session.add(Character(
            id=cid, world_id=env.world_id, type=char_type,
            first_name="Res", last_name=cid, birth_date="1990-01-01",
            age=30, sex="F", alive=True, location_id=loc,
            home_location_id=HOUSE, user_id=user_id, control_mode=control,
            created_at=created_at, updated_at=created_at,
        ))
        session.add(CharacterNeeds(
            character_id=cid, hunger=hunger, thirst=thirst, energy=energy,
            hygiene=50.0, comfort=50.0, social=social, safety=50.0,
            entertainment=50.0, privacy=50.0, updated_at=0,
        ))
        session.add(CharacterPersonality(
            character_id=cid, schema_version=1, sociability=50, openness=50,
            organization=50, ambition=50, interests=[],
            source="custom", source_preset_id=None, model_version=1,
            rules_version=1, revision=1, created_at=0, updated_at=0,
        ))
        session.commit()
    return cid


def _add_food(env, loc, qty):
    with env.factory() as session:
        obj = WorldObject(
            world_id=env.world_id, location_id=loc, object_type="food_bread",
            quantity=qty, object_metadata="{}",
            owner_organization_id=env.org_ids["community"],
            owner_character_id=None,
        )
        session.add(obj)
        session.commit()
        return obj.id


def _tick(env, cid, now):
    with env.factory() as session:
        char = session.get(Character, cid)
        _advance_character(session, env.world_id, char, now, env.settings)
        session.commit()


def _progress(env, now):
    with env.factory() as session:
        progress_tick(session, env.world_id, now, env.settings)
        session.commit()


def _tasks(env, cid):
    with env.factory() as session:
        return (session.query(CharacterTask)
                .filter_by(character_id=cid)
                .order_by(CharacterTask.id).all())


def _plan(env, cid):
    with env.factory() as session:
        state = session.get(ResidentState, cid)
        return dict(state.plan) if state is not None and state.plan else None


def _proposals(env):
    with env.factory() as session:
        return session.query(ResidentProposal).order_by(
            ResidentProposal.id).all()


def _food_qty(env, object_id):
    with env.factory() as session:
        obj = session.get(WorldObject, object_id)
        return obj.quantity if obj is not None else 0


def _events(env, event_type=None, actor_id=None):
    with env.factory() as session:
        q = session.query(WorldEvent)
        if event_type:
            q = q.filter_by(event_type=event_type)
        if actor_id:
            q = q.filter_by(actor_id=actor_id)
        return q.order_by(WorldEvent.id).all()


def _meal_pair(env, food_qty=3):
    _add_character(env, "res-host", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "res-guest", KITCHEN)
    return _add_food(env, KITCHEN, food_qty)


# ---------- NPC-NPC agreement, zero players ----------

def test_npc_npc_agreed_meal_zero_players(env):
    food_id = _meal_pair(env)
    _progress(env, 0)

    props = _proposals(env)
    assert len(props) == 1
    prop = props[0]
    assert prop.initiator_id == "res-host"
    assert prop.recipient_id == "res-guest"
    assert prop.kind == "shared_meal"
    assert prop.decision == "accepted"
    assert prop.state in ("accepted", "running")
    assert prop.host_task_id is not None and prop.guest_task_id is not None
    assert prop.host_task_id != prop.guest_task_id

    host_tasks = _tasks(env, "res-host")
    guest_tasks = _tasks(env, "res-guest")
    assert [t.task_type for t in host_tasks] == ["SHARED_MEAL"]
    assert [t.task_type for t in guest_tasks] == ["SHARED_MEAL"]
    host_params = json.loads(host_tasks[0].parameters)
    guest_params = json.loads(guest_tasks[0].parameters)
    assert host_params["proposal_role"] == "host"
    assert guest_params["proposal_role"] == "guest"
    assert host_params["resident_proposal_id"] == prop.id
    assert guest_params["resident_proposal_id"] == prop.id
    assert "food_bindings" not in guest_params  # occupation only

    _progress(env, 45)
    assert _food_qty(env, food_id) == 1  # exactly the 2 bound units
    social = [e for e in _events(env, "SOCIAL_INTERACTION")
              if json.loads(e.payload or "{}").get("activity") == "shared_meal"]
    assert len(social) == 1  # exactly one social consequence
    with env.factory() as session:
        prop2 = session.get(ResidentProposal, prop.id)
        assert prop2.state == "completed"
        assert prop2.outcome_event_id == social[0].id
        a, b = sorted(["res-host", "res-guest"])
        rel = session.query(Relationship).filter_by(
            world_id=env.world_id, character_a=a, character_b=b).one()
        assert rel.affection == 2.0  # applied once, by the host only
        # No player characters exist in this world at all.
        assert session.query(Character).filter(
            Character.user_id.isnot(None)).count() == 0
        # No letters / reply loops between the pair.
        assert session.query(Message).count() == 0


def test_meal_knowledge_participants_and_silent_observers(env):
    _meal_pair(env)
    _add_character(env, "res-witness", KITCHEN)   # local, silent
    _add_character(env, "res-remote", HOUSE)      # remote, silent
    _progress(env, 0)
    _progress(env, 45)

    with env.factory() as session:
        rows = session.query(ResidentKnowledge).filter_by(
            world_id=env.world_id, predicate="shared_meal").all()
        by_pair = {(r.knower_id, r.subject_id): r for r in rows}
        # Two distinct private participation records.
        assert by_pair[("res-host", "res-guest")].source_kind == "participation"
        assert by_pair[("res-guest", "res-host")].source_kind == "participation"
        assert by_pair[("res-host", "res-guest")].access_scope == "private"
        # Local witness: observation of the visible host action only.
        wit = by_pair[("res-witness", "res-host")]
        assert wit.source_kind == "observation"
        # Remote resident learned nothing.
        assert ("res-remote", "res-host") not in by_pair
        assert ("res-remote", "res-guest") not in by_pair
        # Private predicates never project into inference.
        from app.social.knowledge import project_knowledge

        proj = project_knowledge(session, env.world_id, "res-host", "res-host")
        assert all(p["predicate"] != "shared_meal" for p in proj)
        # No attitude evolution in S3 from meal evidence.
        assert session.query(ResidentAttitude).filter_by(
            world_id=env.world_id, from_id="res-host",
            to_id="res-guest").first() is None


def test_no_private_leakage_in_events(env):
    _meal_pair(env)
    _progress(env, 0)
    _progress(env, 45)
    for e in _events(env):
        payload = e.payload or ""
        assert "resident_proposal" not in payload
        assert "shared_meal:" not in payload
        assert "proposal_role" not in payload
        assert "distrust" not in payload
        assert "food_bindings" not in payload


# ---------- invitee evaluation variants ----------

def test_busy_invitee_postpones(env):
    _add_character(env, "res-host", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "res-guest", KITCHEN)
    food_id = _add_food(env, KITCHEN, 3)
    with env.factory() as session:
        session.add(CharacterTask(
            character_id="res-guest", priority=0, task_type="WORK",
            status="active", source="need", parameters="{}",
            created_at=0, started_at=0, ends_at=480))
        session.commit()
    _tick(env, "res-host", 0)
    props = _proposals(env)
    assert len(props) == 1
    assert props[0].state == "postponed"
    assert props[0].decision == "postponed"
    assert props[0].reason_code == "busy"
    assert all(t.task_type != "SHARED_MEAL" for t in _tasks(env, "res-host"))
    assert _food_qty(env, food_id) == 3
    # Guest's own work is untouched.
    assert _tasks(env, "res-guest")[0].status == "active"


def test_distrust_declines_and_host_plans_ordinarily(env):
    _meal_pair(env)
    with env.factory() as session:
        session.add(ResidentAttitude(
            world_id=env.world_id, from_id="res-guest", to_id="res-host",
            trust=-50.0, respect=0.0, revision=1, updated_game=0))
        session.commit()
    _tick(env, "res-host", 0)
    props = _proposals(env)
    assert len(props) == 1
    assert props[0].state == "declined"
    assert props[0].reason_code == "distrust"
    # Refusal returns control to ordinary planning (no meal, no food).
    assert all(t.task_type != "SHARED_MEAL" for t in _tasks(env, "res-host"))
    assert _events(env, "SOCIAL_INTERACTION") == []


def test_cooldown_after_postpone_blocks_same_day_retry(env):
    _add_character(env, "res-host", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "res-guest", KITCHEN)
    _add_food(env, KITCHEN, 3)
    with env.factory() as session:
        session.add(CharacterTask(
            character_id="res-guest", priority=0, task_type="WORK",
            status="active", source="need", parameters="{}",
            created_at=0, started_at=0, ends_at=480))
        session.commit()
    _tick(env, "res-host", 0)
    assert _proposals(env)[0].state == "postponed"
    plan = _plan(env, "res-host")
    retry_at = plan["retry_at_game"]
    # Guest frees up, but the pair/motive cooldown still applies today.
    with env.factory() as session:
        session.query(CharacterTask).filter_by(
            character_id="res-guest").delete()
        session.commit()
    _tick(env, "res-host", retry_at)
    assert len(_proposals(env)) == 1  # no second attempt same day
    assert all(t.task_type != "SHARED_MEAL" for t in _tasks(env, "res-host"))


def test_critical_invitee_postpones(env):
    _add_character(env, "res-host", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "res-guest", KITCHEN, hunger=5.0)
    _add_food(env, KITCHEN, 3)
    _tick(env, "res-host", 0)
    props = _proposals(env)
    assert len(props) == 1
    assert props[0].state == "postponed"
    assert props[0].reason_code == "critical_need"


# ---------- competition ----------

def test_food_competition_exactly_one_meal(env):
    _add_character(env, "res-m1", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "res-m2", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "res-apartner", KITCHEN)
    food_id = _add_food(env, KITCHEN, 2)
    _progress(env, 0)
    _progress(env, 45)
    assert _food_qty(env, food_id) == 0
    meals = [e for e in _events(env, "SOCIAL_INTERACTION")
             if json.loads(e.payload or "{}").get("activity") == "shared_meal"]
    assert len(meals) == 1
    completed = [p for p in _proposals(env) if p.state == "completed"]
    assert len(completed) == 1


def test_reversed_iteration_order_still_one_meal(env):
    # Insertion order reversed vs the competition test above.
    _add_character(env, "res-apartner", KITCHEN)
    _add_character(env, "res-m2", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "res-m1", KITCHEN, hunger=100.0, social=0.0)
    food_id = _add_food(env, KITCHEN, 2)
    _progress(env, 0)
    _progress(env, 45)
    assert _food_qty(env, food_id) == 0
    meals = [e for e in _events(env, "SOCIAL_INTERACTION")
             if json.loads(e.payload or "{}").get("activity") == "shared_meal"]
    assert len(meals) == 1


def test_concurrent_clients_one_agreement(env):
    """Two sessions decide for the same host back-to-back: the unique
    (world, initiator, recipient, kind, day) identity admits one row."""
    _meal_pair(env)
    with env.factory() as session:
        host = session.get(Character, "res-host")
        guest = session.get(Character, "res-guest")
        r1, c1 = proposals.create_proposal(
            session, env.world_id, host.id, guest.id,
            proposals.KIND_SHARED_MEAL, proposals.MOTIVE_SHARED_MEAL,
            {"kitchen_id": KITCHEN}, 0, 165)
        session.commit()
    with env.factory() as session:
        host = session.get(Character, "res-host")
        guest = session.get(Character, "res-guest")
        r2, c2 = proposals.create_proposal(
            session, env.world_id, host.id, guest.id,
            proposals.KIND_SHARED_MEAL, proposals.MOTIVE_SHARED_MEAL,
            {"kitchen_id": KITCHEN}, 0, 165)
        session.commit()
    assert c1 is True and c2 is False
    assert r1.id == r2.id
    assert len(_proposals(env)) == 1


# ---------- restart / frozen clock / expiry ----------

def test_restart_mid_agreement(env):
    food_id = _meal_pair(env)
    _progress(env, 0)
    assert _proposals(env)[0].state in ("accepted", "running")
    _restart(env)
    _progress(env, 45)
    assert _food_qty(env, food_id) == 1
    assert _proposals(env)[0].state == "completed"
    meals = [e for e in _events(env, "SOCIAL_INTERACTION")
             if json.loads(e.payload or "{}").get("activity") == "shared_meal"]
    assert len(meals) == 1


def test_frozen_clock_no_duplicate_decisions(env):
    _meal_pair(env)
    _progress(env, 0)
    _progress(env, 0)
    _progress(env, 0)
    assert len(_proposals(env)) == 1
    assert len(_tasks(env, "res-host")) == 1
    assert len(_tasks(env, "res-guest")) == 1


def test_expiry_equality_unstarted(env):
    _add_character(env, "res-a", KITCHEN)
    _add_character(env, "res-b", KITCHEN)
    with env.factory() as session:
        row, created = proposals.create_proposal(
            session, env.world_id, "res-a", "res-b",
            proposals.KIND_PLAYER_CONTACT, proposals.MOTIVE_WITNESSED_UNLOAD,
            {"location_id": KITCHEN}, 0, 120)
        session.commit()
        pid = row.id
    with env.factory() as session:
        assert proposals.expire_and_settle(session, env.world_id, 119,
                                          env.settings) == 0
        session.commit()
        assert session.get(ResidentProposal, pid).state == "offered"
    with env.factory() as session:
        assert proposals.expire_and_settle(session, env.world_id, 120,
                                          env.settings) == 1
        session.commit()
        assert session.get(ResidentProposal, pid).state == "expired"


# ---------- death / cancel release ----------

def test_death_releases_partner_without_effects(env):
    food_id = _meal_pair(env)
    _progress(env, 0)
    assert _proposals(env)[0].state in ("accepted", "running")
    with env.factory() as session:
        guest = session.get(Character, "res-guest")
        guest.alive = False
        guest.death_game_timestamp = 10
        guest.death_cause = "test"
        session.commit()
    _progress(env, 10)
    prop = _proposals(env)[0]
    assert prop.state == "failed"
    assert _food_qty(env, food_id) == 3
    assert _events(env, "SOCIAL_INTERACTION") == []
    host_tasks = _tasks(env, "res-host")
    assert host_tasks[0].status in ("failed", "cancelled")


def test_cancelled_host_task_releases_guest(env):
    food_id = _meal_pair(env)
    _progress(env, 0)
    with env.factory() as session:
        host_task = session.query(CharacterTask).filter_by(
            character_id="res-host", task_type="SHARED_MEAL").one()
        host_task.status = "cancelled"  # admin-cancel writer shape
        session.commit()
    _progress(env, 10)
    prop = _proposals(env)[0]
    assert prop.state == "failed"
    guest_tasks = _tasks(env, "res-guest")
    assert guest_tasks[0].status in ("failed", "cancelled")
    assert _food_qty(env, food_id) == 3
    assert _events(env, "SOCIAL_INTERACTION") == []


# ---------- player initiative (D6) ----------

def _seed_player(env, resident_id, *, contact=None, present=True):
    """Player at the kitchen + verified-unload knowledge by resident."""
    with env.factory() as session:
        user = make_user(session, "s3_player", "s3p@example.test")
        session.commit()
        player = Character(
            id="plr-s3", world_id=env.world_id, type="player",
            first_name="Иван", last_name="Петров", birth_date="1990-01-01",
            age=36, sex="M", alive=True, location_id=KITCHEN,
            home_location_id=HOUSE, user_id=user.id, control_mode="DIRECT",
            created_at=0, updated_at=0,
        )
        session.add(player)
        session.add(CharacterNeeds(
            character_id="plr-s3", hunger=50.0, thirst=50.0, energy=50.0,
            hygiene=50.0, comfort=50.0, social=50.0, safety=50.0,
            entertainment=50.0, privacy=50.0, updated_at=0))
        session.add(CharacterPersonality(
            character_id="plr-s3", schema_version=1, sociability=50,
            openness=50, organization=50, ambition=50, interests=[],
            source="custom", source_preset_id=None, model_version=1,
            rules_version=1, revision=1, created_at=0, updated_at=0))
        ev = WorldEvent(
            world_id=env.world_id, event_type="TASK_COMPLETED",
            actor_id="plr-s3", payload="{}", game_timestamp=10)
        session.add(ev)
        session.flush()
        from app.social.knowledge import admit_verified_work

        admit_verified_work(
            session, world_id=env.world_id, knower_id=resident_id,
            subject_id="plr-s3", root_event_id=ev.id, occurred_game=10,
            learned_game=10, source_kind="observation",
            source_actor_id="plr-s3", access_scope="shareable",
            confidence=0.9)
        if present:
            session.add(CharacterPresence(
                character_id="plr-s3", world_id=env.world_id,
                owner_id=user.id, state="PRESENT", epoch=1,
                session_generation="s3-gen",
                expires_at=time.time() + 3600, updated_at=0))
        session.commit()
        if contact is not None:
            from app.social.consent import set_resident_contact_preference

            resident = session.get(Character, resident_id)
            set_resident_contact_preference(
                session, env.world_id, 20, player, resident, contact)
            session.commit()
        return user


def test_player_invitation_requires_contact_and_presence(env):
    _add_character(env, "res-wit", KITCHEN)
    _seed_player(env, "res-wit", contact=None, present=True)
    with env.factory() as session:
        resident = session.get(Character, "res-wit")
        # Absent preference row fails closed.
        assert proposals.maybe_send_player_invitation(
            session, env.world_id, resident, 100, env.settings,
            present_player_ids={"plr-s3"}) is None
    with env.factory() as session:
        from app.social.consent import set_resident_contact_preference

        player = session.get(Character, "plr-s3")
        resident = session.get(Character, "res-wit")
        set_resident_contact_preference(
            session, env.world_id, 100, player, resident, "granted")
        session.commit()
    with env.factory() as session:
        resident = session.get(Character, "res-wit")
        row = proposals.maybe_send_player_invitation(
            session, env.world_id, resident, 100, env.settings,
            present_player_ids={"plr-s3"})
        assert row is not None
        assert row.kind == "player_contact"
        assert row.state == "offered"
        session.commit()
    # One per hour: an immediate second attempt sends nothing.
    with env.factory() as session:
        resident = session.get(Character, "res-wit")
        assert proposals.maybe_send_player_invitation(
            session, env.world_id, resident, 110, env.settings,
            present_player_ids={"plr-s3"}) is None


def test_player_decline_via_api_and_projection(env):
    _add_character(env, "res-wit", KITCHEN)
    user = _seed_player(env, "res-wit", contact="granted", present=True)
    with env.factory() as session:
        resident = session.get(Character, "res-wit")
        row = proposals.maybe_send_player_invitation(
            session, env.world_id, resident, 100, env.settings,
            present_player_ids={"plr-s3"})
        assert row is not None
        pid = row.id
        session.commit()
    app = create_app(env.settings, env.factory)
    client = auth_client(app, env.settings, user)
    with client:
        r = client.get("/resident-proposals")
        assert r.status_code == 200, r.text
        listed = r.json()["proposals"]
        assert [p["id"] for p in listed] == [pid]
        assert listed[0]["initiator_id"] == "res-wit"
        # Owner-only: no decision/reason fields leak in projection.
        assert "reason_code" not in listed[0]
        r = client.post(f"/resident-proposals/{pid}/decline", json={},
                        headers={"Idempotency-Key": str(uuid.uuid4())})
        assert r.status_code == 200, r.text
        assert r.json()["state"] == "declined"
        r = client.get("/resident-proposals")
        assert r.json()["proposals"] == []
    with env.factory() as session:
        assert session.get(ResidentProposal, pid).state == "declined"
        # Decline wrote no message and no task.
        assert session.query(Message).count() == 0
        assert session.query(CharacterTask).filter_by(
            character_id="plr-s3").count() == 0


def test_player_invitation_expires_when_ignored(env):
    _add_character(env, "res-wit", KITCHEN)
    _seed_player(env, "res-wit", contact="granted", present=True)
    with env.factory() as session:
        resident = session.get(Character, "res-wit")
        row = proposals.maybe_send_player_invitation(
            session, env.world_id, resident, 100, env.settings,
            present_player_ids={"plr-s3"})
        assert row is not None
        pid = row.id
        session.commit()
    with env.factory() as session:
        proposals.expire_and_settle(session, env.world_id, 100 + 120,
                                    env.settings)
        session.commit()
        assert session.get(ResidentProposal, pid).state == "expired"
        assert proposals.project_player_proposals(
            session, env.world_id, "plr-s3", 100 + 120) == []


def test_contact_preference_api(env):
    _add_character(env, "res-wit", KITCHEN)
    user = _seed_player(env, "res-wit", contact=None, present=True)
    app = create_app(env.settings, env.factory)
    client = auth_client(app, env.settings, user)
    with client:
        r = client.post("/interactions/resident-contact", json={
            "npc_id": "res-wit", "permission": "declined"},
            headers={"Idempotency-Key": str(uuid.uuid4())})
        assert r.status_code == 200, r.text
        assert r.json()["permission"] == "declined"
        assert r.json()["category"] == "resident_contact"
    with env.factory() as session:
        resident = session.get(Character, "res-wit")
        assert proposals.maybe_send_player_invitation(
            session, env.world_id, resident, 100, env.settings,
            present_player_ids={"plr-s3"}) is None


def test_schema_pin_68_tables(env):
    from sqlalchemy import inspect as sqla_inspect

    names = set(sqla_inspect(env.engine).get_table_names())
    assert "resident_proposals" in names
    assert len(names) == 68


# ---------- fix round (peer REQUEST_CHANGES) ----------

def _settings_off(env):
    return env.settings.model_copy(update={
        "world": env.settings.world.model_copy(update={
            "presence_authority_enabled": False,
        }),
    })


def _affection(env, a, b, value):
    with env.factory() as session:
        x, y = sorted([a, b])
        session.add(Relationship(
            world_id=env.world_id, character_a=x, character_b=y,
            affection=value, updated_at=0))
        session.commit()


def test_forged_params_cannot_touch_victim_proposal(env):
    food_id = _meal_pair(env)
    _progress(env, 0)
    victim = _proposals(env)[0]
    assert victim.state in ("accepted", "running")
    user = _seed_player(env, "res-host", contact=None, present=False)
    app = create_app(_settings_off(env), env.factory)
    client = auth_client(app, env.settings, user)
    with client:
        r = client.post("/actions", json={
            "character_id": "plr-s3", "action_type": "SHARED_MEAL",
            "params": {
                "resident_proposal_id": victim.id,
                "proposal_role": "guest",
                "food_bindings": [{"object_id": food_id, "quantity": 99}],
                "resident_plan_id": "forged",
            }}, headers={"Idempotency-Key": str(uuid.uuid4())})
        assert r.status_code in (200, 201), r.text
    with env.factory() as session:
        prop = session.get(ResidentProposal, victim.id)
        assert prop.state in ("accepted", "running")
        assert prop.host_task_id is not None
        task = session.query(CharacterTask).filter_by(
            character_id="plr-s3").order_by(CharacterTask.id.desc()).first()
        assert task is not None
        params = json.loads(task.parameters)
        for key in ("resident_proposal_id", "proposal_role",
                    "food_bindings", "resident_plan_id"):
            assert key not in params, key
    assert _food_qty(env, food_id) == 3  # nothing consumed by forgery


def test_guest_role_forgery_cannot_skip_effects(env):
    _add_character(env, "res-guest", KITCHEN)
    food_id = _add_food(env, KITCHEN, 3)
    user = _seed_player(env, "res-guest", contact=None, present=False)
    app = create_app(_settings_off(env), env.factory)
    client = auth_client(app, env.settings, user)
    with client:
        r = client.post("/actions", json={
            "character_id": "plr-s3", "action_type": "SHARED_MEAL",
            "params": {"proposal_role": "guest"}},
            headers={"Idempotency-Key": str(uuid.uuid4())})
        assert r.status_code in (200, 201), r.text
    # Completion applies the ordinary meal effects (not skipped).
    # DIRECT clamp: first tick activates at 45, second completes at 90.
    with env.factory() as session:
        char = session.get(Character, "plr-s3")
        _advance_character(session, env.world_id, char, 45, _settings_off(env))
        session.commit()
    with env.factory() as session:
        char = session.get(Character, "plr-s3")
        _advance_character(session, env.world_id, char, 90, _settings_off(env))
        session.commit()
    assert _food_qty(env, food_id) == 1  # exactly 2 consumed


def test_guest_idle_shared_interval_no_divergence(env):
    _meal_pair(env)
    with env.factory() as session:
        session.add(CharacterTask(
            character_id="res-guest", priority=0, task_type="IDLE",
            status="active", source="need", parameters="{}",
            created_at=0, started_at=0, ends_at=480))
        session.commit()
    _progress(env, 0)
    prop = _proposals(env)[0]
    assert prop.state in ("accepted", "running")
    _progress(env, 45)
    assert _proposals(env)[0].state == "completed"
    guest_meal = [t for t in _tasks(env, "res-guest")
                  if t.task_type == "SHARED_MEAL"]
    assert len(guest_meal) == 1
    # Shared interval, not the IDLE task's far-future ends_at.
    assert guest_meal[0].started_at == 0
    assert guest_meal[0].ends_at == 45
    assert guest_meal[0].status == "completed"


def test_highest_affection_busy_then_second_free_invited(env):
    _add_character(env, "res-host", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "res-aaa", KITCHEN)
    _add_character(env, "res-bbb", KITCHEN)
    _add_food(env, KITCHEN, 3)
    _affection(env, "res-host", "res-aaa", 50.0)
    with env.factory() as session:
        session.add(CharacterTask(
            character_id="res-aaa", priority=0, task_type="WORK",
            status="active", source="need", parameters="{}",
            created_at=0, started_at=0, ends_at=480))
        session.commit()
    _tick(env, "res-host", 0)
    props = _proposals(env)
    by_recipient = {p.recipient_id: p for p in props}
    assert by_recipient["res-aaa"].state == "postponed"
    assert by_recipient["res-bbb"].state in ("accepted", "running")


def test_anna_excluded_second_invited(env):
    from app.simulation.engine import offer_anna_character_id

    anna_id = offer_anna_character_id(env.world_id)
    _add_character(env, "res-host", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, anna_id, KITCHEN)
    _add_character(env, "res-bbb", KITCHEN)
    _add_food(env, KITCHEN, 3)
    _affection(env, "res-host", anna_id, 50.0)
    _tick(env, "res-host", 0)
    props = _proposals(env)
    assert all(p.recipient_id != anna_id for p in props)
    assert any(p.recipient_id == "res-bbb"
               and p.state in ("accepted", "running") for p in props)


def test_no_backdating_on_catchup(env):
    _meal_pair(env)
    with env.factory() as session:
        host = session.get(Character, "res-host")
        resident_module.get_or_create_state(session, host, 0)
        session.commit()
        result = resident_module.decide(
            session, env.world_id, host, 500, env.settings, 0)
        session.commit()
    assert result["handled"] is True
    assert _proposals(env) == []


def test_rate_limit_one_outgoing_per_hour(env):
    _add_character(env, "res-host", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "res-aaa", KITCHEN)
    _add_character(env, "res-bbb", KITCHEN)
    food_id = _add_food(env, KITCHEN, 5)
    # One outgoing attempt already made this game hour (direct row).
    with env.factory() as session:
        _row, created = proposals.create_proposal(
            session, env.world_id, "res-host", "res-aaa",
            proposals.KIND_SHARED_MEAL, proposals.MOTIVE_SHARED_MEAL,
            {"kitchen_id": KITCHEN}, 0, 165)
        assert created
        session.commit()
    # Same hour, different partner: rate limit blocks the new attempt.
    with env.factory() as session:
        host = session.get(Character, "res-host")
        state = resident_module.get_or_create_state(session, host, 30)
        session.commit()
        candidate = SimpleNamespace(
            action_type="SHARED_MEAL", needs_move_location_id=None)
        ok = resident_module._try_agreed_meal(
            session, env.world_id, host, state, 30, 30, env.settings,
            candidate,
            {"target_id": "res-bbb",
             "food_bindings": [{"object_id": food_id, "quantity": 2}]})
        session.commit()
    assert ok is False
    assert all(p.recipient_id != "res-bbb" for p in _proposals(env))


def test_pair_day_both_directions_blocked(env):
    _add_character(env, "res-a", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "res-b", KITCHEN)
    food_id = _add_food(env, KITCHEN, 3)
    with env.factory() as session:
        row, created = proposals.create_proposal(
            session, env.world_id, "res-a", "res-b",
            proposals.KIND_SHARED_MEAL, proposals.MOTIVE_SHARED_MEAL,
            {"kitchen_id": KITCHEN}, 0, 165)
        assert created
        row.state = "completed"
        session.commit()
    with env.factory() as session:
        host = session.get(Character, "res-b")
        state = resident_module.get_or_create_state(session, host, 10)
        session.commit()
        candidate = SimpleNamespace(
            action_type="SHARED_MEAL", needs_move_location_id=None)
        ok = resident_module._try_agreed_meal(
            session, env.world_id, host, state, 10, 10, env.settings,
            candidate,
            {"target_id": "res-a",
             "food_bindings": [{"object_id": food_id, "quantity": 2}]})
        session.commit()
    assert ok is False
    assert len(_proposals(env)) == 1


def test_concurrent_threads_one_agreement(env):
    import threading

    _add_character(env, "res-a", KITCHEN)
    _add_character(env, "res-b", KITCHEN)
    barrier = threading.Barrier(2)
    results = []

    def _worker():
        with env.factory() as session:
            barrier.wait(timeout=10)
            _row, created = proposals.create_proposal(
                session, env.world_id, "res-a", "res-b",
                proposals.KIND_SHARED_MEAL, proposals.MOTIVE_SHARED_MEAL,
                {"kitchen_id": KITCHEN}, 0, 165)
            session.commit()
            results.append(created)

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(results) == [False, True]
    assert len(_proposals(env)) == 1


def test_admin_cancel_route_settles_with_records(env):
    food_id = _meal_pair(env)
    _progress(env, 0)
    prop = _proposals(env)[0]
    with env.factory() as session:
        admin = make_user(session, "s3_admin", "s3a@example.test",
                          role="admin")
        session.commit()
    app = create_app(env.settings, env.factory)
    client = auth_client(app, env.settings, admin)
    with client:
        r = client.post(f"/admin/tasks/{prop.host_task_id}/cancel")
        assert r.status_code == 200, r.text
    with env.factory() as session:
        assert session.get(ResidentProposal, prop.id).state == "failed"
        rows = session.query(ResidentKnowledge).filter_by(
            world_id=env.world_id, predicate="shared_meal_failed").all()
        pairs = {(r.knower_id, r.subject_id) for r in rows}
        assert ("res-host", "res-guest") in pairs
        assert ("res-guest", "res-host") in pairs
    assert _food_qty(env, food_id) == 3


def test_advice_owned_meal_captures_participation(env):
    from app.db.models import AiRequest

    _meal_pair(env)
    _progress(env, 0)
    prop = _proposals(env)[0]
    with env.factory() as session:
        session.add(AiRequest(
            world_id=env.world_id, character_id="res-host", task="decide",
            context={"resident_advice": {
                "predecessor_task_id": prop.host_task_id}},
            priority="background", status="done", created_at=1,
            game_timestamp=1))
        session.commit()
    _progress(env, 45)
    with env.factory() as session:
        rows = session.query(ResidentKnowledge).filter_by(
            world_id=env.world_id, predicate="shared_meal",
            source_kind="participation").all()
        assert {(r.knower_id, r.subject_id) for r in rows} == {
            ("res-host", "res-guest"), ("res-guest", "res-host")}


def test_planned_work_invitee_postpones(env):
    _add_character(env, "res-host", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "res-guest", KITCHEN)
    _add_food(env, KITCHEN, 3)
    with env.factory() as session:
        session.add(CharacterTask(
            character_id="res-guest", priority=0, task_type="WORK",
            status="planned", source="need", parameters="{}",
            created_at=0))
        session.commit()
    _tick(env, "res-host", 0)
    props = _proposals(env)
    assert len(props) == 1
    assert props[0].state == "postponed"
    assert props[0].reason_code == "busy"


def test_failed_meal_participation_records(env):
    from app.characters.health import handle_death

    _meal_pair(env)
    _progress(env, 0)
    with env.factory() as session:
        guest = session.get(Character, "res-guest")
        handle_death(session, env.world_id, 10, guest, "test", env.settings)
        session.commit()
    _progress(env, 10)
    with env.factory() as session:
        rows = session.query(ResidentKnowledge).filter_by(
            world_id=env.world_id, predicate="shared_meal_failed").all()
        pairs = {(r.knower_id, r.subject_id) for r in rows}
        assert ("res-host", "res-guest") in pairs
        assert ("res-guest", "res-host") in pairs
        assert all(r.root_event_id is not None for r in rows)


def test_unstarted_guest_interval_end_fails_pair_zero_effects(env):
    """Fix round 3 (MAJOR-2 residual): guest never started by the
    shared interval end (departed before its occupation could run)
    -> pair settles FAILED with zero meal effects (no
    consumption/restoration/affection/social event), failure records
    captured, and no double run when the guest later ticks."""
    food_id = _meal_pair(env)
    _tick(env, "res-host", 0)  # guest never advanced: task stays planned
    prop = _proposals(env)[0]
    assert prop.state in ("accepted", "running")
    guest_tasks = _tasks(env, "res-guest")
    assert guest_tasks[0].status == "planned"
    assert guest_tasks[0].started_at is None
    with env.factory() as session:
        guest = session.get(Character, "res-guest")
        guest.location_id = HOUSE  # departed before running
        session.commit()

    _tick(env, "res-host", 45)
    prop2 = _proposals(env)[0]
    assert prop2.state == "failed"
    assert _food_qty(env, food_id) == 3  # zero consumption
    assert _events(env, "SOCIAL_INTERACTION") == []
    with env.factory() as session:
        host_needs = session.get(CharacterNeeds, "res-host")
        assert host_needs.social == 0.0  # zero restoration
        a, b = sorted(["res-host", "res-guest"])
        rel = session.query(Relationship).filter_by(
            world_id=env.world_id, character_a=a, character_b=b).first()
        assert rel is None or rel.affection == 0.0  # zero affection
        rows = session.query(ResidentKnowledge).filter_by(
            world_id=env.world_id, predicate="shared_meal_failed").all()
        pairs = {(r.knower_id, r.subject_id) for r in rows}
        assert ("res-host", "res-guest") in pairs
        assert ("res-guest", "res-host") in pairs
        assert all(r.root_event_id is not None for r in rows)
    # Guest task was released, never activated late.
    guest_tasks2 = _tasks(env, "res-guest")
    assert guest_tasks2[0].status == "cancelled"
    # No double run later (ordinary SOCIALIZE may occur; no meal may).
    _progress(env, 90)
    assert _food_qty(env, food_id) == 3
    meal_events = [e for e in _events(env, "SOCIAL_INTERACTION")
                   if json.loads(e.payload or "{}").get("activity")
                   == "shared_meal"]
    assert meal_events == []
    assert _proposals(env)[0].state == "failed"


def test_player_invitation_refuses_historical_ts(env):
    _add_character(env, "res-wit", KITCHEN)
    _seed_player(env, "res-wit", contact="granted", present=True)
    with env.factory() as session:
        resident = session.get(Character, "res-wit")
        assert proposals.maybe_send_player_invitation(
            session, env.world_id, resident, 0, env.settings,
            present_player_ids={"plr-s3"}, now=500) is None
    assert _proposals(env) == []


def test_player_leave_expires_invitation(env):
    _add_character(env, "res-wit", KITCHEN)
    _seed_player(env, "res-wit", contact="granted", present=True)
    with env.factory() as session:
        resident = session.get(Character, "res-wit")
        row = proposals.maybe_send_player_invitation(
            session, env.world_id, resident, 100, env.settings,
            present_player_ids={"plr-s3"})
        assert row is not None
        pid = row.id
        session.commit()
    with env.factory() as session:
        player = session.get(Character, "plr-s3")
        player.location_id = HOUSE  # player leaves
        session.commit()
        proposals.expire_and_settle(session, env.world_id, 100 + 120,
                                    env.settings)
        session.commit()
        assert session.get(ResidentProposal, pid).state == "expired"
        assert session.query(Message).count() == 0
        assert session.query(CharacterTask).filter_by(
            character_id="plr-s3").count() == 0
