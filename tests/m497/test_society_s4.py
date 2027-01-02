"""#533 (society S4) — repeated experience ties to habits/character change.

LLM-off deterministic backend tests (D7): A/B isolated file-backed
worlds with genuine S3 episodes (no fabricated habit/evidence),
transfer to a previously unknown partner, persistence across restart,
gradual neutralization/reversal by real failed agreements,
idempotency (duplicate capture/tick/restart, observation, admin
cancellation, settlement-only guest), compatibility (empty habits,
unrelated JSON, critical/consent guards), and two-client identical
rendered explanation with read-only GETs.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from app.actions.lifecycle import _advance_character, fail_task, progress_tick
from app.api.app import create_app
from app.characters import resident as resident_module
from app.characters import resident_experience as exp533
from app.db.models import (
    Character,
    CharacterNeeds,
    CharacterPersonality,
    CharacterTask,
    Location,
    LocationLink,
    Organization,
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
from app.social.knowledge import capture_shared_meal_completion
from tests.helpers import auth_client, make_user

HOUSE, KITCHEN, WELL, SHOP, WORKSHOP, PIER, FAR = 1, 2, 3, 4, 5, 6, 99
LOCATIONS = {
    "house": (HOUSE, "house"), "kitchen": (KITCHEN, "kitchen"),
    "well": (WELL, "well"), "shop": (SHOP, "shop"),
    "workshop": (WORKSHOP, "workshop"), "pier": (PIER, "pier"),
    "far": (FAR, "house"),
}
LINKS = [(1, 2, 10), (2, 1, 10), (2, 3, 5), (3, 2, 5), (2, 4, 10), (4, 2, 10),
         (1, 5, 15), (5, 1, 15), (1, 6, 20), (6, 1, 20)]


def _make_env(tmp_path, default_settings, name):
    settings = default_settings.model_copy(update={
        "world": default_settings.world.model_copy(update={
            "presence_authority_enabled": True,
            "live_tick_enabled": False,
        }),
        "persistence": default_settings.persistence.model_copy(update={
            "db_path": str(tmp_path / f"{name}.db"),
            "snapshot_dir": str(tmp_path / f"{name}-snapshots"),
        }),
        "social": default_settings.social.model_copy(update={"enabled": True}),
        "llm": default_settings.llm.model_copy(update={"enabled": False}),
    })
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
            username=f"s4-owner-{name}", email=f"s4-{name}@example.test",
            created_at=0, session_generation="s4-gen",
        )
        session.add(owner)
        session.commit()
        org_ids = {"community": community.id, "business": business.id}
        owner_id = owner.id
    return SimpleNamespace(
        settings=settings, engine=engine, factory=factory, world_id=wid,
        org_ids=org_ids, owner_id=owner_id,
    )


@pytest.fixture
def env(tmp_path, default_settings):
    box = _make_env(tmp_path, default_settings, "s4")
    try:
        yield box
    finally:
        box.engine.dispose()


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


def _proposals(env):
    with env.factory() as session:
        return session.query(ResidentProposal).order_by(
            ResidentProposal.id).all()


def _events(env, event_type=None, actor_id=None):
    with env.factory() as session:
        q = session.query(WorldEvent)
        if event_type:
            q = q.filter_by(event_type=event_type)
        if actor_id:
            q = q.filter_by(actor_id=actor_id)
        return q.order_by(WorldEvent.id).all()


def _habit(env, cid):
    with env.factory() as session:
        state = session.get(ResidentState, cid)
        if state is None or not isinstance(state.habits, dict):
            return None
        raw = state.habits.get("shared_initiative")
        return dict(raw) if isinstance(raw, dict) else None


def _level(env, cid):
    habit = _habit(env, cid)
    return int(habit["level"]) if habit else 0


def _set_needs(env, cid, **kw):
    with env.factory() as session:
        needs = session.get(CharacterNeeds, cid)
        for key, value in kw.items():
            if key == "updated_at":
                needs.updated_at = int(value)
            else:
                setattr(needs, key, float(value))
        session.commit()


def _move(env, cid, loc):
    with env.factory() as session:
        char = session.get(Character, cid)
        char.location_id = loc
        session.commit()


def _boundary(env, cid):
    """(last task end, plan, location) for boundary ticking: ticking
    exactly at last_end (or retry_at when waiting) lands a FRESH
    decide (ts == now); arbitrary ticks land historical decides whose
    meal pilot is refused by the no-backdating guard."""
    from sqlalchemy import func

    with env.factory() as session:
        last_end = (
            session.query(func.max(CharacterTask.ends_at))
            .filter(
                CharacterTask.character_id == cid,
                CharacterTask.ends_at.isnot(None),
                CharacterTask.status != "cancelled",
            )
            .scalar()
        )
        state = session.get(ResidentState, cid)
        plan = dict(state.plan) if state is not None and isinstance(state.plan, dict) else {}
        char = session.get(Character, cid)
        return (int(last_end) if last_end is not None else None,
                plan, char.location_id if char else None)


def _tick_at_boundary(env, cid):
    last_end, plan, _loc = _boundary(env, cid)
    tick_at = last_end or 0
    retry = plan.get("retry_at_game")
    if plan.get("status") == "waiting":
        # Unstick: a waiting resident with satisfied needs never decays
        # out of the wait. Critical hunger changes the context
        # signature (reconsider trigger) and forces an EAT commit.
        _set_needs(env, cid, hunger=5.0, social=0.0)
        _add_food(env, KITCHEN, 30)  # EAT chains deplete the stock
        if retry is not None and int(retry) > tick_at:
            tick_at = int(retry)
    _tick(env, cid, tick_at)
    return tick_at


def _step_to(env, cid, target):
    """Boundary-tick until the resident's chain reaches target."""
    for _ in range(8000):
        last_end, _plan, _loc = _boundary(env, cid)
        if last_end is not None and last_end >= target:
            return last_end
        _tick_at_boundary(env, cid)
    raise AssertionError(f"step_to({cid}, {target}) did not converge")


