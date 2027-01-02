"""#531 (society S5) -- switchable local AI in autonomous decisions.

Acceptance: two admissible AI replies lead to two different confirmed
resident tasks (the non-default winner executes); on service failure
(blocked/malformed/stale/switched profile) life continues on the
deterministic S1 path. Stub + simulated OpenAI-compatible transports
only -- live runs are owned by #495 (manual/opt-in).
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from app.actions.lifecycle import _advance_character
from app.ai import gateway as ai_gateway
from app.ai import worker as ai_worker
from app.characters import resident as resident_module
from app.db.models import (
    AiRequest,
    Character,
    CharacterJob,
    CharacterNeeds,
    CharacterPersonality,
    CharacterTask,
    Job,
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
from app.events.events import EventType, log_event

HOUSE, KITCHEN, WELL, SHOP, WORKSHOP, PIER = 1, 2, 3, 4, 5, 6
LOCATIONS = {
    "house": (HOUSE, "house"), "kitchen": (KITCHEN, "kitchen"),
    "well": (WELL, "well"), "shop": (SHOP, "shop"),
    "workshop": (WORKSHOP, "workshop"), "pier": (PIER, "pier"),
}
LINKS = [(1, 2, 10), (2, 1, 10), (2, 3, 5), (3, 2, 5), (2, 4, 10), (4, 2, 10),
         (1, 5, 15), (5, 1, 15), (2, 5, 15), (5, 2, 15), (1, 6, 20), (6, 1, 20)]
ACTOR, PARTNER = "res-actor", "res-partner"


def _settings(default_settings, tmp_path, *, advice=True, llm_enabled=True,
              transport="stub", model="test-model"):
    return default_settings.model_copy(update={
        "world": default_settings.world.model_copy(update={
            "presence_authority_enabled": True,
            "live_tick_enabled": False,
        }),
        "persistence": default_settings.persistence.model_copy(update={
            "db_path": str(tmp_path / "advice.db"),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
        "social": default_settings.social.model_copy(update={"enabled": True}),
        "llm": default_settings.llm.model_copy(update={
            "enabled": llm_enabled,
            "transport": transport,
            "model_tier2": model,
            "base_url": "http://llm.test/v1",
            "resident_advice_enabled": advice,
        }),
    })


@pytest.fixture
def env(tmp_path, default_settings):
    ai_gateway.reset_resident_advice_instrumentation()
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
            username="advice-owner", email="advice-owner@example.test",
            created_at=0, session_generation="advice-gen",
        )
        session.add(owner)
        session.commit()
        org_ids = {"community": community.id, "business": business.id}
    box = SimpleNamespace(
        settings=settings, engine=engine, factory=factory, world_id=wid,
        org_ids=org_ids, tmp_path=tmp_path, default_settings=default_settings,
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
                   social=100.0):
    with env.factory() as session:
        session.add(Character(
            id=cid, world_id=env.world_id, type="npc",
            first_name="Res", last_name=cid, birth_date="1990-01-01",
            age=30, sex="F", alive=True, location_id=loc,
            home_location_id=HOUSE, user_id=None, control_mode="AUTONOMOUS",
            created_at=0, updated_at=0,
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


def _add_food(env, loc, qty):
    with env.factory() as session:
        obj = WorldObject(
            world_id=env.world_id, location_id=loc, object_type="food_bread",
            quantity=qty, object_metadata="{}",
            owner_organization_id=env.org_ids["community"],
        )
        session.add(obj)
        session.commit()
        return obj.id


def _add_job(env, cid):
    with env.factory() as session:
        job = Job(
            organization_id=env.org_ids["business"], title="cook",
            salary=10, schedule="{}", location_id=KITCHEN,
        )
        session.add(job)
        session.flush()
        session.add(CharacterJob(
            character_id=cid, job_id=job.id, started_at=0,
        ))
        session.commit()


def _setup_competing(env):
    """Actor at the kitchen: WORK + SOCIALIZE + SHARED_MEAL all feasible
    and noncritical; deterministic winner is SHARED_MEAL (dominance)."""
    _add_character(env, ACTOR, KITCHEN, social=0.0)
    _add_character(env, PARTNER, KITCHEN)
    _add_job(env, ACTOR)
    return _add_food(env, KITCHEN, 3)


def _manual_predecessor(env, task_type, start, ends, params=None):
    """Active resident predecessor task + running plan (revision 1)."""
    params = dict(params or {})
    params.setdefault("resident_plan_id", f"{ACTOR}:plan:1")
    params.setdefault("resident_revision", 1)
    with env.factory() as session:
        actor = session.get(Character, ACTOR)
        state = resident_module.get_or_create_state(session, actor, start)
        task = CharacterTask(
            character_id=ACTOR, priority=0, task_type=task_type,
            status="active", source="need",
            parameters=json.dumps(params), created_at=start,
            started_at=start, ends_at=ends,
        )
        session.add(task)
        session.flush()
        state.revision = 1
        state.plan = {
            "id": f"{ACTOR}:plan:1", "revision": 1,
            "goal_key": resident_module._GOAL_KEY.get(task_type, "sustain"),
            "activity": task_type, "grounded_params": params,
            "next_step": task_type, "task_id": task.id,
            "status": "running", "reason_code": None, "trigger": "need",
            "context_revision": 1, "reconsider_on": [], "attempts": 0,
            "retry_at_game": None, "blocked_fingerprint": None,
            "blocked_context": None, "decision_event_id": None,
            "outcome_event_id": None,
        }
        session.commit()
        return task.id


def _prefetch_manual_work(env, pick):
    """Manual WORK predecessor 0..480; prefetch at 450, advice at 460."""
    pred_id = _manual_predecessor(env, "WORK", 0, 480)
    _tick(env, ACTOR, 450)
    rows = _advice_rows(env)
    assert len(rows) == 1 and rows[0].status == "pending", rows
    with env.factory() as session:
        ai_worker.run_planning_phase(
            session, env.world_id, env.settings, 460,
            transport=PickTransport(pick))
        session.commit()
    row = _advice_rows(env)[0]
    assert row.status == "done" and row.result["intent"] == pick, row.error
    return pred_id, row


def _tick(env, cid, now, settings=None):
    with env.factory() as session:
        char = session.get(Character, cid)
        _advance_character(session, env.world_id, char, now,
                           settings or env.settings)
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


def _advice_rows(env):
    with env.factory() as session:
        rows = (
            session.query(AiRequest)
            .filter_by(world_id=env.world_id, task="decide")
            .order_by(AiRequest.id)
            .all()
        )
        return [r for r in rows if (r.context or {}).get("resident_advice")]


def _events(env, cid, event_type=None):
    with env.factory() as session:
        q = session.query(WorldEvent).filter_by(
            world_id=env.world_id, actor_id=cid)
        if event_type:
            q = q.filter_by(event_type=event_type)
        return q.order_by(WorldEvent.id).all()


def _food_qty(env, object_id):
    with env.factory() as session:
        obj = session.get(WorldObject, object_id)
        return obj.quantity if obj is not None else 0


def _set_affection(env, value):
    with env.factory() as session:
        a, b = sorted([ACTOR, PARTNER])
        rel = session.query(Relationship).filter_by(
            world_id=env.world_id, character_a=a, character_b=b).first()
        if rel is None:
            rel = Relationship(
                world_id=env.world_id, character_a=a, character_b=b,
                affection=value, updated_at=0)
            session.add(rel)
        else:
            rel.affection = value
        session.commit()


def _affection(env):
    with env.factory() as session:
        a, b = sorted([ACTOR, PARTNER])
        rel = session.query(Relationship).filter_by(
            world_id=env.world_id, character_a=a, character_b=b).first()
        return rel.affection if rel is not None else None


class PickTransport:
    """Custom stub picking one intent from the grounded candidates."""

    def __init__(self, intent):
        self.intent = intent
        self.calls = 0

    def complete(self, prompt, schema_hint, *, max_chars=None):
        self.calls += 1
        assert schema_hint == "resident_advice"
        for line in prompt.splitlines():
            if line.startswith("resident_advice_request:"):
                req = json.loads(line.split(":", 1)[1].strip())
                for c in req["candidates"]:
                    if c["intent"] == self.intent:
                        return json.dumps({
                            "candidate_id": c["candidate_id"],
                            "intent": c["intent"],
                            "addressee_id": c["addressee_id"],
                            "goal": c["goal"],
                            "object_ids": c["object_ids"],
                            "ground_event_ids": [],
                            "confidence": 0.9,
                        })
        raise AssertionError("no matching candidate in prompt")


class RaisingTransport:
    def complete(self, prompt, schema_hint, *, max_chars=None):
        raise RuntimeError("service down")


class MalformedTransport:
    def complete(self, prompt, schema_hint, *, max_chars=None):
        return json.dumps({
            "candidate_id": "WORK:-", "intent": "WORK",
            "addressee_id": None, "goal": "work", "object_ids": [],
            "ground_event_ids": [], "confidence": 0.9,
            "reason": "invented prose field",
        })


def _prefetch_and_run(env, transport, *, at=10, settings=None):
    """Tick at 0 (decide+activate predecessor, prefetch in final window),
    then run the off-loop planning consumer."""
    _tick(env, ACTOR, 0)
    rows = _advice_rows(env)
    assert len(rows) == 1 and rows[0].status == "pending", rows
    with env.factory() as session:
        ai_worker.run_planning_phase(
            session, env.world_id, settings or env.settings, at,
            transport=transport)
        session.commit()
    return _advice_rows(env)[0]


def _consumed_qty(env, object_id):
    with env.factory() as session:
        rows = session.query(WorldEvent).filter_by(
            world_id=env.world_id, event_type="ITEM_CONSUMED",
            target_id=str(object_id)).all()
    return sum(int(json.loads(e.payload or "{}").get("quantity", 1))
               for e in rows)


# ---------- two admissible replies -> two different confirmed tasks ----------

def test_advice_pick_work_executes_nondefault(env):
    _setup_competing(env)
    row = _prefetch_and_run(env, PickTransport("WORK"))
    assert row.status == "done"
    assert row.result["advice_state"] == "ready"
    assert row.result["intent"] == "WORK"
    # Worker never executes resident tasks.
    assert [t.task_type for t in _tasks(env, ACTOR)] == ["SHARED_MEAL"]

    _tick(env, ACTOR, 45)
    types = [t.task_type for t in _tasks(env, ACTOR)]
    assert types == ["SHARED_MEAL", "WORK"], types
    plan = _plan(env, ACTOR)
    assert plan["activity"] == "WORK"
    assert plan["advice_request_id"] == row.id
    assert plan["advice_candidate_id"] == "WORK:-"
    row = _advice_rows(env)[0]
    assert row.status == "consumed"
    assert row.result["task_id"] == _tasks(env, ACTOR)[1].id
    _tick(env, ACTOR, 45 + 480)
    results = [
        json.loads(e.payload or "{}") for e in _events(env, ACTOR, "RESIDENT_PLAN")
        if json.loads(e.payload or "{}").get("kind") == "step_result"
    ]
    assert any(p.get("activity") == "WORK" for p in results)
    # NPC outcome words match confirmed state: the WORK completion event
    # carries the exact task id the advice linkage recorded.
    work_task_id = [t for t in _tasks(env, ACTOR) if t.task_type == "WORK"][0].id
    completed = [
        json.loads(e.payload or "{}")
        for e in _events(env, ACTOR, "TASK_COMPLETED")
    ]
    assert any(p.get("task_id") == work_task_id for p in completed)


def test_advice_pick_socialize_executes_nondefault(env):
    _setup_competing(env)
    row = _prefetch_and_run(env, PickTransport("SOCIALIZE"))
    assert row.status == "done" and row.result["intent"] == "SOCIALIZE"

    _tick(env, ACTOR, 45)
    types = [t.task_type for t in _tasks(env, ACTOR)]
    assert types == ["SHARED_MEAL", "SOCIALIZE"], types
    assert _plan(env, ACTOR)["advice_candidate_id"] == f"SOCIALIZE:{PARTNER}"
    assert _advice_rows(env)[0].status == "consumed"


def test_stub_transport_advice_consumed(env):
    _setup_competing(env)
    row = _prefetch_and_run(env, None)  # build_transport -> StubTransport
    assert row.status == "done" and row.result["advice_state"] == "ready"
    picked = row.result["intent"]
    _tick(env, ACTOR, 45)
    assert _tasks(env, ACTOR)[1].task_type == picked
    assert _advice_rows(env)[0].status == "consumed"


def test_simulated_openai_compatible_transport(env, monkeypatch):
    _setup_competing(env)
    monkeypatch.setenv("LIFESIM_LLM_API_KEY", "test-key-not-real")
    settings = _settings(
        env.default_settings, env.tmp_path, transport="openai",
        model="sim-model")
    # Same DB path as env.settings (tmp_path/advice.db) -- reuse env.
    seen = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {
                "content": seen["content"]}}]}).encode()

    def fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode())
        prompt = body["messages"][1]["content"]
        seen["url"] = req.full_url
        for line in prompt.splitlines():
            if line.startswith("resident_advice_request:"):
                payload = json.loads(line.split(":", 1)[1].strip())
                c = next(c for c in payload["candidates"]
                         if c["intent"] == "WORK")
                seen["content"] = json.dumps({
                    "candidate_id": c["candidate_id"], "intent": c["intent"],
                    "addressee_id": c["addressee_id"], "goal": c["goal"],
                    "object_ids": c["object_ids"], "ground_event_ids": [],
                    "confidence": 0.95,
                })
        return _Resp()

    import app.ai.transports as transports

    monkeypatch.setattr(transports.urllib.request, "urlopen", fake_urlopen)
    _tick(env, ACTOR, 0, settings=settings)
    assert len(_advice_rows(env)) == 1
    with env.factory() as session:
        ai_worker.run_planning_phase(
            session, env.world_id, settings, 10)
        session.commit()
    row = _advice_rows(env)[0]
    assert row.status == "done" and row.result["intent"] == "WORK", row.error
    assert seen["url"].endswith("/chat/completions")
    # Consumption under the same (openai) profile executes WORK.
    _tick(env, ACTOR, 45, settings=settings)
    assert _tasks(env, ACTOR)[1].task_type == "WORK"
    assert _advice_rows(env)[0].status == "consumed"


# ---------- failure semantics: life continues deterministically ----------

def test_blocked_transport_life_continues(env):
    _setup_competing(env)
    row = _prefetch_and_run(env, RaisingTransport())
    assert row.status == "failed"
    _tick(env, ACTOR, 45)
    assert _tasks(env, ACTOR)[1].task_type == "SOCIALIZE"
    assert _plan(env, ACTOR)["activity"] == "SOCIALIZE"


def test_malformed_reply_rejected_life_continues(env):
    _setup_competing(env)
    row = _prefetch_and_run(env, MalformedTransport())
    assert row.status == "failed"
    _tick(env, ACTOR, 45)
    assert _tasks(env, ACTOR)[1].task_type == "SOCIALIZE"


def test_profile_switch_invalidates_advice_keeps_world(env):
    _setup_competing(env)
    _set_affection(env, 10.0)
    row = _prefetch_and_run(env, PickTransport("WORK"))
    assert row.status == "done"
    switched = _settings(
        env.default_settings, env.tmp_path, model="other-model")
    _tick(env, ACTOR, 45, settings=switched)
    row = _advice_rows(env)[0]
    assert row.status == "expired"
    assert row.result["skip_reason"] == "profile_switch"
    # Deterministic winner executes; plan/relationship/knowledge intact.
    assert _tasks(env, ACTOR)[1].task_type == "SOCIALIZE"
    # 10.0 + predecessor-meal effect (+2.0); the switch itself changed nothing.
    assert _affection(env) == 12.0
    with env.factory() as session:
        from app.db.models import ResidentKnowledge

        assert session.query(ResidentKnowledge).count() == 0
        assert session.get(ResidentState, ACTOR) is not None


def test_stale_evidence_expires_advice(env):
    _setup_competing(env)
    row = _prefetch_and_run(env, PickTransport("WORK"))
    assert row.status == "done"
    # New evidence changes the projection fingerprint after inference.
    with env.factory() as session:
        ev_id = log_event(
            session, env.world_id, 20, EventType.TASK_COMPLETED,
            actor_id=PARTNER, payload={"task_type": "WORK", "task_id": 999})
        session.commit()
        from app.social.knowledge import admit_verified_work

        admit_verified_work(
            session, world_id=env.world_id, knower_id=ACTOR,
            subject_id=PARTNER, root_event_id=ev_id, occurred_game=20,
            learned_game=20, source_kind="observation",
            source_actor_id=PARTNER)
        session.commit()
    _tick(env, ACTOR, 45)
    row = _advice_rows(env)[0]
    assert row.status == "expired"
    assert row.result["skip_reason"] == "stale_evidence"
    assert _tasks(env, ACTOR)[1].task_type == "SOCIALIZE"


def test_expired_advice_never_replayed(env):
    _setup_competing(env)
    _tick(env, ACTOR, 0)
    assert len(_advice_rows(env)) == 1
    transport = PickTransport("WORK")
    with env.factory() as session:
        # Fresh clock past the deadline (45 + grace 120): expiry before
        # claim, transport never called, no replay.
        ai_worker.run_planning_phase(
            session, env.world_id, env.settings, 200, transport=transport)
        session.commit()
    row = _advice_rows(env)[0]
    assert transport.calls == 0
    assert row.status == "failed"
    assert row.error == "advice expired"
    _tick(env, ACTOR, 45)
    assert _tasks(env, ACTOR)[1].task_type == "SOCIALIZE"


def test_duplicate_consumption_exactly_once(env):
    _setup_competing(env)
    _prefetch_and_run(env, PickTransport("WORK"))
    _tick(env, ACTOR, 45)
    _tick(env, ACTOR, 46)
    _tick(env, ACTOR, 60)
    work_tasks = [t for t in _tasks(env, ACTOR) if t.task_type == "WORK"]
    assert len(work_tasks) == 1
    assert _advice_rows(env)[0].status == "consumed"
    with env.factory() as session:
        assert session.query(AiRequest).filter_by(status="consumed").count() == 1


def test_restart_between_advice_and_decision(env):
    _setup_competing(env)
    _prefetch_and_run(env, PickTransport("WORK"))
    _restart(env)
    _tick(env, ACTOR, 45)
    assert _tasks(env, ACTOR)[1].task_type == "WORK"
    assert _advice_rows(env)[0].status == "consumed"


def test_reclaimed_claim_late_finalize_is_noop(env):
    _setup_competing(env)
    _tick(env, ACTOR, 0)
    assert len(_advice_rows(env)) == 1
    with env.factory() as session:
        claimed = ai_worker._claim_planning_request(session, env.world_id, 10)
        assert claimed is not None
        request_id, token, epoch = claimed
        reaped = ai_worker._reap_stale_claims(session, env.world_id, 1000)
        assert reaped == 1
        # Late worker finalizes with the reclaimed token: silent no-op.
        ai_worker._finalize_planning(
            session, env.world_id, env.settings, request_id, token, epoch,
            1000, {"candidate_id": "WORK:-"}, "")
        session.commit()
    row = _advice_rows(env)[0]
    assert row.status == "pending"


def test_partner_departure_expires_social_advice(env):
    _setup_competing(env)
    pred_id, _row = _prefetch_manual_work(env, "SOCIALIZE")
    with env.factory() as session:
        session.get(Character, PARTNER).location_id = HOUSE
        session.commit()
    _tick(env, ACTOR, 480)  # WORK predecessor completes unaffected
    row = _advice_rows(env)[0]
    assert row.status == "expired"
    assert row.result["skip_reason"] == "candidate_no_longer_feasible"
    tasks = _tasks(env, ACTOR)
    assert tasks[0].id == pred_id and tasks[0].status == "completed"
    assert all(t.task_type != "SOCIALIZE" for t in tasks)


def test_partner_refusal_at_completion_no_effect(env):
    food_id = _setup_competing(env)
    _prefetch_and_run(env, PickTransport("SOCIALIZE"))
    _set_affection(env, -70.0)
    _tick(env, ACTOR, 45)
    # Bound meal fails consent recheck: no food consumed, no interaction.
    assert _food_qty(env, food_id) == 3
    assert _consumed_qty(env, food_id) == 0
    assert _events(env, ACTOR, "SOCIAL_INTERACTION") == []
    plan = _plan(env, ACTOR)
    assert plan["status"] == "waiting"
    assert plan["reason_code"] == "partner_refused"
    # D7: the actual failure event links directly to the failed task.
    failed = [
        json.loads(e.payload or "{}")
        for e in _events(env, ACTOR, "TASK_FAILED")
    ]
    assert failed and failed[-1]["task_id"] == _tasks(env, ACTOR)[0].id
    # NPC words match confirmed state: the rendered refusal names the
    # refused partner reason for the bound meal that never happened.
    from app.events.texts import render_event_texts

    with env.factory() as session:
        rows = (
            session.query(WorldEvent)
            .filter_by(world_id=env.world_id, event_type="RESIDENT_PLAN",
                       actor_id=ACTOR)
            .order_by(WorldEvent.id)
            .all()
        )
        texts = render_event_texts(session, rows)
    assert any("собеседник отказал" in texts[e.id] for e in rows)


def test_player_taken_food_expires_meal_advice(env):
    food_id = _setup_competing(env)
    pred_id, _row = _prefetch_manual_work(env, "SHARED_MEAL")
    with env.factory() as session:
        session.get(WorldObject, food_id).quantity = 1
        session.commit()
    _tick(env, ACTOR, 480)  # WORK predecessor completes unaffected
    row = _advice_rows(env)[0]
    assert row.status == "expired"
    assert row.result["skip_reason"] == "candidate_no_longer_feasible"
    assert _food_qty(env, food_id) == 1
    assert _consumed_qty(env, food_id) == 0
    tasks = _tasks(env, ACTOR)
    assert tasks[0].id == pred_id and tasks[0].status == "completed"
    assert all(t.task_type != "SHARED_MEAL" for t in tasks[1:])


def test_advice_disabled_by_default_no_requests(env):
    _setup_competing(env)
    off = _settings(env.default_settings, env.tmp_path, advice=False)
    _tick(env, ACTOR, 0, settings=off)
    _tick(env, ACTOR, 30, settings=off)
    assert _advice_rows(env) == []
    assert _tasks(env, ACTOR), "deterministic life continues with advice off"


# ---------- metrics / day boundary ----------

def test_metrics_zero_and_positive_players(env):
    _setup_competing(env)  # >0 players present, zero advice rows yet
    with env.factory() as session:
        empty = ai_gateway.resident_advice_metrics(session, env.world_id)
    assert empty["queue_depth"] == 0
    assert empty["calls"] == 0
    assert empty["expired"] == 0
    _prefetch_and_run(env, PickTransport("WORK"))
    with env.factory() as session:
        mid = ai_gateway.resident_advice_metrics(session, env.world_id)
    assert mid["calls"] == 1 and mid["queue_depth"] == 0
    assert mid["queue_high_water"] >= 1
    assert mid["latency_game_minutes_max"] == 10  # created 0 -> processed 10
    _tick(env, ACTOR, 45)
    with env.factory() as session:
        done = ai_gateway.resident_advice_metrics(session, env.world_id)
    assert done["consumed"] == 1
    assert done["expired"] == 0


def test_advice_across_day_boundary(env):
    food_id = _setup_competing(env)
    # Manual predecessor crossing midnight: meal 1400..1445.
    with env.factory() as session:
        actor = session.get(Character, ACTOR)
        state = resident_module.get_or_create_state(session, actor, 1400)
        bindings = resident_module._shared_meal_bindings(
            session, env.world_id, KITCHEN)
        params = {
            "target_id": PARTNER, "food_bindings": bindings,
            "resident_plan_id": f"{ACTOR}:plan:1", "resident_revision": 1,
        }
        task = CharacterTask(
            character_id=ACTOR, priority=0, task_type="SHARED_MEAL",
            status="active", source="need",
            parameters=json.dumps(params), created_at=1400,
            started_at=1400, ends_at=1445,
        )
        session.add(task)
        session.flush()
        state.revision = 1
        state.plan = {
            "id": f"{ACTOR}:plan:1", "revision": 1, "goal_key": "shared_meal",
            "activity": "SHARED_MEAL", "grounded_params": params,
            "next_step": "SHARED_MEAL", "task_id": task.id,
            "status": "running", "reason_code": None, "trigger": "need",
            "context_revision": 1, "reconsider_on": [], "attempts": 0,
            "retry_at_game": None, "blocked_fingerprint": None,
            "blocked_context": None, "decision_event_id": None,
            "outcome_event_id": None,
        }
        session.commit()
    _tick(env, ACTOR, 1430)  # final window, day 0
    assert len(_advice_rows(env)) == 1
    with env.factory() as session:
        ai_worker.run_planning_phase(
            session, env.world_id, env.settings, 1440,
            transport=PickTransport("WORK"))
        session.commit()
    assert _advice_rows(env)[0].status == "done"
    _tick(env, ACTOR, 1445)  # day 1 boundary crossed
    assert _tasks(env, ACTOR)[-1].task_type == "WORK"
    assert _advice_rows(env)[0].status == "consumed"
    assert _consumed_qty(env, food_id) == 2


# ---------- fix round: MAJOR-1/2/3, MINOR-4/5/7, flag mismatch ----------

def test_critical_winner_overrides_advice(env):
    _setup_competing(env)
    _prefetch_manual_work(env, "WORK")
    with env.factory() as session:
        session.get(CharacterNeeds, ACTOR).hunger = 5.0  # below critical 20
        session.commit()
    _tick(env, ACTOR, 480)
    row = _advice_rows(env)[0]
    assert row.status == "expired"
    assert row.result["skip_reason"] == "critical_override"
    assert _tasks(env, ACTOR)[-1].task_type == "EAT"


def test_catchup_decision_refuses_advice(env):
    _setup_competing(env)
    _prefetch_and_run(env, PickTransport("WORK"))
    _tick(env, ACTOR, 500)  # world clock jump: decision ts (45) < now (500)
    row = _advice_rows(env)[0]
    assert row.status == "expired"
    assert row.result["skip_reason"] == "historical_decision"


def test_planning_claim_priority_before_fifo(env):
    _setup_competing(env)
    _tick(env, ACTOR, 0)  # background advice row (earlier id)
    advice_id = _advice_rows(env)[0].id
    with env.factory() as session:
        interactive_id = ai_gateway.enqueue_decide(
            session, env.world_id, env.settings, PARTNER, 1, "CONFLICT", 10)
        session.commit()
    assert interactive_id is not None and interactive_id > advice_id
    with env.factory() as session:
        claimed = ai_worker._claim_planning_request(session, env.world_id, 10)
    assert claimed is not None
    assert claimed[0] == interactive_id


def test_ready_advice_swept_expired_after_deadline(env):
    _setup_competing(env)
    _prefetch_and_run(env, PickTransport("WORK"))
    transport = PickTransport("WORK")
    with env.factory() as session:
        ai_worker.run_planning_phase(
            session, env.world_id, env.settings, 200, transport=transport)
        session.commit()
    row = _advice_rows(env)[0]
    assert row.status == "expired"
    assert transport.calls == 0
    with env.factory() as session:
        metrics = ai_gateway.resident_advice_metrics(session, env.world_id)
    assert metrics["expired"] >= 1


def test_enqueue_none_reverts_consumption(env, monkeypatch):
    _setup_competing(env)
    _prefetch_and_run(env, PickTransport("WORK"))
    import app.actions.lifecycle as lifecycle

    monkeypatch.setattr(
        lifecycle, "enqueue_task", lambda *a, **k: None)
    _tick(env, ACTOR, 45)
    row = _advice_rows(env)[0]
    assert row.status == "done"  # reverted: left for retry/expire
    assert row.result["advice_state"] == "ready"
    monkeypatch.undo()
    _tick(env, ACTOR, 45)
    assert _tasks(env, ACTOR)[1].task_type == "WORK"
    assert _advice_rows(env)[0].status == "consumed"


def test_contract_input_semantic_revision_and_goals(env):
    _setup_competing(env)
    seen = {}

    class RecordingTransport(PickTransport):
        def complete(self, prompt, schema_hint, *, max_chars=None):
            seen["prompt"] = prompt
            return super().complete(prompt, schema_hint,
                                    max_chars=max_chars)

    _prefetch_and_run(env, RecordingTransport("WORK"))
    for line in seen["prompt"].splitlines():
        if line.startswith("resident_advice_request:"):
            req = json.loads(line.split(":", 1)[1].strip())
            break
    assert isinstance(req["semantic_world_revision"], int)
    assert req["semantic_world_revision"] >= 0
    assert req["aspiration_key"] == "sustain"
    assert {"work", "socialize", "shared_meal"} <= set(req["goal_codes"])


def test_enqueue_refused_when_planning_disabled(env):
    _setup_competing(env)
    off = env.settings.model_copy(update={
        "world": env.settings.world.model_copy(update={
            "presence_authority_enabled": False})})
    with env.factory() as session:
        result = ai_gateway.enqueue_resident_advice(
            session, env.world_id, off, ACTOR, 0,
            predecessor_task_id=1, expected_completion=45,
            resident_revision=1, candidates=[], eligible_evidence_ids=[],
            snapshot_token="t", projection_hash="h", config_id="c")
        session.commit()
        metrics = ai_gateway.resident_advice_metrics(session, env.world_id)
    assert result is None
    assert metrics["skips_by_reason"].get("planning_disabled", 0) >= 1
    assert _advice_rows(env) == []