def _await_fresh_kitchen(env, cid, ts):
    """Boundary-tick until a fresh decide at the kitchen is available
    at/after ts (same game day); returns that decide timestamp."""
    day_end = (ts // 1440 + 1) * 1440
    for _ in range(8000):
        last_end, _plan, loc = _boundary(env, cid)
        if last_end is not None and last_end >= ts and loc == KITCHEN:
            assert last_end < day_end, (cid, last_end)
            return last_end
        _tick_at_boundary(env, cid)
    raise AssertionError(f"no fresh kitchen decide for {cid} at {ts}")


def _tick_until_proposal(env, host, day):
    """Boundary-tick the host until today's first proposal exists."""
    deadline = (day + 1) * 1440
    for _ in range(8000):
        props = [p for p in _proposals(env)
                 if p.initiator_id == host and p.game_day == day]
        if props:
            return props[0]
        last_end, plan, _loc = _boundary(env, host)
        tick_at = last_end or 0
        retry = plan.get("retry_at_game")
        if plan.get("status") == "waiting":
            _set_needs(env, host, hunger=5.0, social=0.0)
            _add_food(env, KITCHEN, 30)
            if retry is not None and int(retry) > tick_at:
                tick_at = int(retry)
        if tick_at >= deadline:
            break
        _tick(env, host, tick_at)
    raise AssertionError(f"no proposal for {host} on day {day}")


def _max_evidence_id(env, cid):
    with env.factory() as session:
        from sqlalchemy import func

        value = (
            session.query(func.max(ResidentKnowledge.id))
            .filter_by(knower_id=cid, source_kind="participation")
            .filter(ResidentKnowledge.predicate.in_(
                ("shared_meal", "shared_meal_failed")))
            .scalar()
        )
        return int(value or 0)


def _process_until(env, cid, ts, min_cursor):
    """Boundary-tick until the habit cursor has consumed evidence
    >= min_cursor (processing happens inside decide())."""
    for _ in range(8000):
        habit = _habit(env, cid)
        if habit and habit["last_processed_knowledge_id"] >= min_cursor:
            return
        _tick_at_boundary(env, cid)
    raise AssertionError(f"cursor did not reach {min_cursor} for {cid}")


def _episode_success(env, host, day):
    """One genuine S3 agreed meal on the given game day; returns the
    actual guest the pilot chose."""
    _add_food(env, KITCHEN, 30)  # stepping EATs deplete the kitchen stock
    _set_needs(env, host, hunger=100.0, social=0.0, thirst=100.0, energy=100.0)
    prop = _tick_until_proposal(env, host, day)
    guest = prop.recipient_id
    start = int(prop.created_at)
    _tick(env, guest, start)
    _tick(env, host, start + 45)
    _tick(env, guest, start + 45)
    prop = [p for p in _proposals(env) if p.id == prop.id][0]
    assert prop.state == "completed", (prop.state, prop.reason_code)
    return guest


def _episode_failure(env, host, day):
    """One genuine agreed meal where BOTH tasks started and the host
    task then fails ordinarily; returns the actual guest."""
    _add_food(env, KITCHEN, 30)  # stepping EATs deplete the kitchen stock
    _set_needs(env, host, hunger=100.0, social=0.0, thirst=100.0, energy=100.0)
    prop = _tick_until_proposal(env, host, day)
    guest = prop.recipient_id
    start = int(prop.created_at)
    _tick(env, guest, start)
    with env.factory() as session:
        host_char = session.get(Character, host)
        host_task = session.get(CharacterTask, prop.host_task_id)
        guest_task = session.get(CharacterTask, prop.guest_task_id)
        assert host_task is not None and host_task.started_at is not None
        assert guest_task is not None and guest_task.started_at is not None
        fail_task(session, env.world_id, host_char, host_task, start + 10,
                  "цель недоступна")
        session.commit()
    prop2 = [p for p in _proposals(env) if p.id == prop.id][0]
    assert prop2.state == "failed"
    assert prop2.reason_code == "task_failed"
    return guest


def _build_positive(env, hero="hero"):
    """Three genuine successful episodes across days and distinct
    partners (used partners leave to the isolated location), then one
    more hero decision so the third episode is processed."""
    _add_character(env, hero, KITCHEN, hunger=100.0, social=0.0)
    _add_food(env, KITCHEN, 30)
    for partner in ("p-one", "p-two", "p-three"):
        _add_character(env, partner, KITCHEN)
    used = []
    for day in range(3):
        guest = _episode_success(env, hero, day)
        used.append(guest)
        _move(env, guest, FAR)
    assert len(set(used)) == 3, used
    _process_until(env, hero, 3 * 1440, _max_evidence_id(env, hero))
    assert _level(env, hero) == 1
    return used


def _ranking(env, cid, ts):
    with env.factory() as session:
        char = session.get(Character, cid)
        state = resident_module.get_or_create_state(session, char, ts)
        session.commit()
        feasible, _skip = resident_module._scan_feasible(
            session, env.world_id, char, ts, env.settings, state)
        winner = resident_module._deterministic_winner(feasible)
        return (
            [(c.action_type, round(float(c.score), 6)) for c, _p in feasible],
            winner[0].action_type if winner else None,
        )


# ---------- pure rule (no DB) ----------

def _ep(kid, day, sign, partner, proposal):
    return {"knowledge_id": kid, "proposal_id": proposal,
            "root_event_id": 1000 + kid, "day": day,
            "counterpart_id": partner, "sign": sign}


def test_pure_rule_window_expiry_and_step():
    habit = exp533._neutral()
    habit = exp533.reduce_episodes(habit, [
        _ep(1, 0, 1, "a", 11), _ep(2, 1, 1, "b", 12)], ts=1440)
    assert habit["level"] == 0
    assert len(habit["pending"]["episodes"]) == 2
    # Day 9: both earlier episodes expired (>7d from day 9).
    habit = exp533.reduce_episodes(habit, [_ep(3, 9, 1, "a", 13)], ts=9 * 1440)
    assert [e["knowledge_id"] for e in habit["pending"]["episodes"]] == [3]
    habit = exp533.reduce_episodes(habit, [
        _ep(4, 10, 1, "b", 14), _ep(5, 11, 1, "a", 15)], ts=11 * 1440)
    assert habit["level"] == 1
    assert habit["pending"] is None
    assert habit["receipts"][0]["previous_level"] == 0
    assert habit["receipts"][0]["new_level"] == 1
    assert habit["receipts"][0]["episode_ids"] == [3, 4, 5]


def test_pure_rule_opposite_sign_breaks_streak():
    habit = exp533._neutral()
    habit = exp533.reduce_episodes(habit, [
        _ep(1, 0, 1, "a", 11), _ep(2, 1, 1, "b", 12),
        _ep(3, 2, -1, "a", 13)], ts=2 * 1440)
    assert habit["level"] == 0
    assert habit["pending"]["sign"] == -1
    assert [e["knowledge_id"] for e in habit["pending"]["episodes"]] == [3]


def test_pure_rule_same_day_and_distinct_partners():
    habit = exp533._neutral()
    habit = exp533.reduce_episodes(habit, [
        _ep(1, 0, 1, "a", 11), _ep(2, 0, 1, "b", 12)], ts=0)
    assert len(habit["pending"]["episodes"]) == 1  # max 1/day
    habit = exp533.reduce_episodes(habit, [
        _ep(3, 1, 1, "a", 13), _ep(4, 2, 1, "a", 14)], ts=2 * 1440)
    assert habit["level"] == 0  # single distinct partner: no step yet
    assert len(habit["pending"]["episodes"]) == 3
    habit = exp533.reduce_episodes(habit, [_ep(5, 3, 1, "b", 15)], ts=3 * 1440)
    assert habit["level"] == 1
    assert habit["receipts"][0]["episode_ids"] == [1, 3, 4, 5]


def test_pure_rule_cap_consumes_window_without_receipt():
    habit = exp533._neutral()
    habit["level"] = 1
    habit = exp533.reduce_episodes(habit, [
        _ep(1, 0, 1, "a", 11), _ep(2, 1, 1, "b", 12),
        _ep(3, 2, 1, "a", 13)], ts=2 * 1440)
    assert habit["level"] == 1
    assert habit["pending"] is None
    assert habit["receipts"] == []


def test_pure_adjust_winner_margin_and_guards():
    def cand(action, score, critical=False, move=None):
        return SimpleNamespace(action_type=action, score=score,
                               critical=critical,
                               needs_move_location_id=move)

    meal = (cand("SHARED_MEAL", 10.0), {"target_id": "x"})
    busy_meal = (cand("SHARED_MEAL", 10.0), {"target_id": "x", "_target_busy": True})
    far_meal = (cand("SHARED_MEAL", 10.0, move=3), {"target_id": "x"})
    eat_close = (cand("EAT", 10.0 + exp533.HABIT_SCORE_MARGIN), {})
    eat_far = (cand("EAT", 10.0 + exp533.HABIT_SCORE_MARGIN + 0.5), {})
    crit = (cand("EAT", 500.0, critical=True), {})

    winner, reason = exp533.adjust_winner([eat_close, meal], eat_close, 1)
    assert winner is meal and reason == exp533.REASON_UP
    winner, reason = exp533.adjust_winner([eat_far, meal], eat_far, 1)
    assert winner is eat_far and reason is None
    winner, reason = exp533.adjust_winner([crit, meal], crit, 1)
    assert winner is crit and reason is None
    winner, reason = exp533.adjust_winner([eat_close, busy_meal], eat_close, 1)
    assert winner is eat_close and reason is None
    winner, reason = exp533.adjust_winner([eat_close, far_meal], eat_close, 1)
    assert winner is eat_close and reason is None
    # Negative: demote dominant meal to ordinary alternative.
    winner, reason = exp533.adjust_winner([meal, eat_close], meal, -1)
    assert winner is eat_close and reason == exp533.REASON_DOWN
    winner, reason = exp533.adjust_winner([meal], meal, -1)
    assert winner is meal and reason is None
    winner, reason = exp533.adjust_winner([meal, eat_close], meal, 0)
    assert winner is meal and reason is None


# ---------- A/B transfer (D7-1, D7-2) ----------

def test_ab_transfer_unknown_partner(tmp_path, default_settings):
    env_a = _make_env(tmp_path, default_settings, "s4a")
    env_b = _make_env(tmp_path, default_settings, "s4b")
    try:
        _build_positive(env_a)
        # World B: identical profile/seed, hero without any repetition.
        _add_character(env_b, "hero", KITCHEN, hunger=100.0, social=0.0)
        _add_food(env_b, KITCHEN, 30)
        for partner in ("p-one", "p-two", "p-three"):
            _add_character(env_b, partner, FAR)
        # Transfer setup identical in both worlds: prior partners gone
        # (isolated location), one previously unknown partner, same
        # needs/clock/resources; advice disabled (LLM off). Heroes are
        # boundary-stepped to day 10 BEFORE p-new arrives (B must not
        # accumulate any repetition), then a fresh kitchen decide is
        # awaited in each world.
        _step_to(env_a, "hero", 10 * 1440)
        _step_to(env_b, "hero", 10 * 1440)
        ts_a = _await_fresh_kitchen(env_a, "hero", 10 * 1440)
        ts_b = _await_fresh_kitchen(env_b, "hero", 10 * 1440)
        # p-new arrives only after the await loops: a fresh kitchen
        # decide during the loop would otherwise pilot a meal (and
        # teach B) before the measured tick.
        for env in (env_a, env_b):
            _add_character(env, "p-new", KITCHEN)
        # Identical needs pinned at the decide instant (no decay
        # between ranking and the committed tick).
        _add_food(env_a, KITCHEN, 30)
        _add_food(env_b, KITCHEN, 30)
        _set_needs(env_a, "hero", hunger=20.0, social=35.0,
                   thirst=100.0, energy=100.0, updated_at=ts_a)
        _set_needs(env_b, "hero", hunger=20.0, social=35.0,
                   thirst=100.0, energy=100.0, updated_at=ts_b)
        rank_a, winner_a = _ranking(env_a, "hero", ts_a)
        rank_b, winner_b = _ranking(env_b, "hero", ts_b)
        assert rank_a == rank_b, (rank_a, rank_b)
        assert winner_a == winner_b == "EAT", (winner_a, winner_b, rank_a)

        _tick(env_a, "hero", ts_a)
        _tick(env_b, "hero", ts_b)

        props_a = [p for p in _proposals(env_a)
                   if p.initiator_id == "hero" and p.game_day == 10]
        assert len(props_a) == 1
        assert props_a[0].recipient_id == "p-new"
        assert props_a[0].state in ("accepted", "running")
        assert props_a[0].decision == "accepted"
        hero_tasks_a = [t for t in _tasks(env_a, "hero")
                        if t.task_type == "SHARED_MEAL"]
        assert hero_tasks_a, "A must commit the agreed meal"

        props_b = [p for p in _proposals(env_b)
                   if p.initiator_id == "hero" and p.game_day == 10]
        assert props_b == []
        hero_tasks_b = _tasks(env_b, "hero")
        assert hero_tasks_b[-1].task_type == "EAT"
        assert all(t.task_type != "SHARED_MEAL" for t in hero_tasks_b)
    finally:
        env_a.engine.dispose()
        env_b.engine.dispose()


# ---------- persistence (D7-3) ----------

def test_persistence_mood_change_and_reopen(env):
    _build_positive(env)
    with env.factory() as session:
        state = session.get(ResidentState, "hero")
        state.mood = {"valence": 7}
        state.habits = {**state.habits, "unrelated": {"keep": 1}}
        session.commit()
    _restart(env)
    assert _level(env, "hero") == 1
    with env.factory() as session:
        state = session.get(ResidentState, "hero")
        assert state.mood == {"valence": 7}
        assert state.habits["unrelated"] == {"keep": 1}
    _tick(env, "hero", 4 * 1440)
    assert _level(env, "hero") == 1


# ---------- revision by real failures (D7-4) ----------

def test_repeated_failures_neutralize_then_reverse(env):
    _build_positive(env)
    for partner in ("f-one", "f-two", "f-three", "f-four", "f-five", "f-six"):
        _add_character(env, partner, KITCHEN)

    def fail_and_process(day):
        guest = _episode_failure(env, "hero", day)
        _move(env, guest, FAR)
        _process_until(env, "hero", (day + 1) * 1440,
                       _max_evidence_id(env, "hero"))
        return _level(env, "hero")

    assert fail_and_process(3) == 1
    assert fail_and_process(4) == 1
    assert fail_and_process(5) == 0
    assert fail_and_process(6) == 0
    assert fail_and_process(7) == 0
    assert fail_and_process(8) == -1
    habit = _habit(env, "hero")
    steps = [(r["previous_level"], r["new_level"]) for r in habit["receipts"]]
    assert steps == [(0, 1), (1, 0), (0, -1)]


# ---------- idempotency / zero-weight evidence (D7-5) ----------

def test_duplicate_capture_tick_restart_no_double_count(env):
    _build_positive(env)
    habit_before = _habit(env, "hero")
    assert len(habit_before["receipts"]) == 1
    # Duplicate capture of the first genuine completion admits nothing.
    with env.factory() as session:
        prop = session.query(ResidentProposal).filter_by(
            initiator_id="hero").order_by(ResidentProposal.id).first()
        root_id = prop.outcome_event_id
        guest_id = prop.recipient_id
        result = capture_shared_meal_completion(
            session, env.world_id, "hero", guest_id, root_id, 45,
            KITCHEN, 0, 45)
        session.commit()
    assert result["admitted"] == 0
    _move(env, "hero", HOUSE)
    _tick(env, "hero", 4 * 1440)
    _tick(env, "hero", 4 * 1440)  # frozen-clock duplicate
    _restart(env)
    _tick(env, "hero", 5 * 1440)
    habit_after = _habit(env, "hero")
    assert habit_after["level"] == 1
    assert len(habit_after["receipts"]) == 1
    assert habit_after["last_processed_knowledge_id"] == \
        habit_before["last_processed_knowledge_id"]


def test_observation_only_cannot_advance(env):
    _add_character(env, "hero", KITCHEN)
    _add_character(env, "obs-host", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "obs-guest", KITCHEN)
    _add_food(env, KITCHEN, 10)
    with env.factory() as session:
        session.add(CharacterTask(
            character_id="hero", priority=0, task_type="WORK",
            status="active", source="need", parameters="{}",
            created_at=0, started_at=0, ends_at=480))
        session.commit()
    _tick(env, "obs-host", 0)
    _tick(env, "obs-guest", 0)
    _progress(env, 45)
    with env.factory() as session:
        rows = session.query(ResidentKnowledge).filter_by(
            world_id=env.world_id, knower_id="hero",
            predicate="shared_meal").all()
        assert rows and all(r.source_kind == "observation" for r in rows)
        assert session.query(ResidentKnowledge).filter_by(
            world_id=env.world_id, knower_id="hero",
            predicate="shared_meal", source_kind="participation").count() == 0
    _tick(env, "hero", 480)
    habit = _habit(env, "hero")
    assert habit is None or habit["level"] == 0
    assert habit is None or not habit.get("pending")
    assert habit is None or habit.get("receipts") == []


def test_admin_cancellation_cannot_advance(env):
    _add_character(env, "hero", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "guest", KITCHEN)
    _add_food(env, KITCHEN, 10)
    _tick(env, "hero", 0)
    _tick(env, "guest", 0)
    prop = [p for p in _proposals(env) if p.initiator_id == "hero"][0]
    with env.factory() as session:
        admin = make_user(session, "s4_admin", "s4a@example.test", role="admin")
        session.commit()
    app = create_app(env.settings, env.factory)
    client = auth_client(app, env.settings, admin)
    with client:
        r = client.post(f"/admin/tasks/{prop.host_task_id}/cancel")
        assert r.status_code == 200, r.text
    with env.factory() as session:
        prop2 = session.get(ResidentProposal, prop.id)
        assert prop2.state == "failed"
        assert prop2.reason_code == "admin_cancelled"
        rows = session.query(ResidentKnowledge).filter_by(
            world_id=env.world_id, knower_id="hero",
            predicate="shared_meal_failed").all()
        assert rows  # evidence exists but weighs 0
    _move(env, "guest", FAR)
    for day in (1, 2, 3):
        _tick(env, "hero", day * 1440)
    habit = _habit(env, "hero")
    assert habit is None or habit["level"] == 0
    assert habit is None or not habit.get("pending")
    assert habit is None or habit.get("receipts") == []


def test_settlement_only_guest_cannot_advance(env):
    _add_character(env, "s-host", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "hero", KITCHEN)
    _add_food(env, KITCHEN, 10)
    _tick(env, "s-host", 0)  # hero (guest) never advances: never starts
    prop = [p for p in _proposals(env) if p.initiator_id == "s-host"][0]
    with env.factory() as session:
        guest_task = session.get(CharacterTask, prop.guest_task_id)
        assert guest_task.started_at is None
    _move(env, "hero", HOUSE)
    _tick(env, "s-host", 45)
    with env.factory() as session:
        prop2 = session.get(ResidentProposal, prop.id)
        assert prop2.state == "failed"
        rows = session.query(ResidentKnowledge).filter_by(
            world_id=env.world_id, knower_id="hero",
            predicate="shared_meal_failed").all()
        assert rows  # settlement evidence exists, guest never started
    _tick(env, "hero", 1440)
    habit = _habit(env, "hero")
    assert habit is None or habit["level"] == 0
    assert habit is None or not habit.get("pending")


# ---------- compatibility (D7-6) ----------

def test_empty_habits_preserve_personality_and_unrelated_json(env):
    _add_character(env, "hero", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "guest", KITCHEN)
    _add_food(env, KITCHEN, 10)
    with env.factory() as session:
        session.add(ResidentState(
            character_id="hero", schema_version=1, revision=0,
            updated_game=0, skills={}, habits={"unrelated": {"keep": 1}},
            mood={"valence": 33},
            aspiration={"key": "sustain", "params": {}, "status": "active",
                        "reconsider_on": []},
            plan=None))
        session.commit()
        before = session.get(CharacterPersonality, "hero")
        before_tuple = (before.sociability, before.openness,
                        before.organization, before.ambition,
                        list(before.interests or []))
    _episode_success(env, "hero", 0)
    _tick(env, "hero", 1440)
    with env.factory() as session:
        state = session.get(ResidentState, "hero")
        assert state.habits["unrelated"] == {"keep": 1}
        assert state.mood == {"valence": 33}
        assert state.aspiration["key"] == "sustain"
        after = session.get(CharacterPersonality, "hero")
        assert (after.sociability, after.openness, after.organization,
                after.ambition, list(after.interests or [])) == before_tuple
        habit = state.habits["shared_initiative"]
        assert habit["rule_version"] == 1
        assert len(habit["pending"]["episodes"]) == 1


def test_unknown_habit_version_fails_closed(env):
    _add_character(env, "hero", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "guest", KITCHEN)
    _add_food(env, KITCHEN, 10)
    preset = {"rule_version": 99, "level": 1, "custom": "keep-me"}
    with env.factory() as session:
        session.add(ResidentState(
            character_id="hero", schema_version=1, revision=0,
            updated_game=0, skills={}, habits={"shared_initiative": preset},
            mood={"valence": 50}, aspiration=None, plan=None))
        session.commit()
    _episode_success(env, "hero", 0)
    _tick(env, "hero", 1440)
    with env.factory() as session:
        state = session.get(ResidentState, "hero")
        assert state.habits["shared_initiative"] == preset


def test_critical_need_outranks_learned_preference(env):
    _build_positive(env)
    _step_to(env, "hero", 10 * 1440)
    _add_character(env, "p-new", KITCHEN)
    ts = _await_fresh_kitchen(env, "hero", 10 * 1440)
    _add_food(env, KITCHEN, 30)
    _set_needs(env, "hero", hunger=10.0, social=90.0,
               thirst=100.0, energy=100.0, updated_at=ts)
    _tick(env, "hero", ts)
    props = [p for p in _proposals(env)
             if p.initiator_id == "hero" and p.game_day == ts // 1440]
    assert props == []
    assert _tasks(env, "hero")[-1].task_type == "EAT"


def test_partner_refusal_preserved_under_habit(env):
    _build_positive(env)
    _step_to(env, "hero", 10 * 1440)
    ts = _await_fresh_kitchen(env, "hero", 10 * 1440)
    _add_character(env, "p-new", KITCHEN)
    with env.factory() as session:
        # Directed distrust (m496 pattern): the meal stays a feasible
        # candidate, the invitee declines in evaluation.
        session.add(ResidentAttitude(
            world_id=env.world_id, from_id="p-new", to_id="hero",
            trust=-50.0, respect=0.0, revision=1, updated_game=0))
        session.commit()
    _add_food(env, KITCHEN, 30)
    _set_needs(env, "hero", hunger=20.0, social=35.0,
               thirst=100.0, energy=100.0, updated_at=ts)
    _tick(env, "hero", ts)
    props = [p for p in _proposals(env)
             if p.initiator_id == "hero" and p.game_day == ts // 1440]
    assert props and props[0].state == "declined"
    assert all(t.task_type != "SHARED_MEAL" for t in _tasks(env, "hero")
               if t.created_at >= ts)


# ---------- two clients + rendered explanation (D7-7) ----------

def test_two_clients_identical_explanation_and_readonly_gets(env):
    _build_positive(env)
    _step_to(env, "hero", 10 * 1440)
    ts = _await_fresh_kitchen(env, "hero", 10 * 1440)
    _add_character(env, "p-new", KITCHEN)
    _add_food(env, KITCHEN, 30)
    _set_needs(env, "hero", hunger=20.0, social=35.0,
               thirst=100.0, energy=100.0, updated_at=ts)
    _tick(env, "hero", ts)
    decision_events = [
        e for e in _events(env, "RESIDENT_PLAN", actor_id="hero")
        if json.loads(e.payload or "{}").get("reason_code")
        == "learned_shared_initiative" and e.game_timestamp == ts
    ]
    assert len(decision_events) == 1
    event_id = decision_events[0].id

    with env.factory() as session:
        user1 = make_user(session, "s4_client1", "s4c1@example.test")
        user2 = make_user(session, "s4_client2", "s4c2@example.test")
        session.commit()
    app = create_app(env.settings, env.factory)
    texts = []
    for user in (user1, user2):
        client = auth_client(app, env.settings, user)
        with client:
            # Stepping generated thousands of events; page to ours.
            r = client.get(f"/world/events?since={event_id - 1}&limit=10")
            assert r.status_code == 200, r.text
            feed = r.json()
        match = [e for e in feed if e["id"] == event_id]
        assert match
        texts.append(match[0]["text"])
    assert texts[0] == texts[1]
    assert "общий стол" in texts[0]

    events_before = len(_events(env))
    habit_before = _habit(env, "hero")
    client = auth_client(app, env.settings, user1)
    with client:
        for _ in range(3):
            r = client.get("/world/events?since=0&limit=500")
            assert r.status_code == 200
    assert len(_events(env)) == events_before
    assert _habit(env, "hero") == habit_before


def test_schema_pin_68_tables(env):
    from sqlalchemy import inspect as sqla_inspect

    names = set(sqla_inspect(env.engine).get_table_names())
    assert "resident_proposals" in names
    assert len(names) == 68











# ---------- fix round: bounded receipts + zero-weight classes ----------

def test_pure_receipts_bounded_and_dedupe_horizon():
    habit = exp533._neutral()
    habit["receipts"] = [
        {"previous_level": 0, "new_level": 1, "game_ts": i,
         "rule_version": 1, "reason": "shared_initiative_up",
         "episode_ids": [i], "proposal_ids": [100 + i],
         "root_event_ids": [1000 + i]}
        for i in range(25)
    ]
    habit["last_episode_day"] = 2
    habit = exp533.reduce_episodes(habit, [
        _ep(201, 3, 1, "a", 201), _ep(202, 4, 1, "b", 202),
        _ep(203, 5, 1, "a", 203)], ts=5 * 1440)
    assert habit["level"] == 1
    assert len(habit["receipts"]) == exp533.MAX_RECEIPTS == 20
    # Oldest retained receipt is #6 (proposal 106); newest is the step.
    assert habit["receipts"][0]["proposal_ids"] == [106]
    assert habit["receipts"][-1]["proposal_ids"] == [201, 202, 203]
    # A proposal still inside the bounded horizon dedupes...
    habit = exp533.reduce_episodes(habit, [_ep(204, 6, 1, "b", 124)], ts=6 * 1440)
    assert habit["pending"] is None
    # ...while one trimmed out of the horizon counts again (the DB
    # cursor prevents redelivery; this pins the bounded horizon).
    habit = exp533.reduce_episodes(habit, [_ep(205, 7, 1, "b", 100)], ts=7 * 1440)
    assert habit["pending"] is not None
    assert [e["proposal_id"] for e in habit["pending"]["episodes"]] == [100]


def test_death_failure_zero_weight(env):
    from app.characters.health import handle_death

    _add_character(env, "hero", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "guest", KITCHEN)
    _add_food(env, KITCHEN, 10)
    prop = _tick_until_proposal(env, "hero", 0)
    start = int(prop.created_at)
    _tick(env, prop.recipient_id, start)  # both tasks started
    with env.factory() as session:
        guest = session.get(Character, prop.recipient_id)
        handle_death(session, env.world_id, start + 10, guest, "test",
                     env.settings)
        session.commit()
    _progress(env, start + 45)
    with env.factory() as session:
        prop2 = session.get(ResidentProposal, prop.id)
        assert prop2.state == "failed"
        rows = session.query(ResidentKnowledge).filter_by(
            world_id=env.world_id, knower_id="hero",
            predicate="shared_meal_failed").all()
        assert rows  # death-rooted failure evidence exists...
        roots = {session.get(WorldEvent, r.root_event_id).event_type
                 for r in rows}
        assert roots == {"CHARACTER_DIED"}  # ...but weighs 0
    _process_until(env, "hero", 1440, _max_evidence_id(env, "hero"))
    habit = _habit(env, "hero")
    assert habit is None or habit["level"] == 0
    assert habit is None or not habit.get("pending")
    assert habit is None or habit.get("receipts") == []


def test_expiry_zero_weight(env):
    # A pilot-created meal's host task starts in the creation tick, so
    # an unstarted shared-meal expiry is only reachable at sweep level
    # (m496 pattern): create the proposal directly, sweep at deadline.
    from app.social import resident_proposals as proposals532

    _add_character(env, "hero", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "guest", KITCHEN)
    _add_food(env, KITCHEN, 10)
    with env.factory() as session:
        prop, _created = proposals532.create_proposal(
            session, env.world_id, "hero", "guest",
            proposals532.KIND_SHARED_MEAL, proposals532.MOTIVE_SHARED_MEAL,
            {"kitchen_id": KITCHEN}, 0, 165)
        session.commit()
        pid = prop.id
    with env.factory() as session:
        settled = proposals532.expire_and_settle(
            session, env.world_id, 165, env.settings)
        session.commit()
    assert settled == 1
    with env.factory() as session:
        prop2 = session.get(ResidentProposal, pid)
        assert prop2.state == "expired"
        assert session.query(ResidentKnowledge).filter_by(
            world_id=env.world_id, knower_id="hero",
            predicate="shared_meal_failed").count() == 0
    for _ in range(3):
        _tick_at_boundary(env, "hero")
    habit = _habit(env, "hero")
    assert habit is None or habit["level"] == 0
    assert habit is None or not habit.get("pending")


def test_postponement_zero_weight(env):
    _add_character(env, "hero", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "guest", KITCHEN)
    _add_food(env, KITCHEN, 10)
    with env.factory() as session:
        session.add(CharacterTask(
            character_id="guest", priority=0, task_type="WORK",
            status="active", source="need", parameters="{}",
            created_at=0, started_at=0, ends_at=480))
        session.commit()
    _tick(env, "hero", 0)
    props = [p for p in _proposals(env) if p.initiator_id == "hero"]
    assert props and props[0].state == "postponed"
    assert props[0].reason_code == "busy"
    with env.factory() as session:
        assert session.query(ResidentKnowledge).filter_by(
            world_id=env.world_id, knower_id="hero").count() == 0
    _tick(env, "hero", 480)
    _tick_at_boundary(env, "hero")
    habit = _habit(env, "hero")
    assert habit is None or habit["level"] == 0
    assert habit is None or not habit.get("pending")


def test_duplicate_admin_cancel_command_zero_weight(env):
    _add_character(env, "hero", KITCHEN, hunger=100.0, social=0.0)
    _add_character(env, "guest", KITCHEN)
    _add_food(env, KITCHEN, 10)
    _tick(env, "hero", 0)
    _tick(env, "guest", 0)
    prop = [p for p in _proposals(env) if p.initiator_id == "hero"][0]
    with env.factory() as session:
        admin = make_user(session, "s4_admin2", "s4a2@example.test", role="admin")
        session.commit()
    app = create_app(env.settings, env.factory)
    client = auth_client(app, env.settings, admin)
    with client:
        r1 = client.post(f"/admin/tasks/{prop.host_task_id}/cancel")
        assert r1.status_code == 200, r1.text
        with env.factory() as session:
            count1 = session.query(ResidentKnowledge).filter_by(
                world_id=env.world_id, knower_id="hero",
                predicate="shared_meal_failed").count()
        # Duplicate command: terminal task rejects, nothing re-settles.
        r2 = client.post(f"/admin/tasks/{prop.host_task_id}/cancel")
        assert r2.status_code == 409, r2.text
    with env.factory() as session:
        assert session.get(ResidentProposal, prop.id).state == "failed"
        count2 = session.query(ResidentKnowledge).filter_by(
            world_id=env.world_id, knower_id="hero",
            predicate="shared_meal_failed").count()
    assert count1 == count2 == 1
    _move(env, "guest", FAR)
    _process_until(env, "hero", 1440, _max_evidence_id(env, "hero"))
    habit = _habit(env, "hero")
    assert habit is None or habit["level"] == 0
    assert habit is None or not habit.get("pending")
    assert habit is None or habit.get("receipts") == []


def test_negative_level_end_to_end_avoid_text(env):
    from app.events.texts import render_event_texts

    _add_character(env, "hero", KITCHEN, hunger=100.0, social=0.0)
    _add_food(env, KITCHEN, 30)
    for partner in ("n-one", "n-two", "n-three"):
        _add_character(env, partner, KITCHEN)
    for day in range(3):
        guest = _episode_failure(env, "hero", day)
        _move(env, guest, FAR)
    _process_until(env, "hero", 3 * 1440, _max_evidence_id(env, "hero"))
    assert _level(env, "hero") == -1
    habit = _habit(env, "hero")
    assert (habit["receipts"][-1]["previous_level"],
            habit["receipts"][-1]["new_level"]) == (0, -1)

    _step_to(env, "hero", 10 * 1440)
    ts = _await_fresh_kitchen(env, "hero", 10 * 1440)
    _add_character(env, "p-new", KITCHEN)
    _add_food(env, KITCHEN, 30)
    _set_needs(env, "hero", hunger=100.0, social=0.0,
               thirst=100.0, energy=100.0, updated_at=ts)
    _tick(env, "hero", ts)
    # Negative habit demotes the otherwise dominant meal: no proposal,
    # ordinary SOCIALIZE committed instead, with the avoid explanation.
    props = [p for p in _proposals(env)
             if p.initiator_id == "hero" and p.game_day == ts // 1440]
    assert props == []
    committed = [t for t in _tasks(env, "hero") if t.created_at == ts]
    assert committed and committed[0].task_type == "SOCIALIZE"
    events = [
        e for e in _events(env, "RESIDENT_PLAN", actor_id="hero")
        if e.game_timestamp == ts
        and json.loads(e.payload or "{}").get("reason_code")
        == "learned_shared_initiative_avoid"
    ]
    assert len(events) == 1
    with env.factory() as session:
        texts = render_event_texts(session, events)
    assert "реже приглашает" in texts[events[0].id]
