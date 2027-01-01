"""#530 (society S2) — personal knowledge, directed attitudes, rumors.

LLM-off deterministic backend tests (default config llm.enabled=false;
a local-AI run is a separate manual/opt-in check, not part of CI).
Covers D7: helper vs spectator witnesses, executor-swap control,
name-swap/repeat/reconnect no-double-effect, telling weighed by
directed trust + verification/doubt + refutation, rumor never
changing ownership/skill, restart privacy, personal (not
island-global) trust, account-deletion cascade.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

from sqlalchemy.orm import sessionmaker

from app.api.app import create_app
from app.config.config import load_config
from app.db.models import (
    Character,
    CharacterHealth,
    CharacterNeeds,
    CharacterTask,
    Location,
    Message,
    NpcOffer,
    ResidentAttitude,
    ResidentKnowledge,
    WorldClock,
    WorldEvent,
    WorldObject,
    bootstrap,
    create_engine_factory,
)
from app.simulation.engine import (
    Engine,
    TickScheduler,
    crate_metadata,
    ensure_offer_facts,
    offer_anna_character_id,
)
from app.simulation.engine import WorldClock as EngineClock
from tests.helpers import auth_client, make_user

SETTINGS = None
PLAYER = "plr_s2_helper"
FOREIGN = "plr_s2_other"
WITNESS = "npc_s2_witness"
FAR = "npc_s2_far"
MOVER = "npc_s2_mover"


def setup_module(module):
    global SETTINGS
    SETTINGS = load_config("config/default.yaml")
    assert SETTINGS.llm.enabled is False  # LLM-off deterministic CI


def _idem():
    return {"Idempotency-Key": str(uuid.uuid4())}


def _settings(tmp_path, name="s2.db"):
    return SETTINGS.model_copy(update={
        "persistence": SETTINGS.persistence.model_copy(update={
            "db_path": str(tmp_path / name),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
        "world": SETTINGS.world.model_copy(update={
            "live_tick_enabled": False,
            "presence_authority_enabled": False,
        }),
        "visual": SETTINGS.visual.model_copy(update={
            "observations_enabled": False,
        }),
    })


def _npc(cid, wid, loc_id, first):
    return Character(
        id=cid, world_id=wid, user_id=None, type="npc",
        first_name=first, last_name="Тест", birth_date="1990-01-01",
        age=30, sex="F", alive=True, location_id=loc_id,
        control_mode="DIRECT", created_at=0, updated_at=0,
    )


def _seed(settings, tmp_path):
    engine = create_engine_factory(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    bootstrap(engine, settings, seed=42)
    wid = settings.world.world_id
    with factory() as s:
        pier = Location(world_id=wid, type="pier", name="Причал",
                        access_level="public")
        settlement = Location(world_id=wid, type="settlement",
                              name="Посёлок", access_level="public")
        s.add_all([pier, settlement])
        s.flush()
        owner = make_user(s, "s2_owner", "s2o@example.com")
        other = make_user(s, "s2_other", "s2x@example.com")
        player = Character(
            id=PLAYER, world_id=wid, user_id=owner.id, type="player",
            first_name="Иван", last_name="Петров", birth_date="1990-01-01",
            age=36, sex="M", alive=True, location_id=pier.id,
            control_mode="DIRECT", created_at=0, updated_at=0,
        )
        foreign = Character(
            id=FOREIGN, world_id=wid, user_id=other.id, type="player",
            first_name="Борис", last_name="Сидоров", birth_date="1991-01-01",
            age=35, sex="M", alive=True, location_id=pier.id,
            control_mode="DIRECT", created_at=0, updated_at=0,
        )
        s.add_all([
            player, foreign,
            _npc(WITNESS, wid, pier.id, "Вера"),
            _npc(FAR, wid, settlement.id, "Фёдор"),
            _npc(MOVER, wid, pier.id, "Мира"),
        ])
        s.commit()
        ensure_offer_facts(s, wid, timestamp=0)
        s.flush()
        for ch in s.query(Character).filter_by(world_id=wid).all():
            if s.get(CharacterNeeds, ch.id) is None:
                s.add(CharacterNeeds(
                    character_id=ch.id, hunger=50.0, thirst=50.0,
                    energy=50.0, hygiene=50.0, comfort=50.0, social=50.0,
                    safety=50.0, entertainment=50.0, privacy=50.0,
                    updated_at=0))
            if s.get(CharacterHealth, ch.id) is None:
                s.add(CharacterHealth(
                    character_id=ch.id, health=100.0, body_temperature=36.6,
                    stress=0.0))
        s.commit()
        env = SimpleNamespace(
            settings=settings, engine=engine, factory=factory, wid=wid,
            owner=owner, other=other, pier_id=pier.id,
            settlement_id=settlement.id,
            anna_id=offer_anna_character_id(wid))
    return env


def _client(env, user=None):
    app = create_app(env.settings, env.factory)
    return app, auth_client(app, env.settings, user or env.owner)


def _set_clock(factory, wid, ts):
    with factory() as s:
        clock = s.query(WorldClock).filter_by(world_id=wid).first()
        clock.game_timestamp = ts
        s.commit()


def _tick(env, ts):
    with env.factory() as s:
        engine = Engine(EngineClock(int(ts)), TickScheduler())
        engine.step(0, session=s, world_id=env.wid, settings=env.settings,
                    commit_interval=False)
        s.commit()


def _offers(env, cid):
    with env.factory() as s:
        return (s.query(NpcOffer)
                .filter_by(player_character_id=cid, kind="help_unload")
                .order_by(NpcOffer.id).all())


def _gen_help(env, client, cid, ts):
    _set_clock(env.factory, env.wid, ts)
    r = client.post("/dialogue/start", json={"npc_id": env.anna_id})
    assert r.status_code == 201, r.text
    rows = _offers(env, cid)
    assert rows, "help offer not generated"
    return rows[-1]


def _accept(client, cid, offer_id, key=None):
    headers = {"Idempotency-Key": key} if key else _idem()
    return client.post(f"/characters/{cid}/offers/{offer_id}/accept",
                       headers=headers, json=None)


def _complete_day0(env, client, *, mover_task=False):
    """One confirmed HELP_UNLOAD by PLAYER on day 0. Returns offer id."""
    offer = _gen_help(env, client, PLAYER, ts=100)
    a = _accept(client, PLAYER, offer.id)
    assert a.status_code == 201, a.text
    if mover_task:
        with env.factory() as s:
            s.add(CharacterTask(
                character_id=MOVER, priority=1, task_type="MOVE",
                status="active", source="test",
                parameters=json.dumps({"path": [env.settlement_id]}),
                created_at=100, started_at=100, ends_at=200))
            s.commit()
    _tick(env, 101)   # activation: crate pickup (assumptions form)
    _tick(env, 131)   # completion: verified-work capture
    with env.factory() as s:
        assert s.get(NpcOffer, offer.id).state == "completed"
    return offer.id


def _knowledge(env, **kw):
    with env.factory() as s:
        return s.query(ResidentKnowledge).filter_by(**kw).all()


def _attitude(env, from_id, to_id):
    with env.factory() as s:
        return s.query(ResidentAttitude).filter_by(
            world_id=env.wid, from_id=from_id, to_id=to_id).first()


def _root_event_id(env, offer_id):
    """Latest HELP_UNLOAD completion event id (the most recent root)."""
    with env.factory() as s:
        evs = (s.query(WorldEvent)
               .filter_by(event_type="TASK_COMPLETED")
               .order_by(WorldEvent.id.desc()).all())
        for e in evs:
            if json.loads(e.payload).get("task_type") == "HELP_UNLOAD":
                return e.id
    raise AssertionError("no HELP_UNLOAD completion event")


# ---------- D3 capture: executor / issuer / proven witness only ----------

def test_capture_credits_executor_issuer_and_proven_witness_only(tmp_path):
    settings = _settings(tmp_path)
    env = _seed(settings, tmp_path)
    _app, client = _client(env)
    with client:
        offer_id = _complete_day0(env, client, mover_task=True)

    # Issuer participation: Anna knows PLAYER helped (root = completion).
    anna_rows = _knowledge(env, world_id=env.wid, knower_id=env.anna_id,
                           subject_id=PLAYER, predicate="helped_unload")
    assert len(anna_rows) == 1
    assert anna_rows[0].source_kind == "participation"
    assert anna_rows[0].root_event_id == _root_event_id(env, offer_id)

    # Proven pier witness (no overlapping MOVE) observed it.
    wit_rows = _knowledge(env, world_id=env.wid, knower_id=WITNESS,
                          subject_id=PLAYER, predicate="helped_unload")
    assert len(wit_rows) == 1 and wit_rows[0].source_kind == "observation"

    # Executor-swap control: the other pier player is a witness of
    # PLAYER's work, never credited as the executor himself.
    foreign_rows = _knowledge(env, world_id=env.wid, knower_id=FOREIGN,
                              subject_id=PLAYER, predicate="helped_unload")
    assert len(foreign_rows) == 1
    assert _knowledge(env, world_id=env.wid, subject_id=FOREIGN,
                      predicate="helped_unload") == []
    # No self-knowledge row for the executor.
    assert _knowledge(env, world_id=env.wid, knower_id=PLAYER,
                      subject_id=PLAYER) == []

    # Distant resident and the mid-window mover (ambiguous) get nothing.
    assert _knowledge(env, world_id=env.wid, knower_id=FAR) == []
    assert _knowledge(env, world_id=env.wid, knower_id=MOVER,
                      predicate="helped_unload") == []

    # Directed attitudes are personal, not island-global.
    anna_att = _attitude(env, env.anna_id, PLAYER)
    assert anna_att is not None and anna_att.trust == 10.0
    assert anna_att.respect == 8.0
    wit_att = _attitude(env, WITNESS, PLAYER)
    assert wit_att is not None and wit_att.trust == 10.0
    assert _attitude(env, FAR, PLAYER) is None

    # Pickup predictions formed at the pier resolved as confirmed.
    preds = _knowledge(env, world_id=env.wid, knower_id=WITNESS,
                       predicate="predict_deliver")
    assert len(preds) == 1 and preds[0].status == "confirmed"
    assert preds[0].subject_id == PLAYER


def test_repeat_and_reconnect_no_double_effect(tmp_path):
    settings = _settings(tmp_path, "s2_repeat.db")
    env = _seed(settings, tmp_path)
    app, client = _client(env)
    with client:
        offer = _gen_help(env, client, PLAYER, ts=100)
        key = str(uuid.uuid4())
        a = _accept(client, PLAYER, offer.id, key=key)
        assert a.status_code == 201, a.text
        body = a.json()
        _tick(env, 101)
        _tick(env, 131)
        with env.factory() as s:
            assert s.get(NpcOffer, offer.id).state == "completed"
        # Duplicate terminal call is a no-op (no second outcome/evidence).
        from app.actions import lifecycle

        with env.factory() as s:
            task = s.query(CharacterTask).filter_by(
                task_type="HELP_UNLOAD").one()
            char = s.get(Character, PLAYER)
            lifecycle.complete_task(s, env.wid, char, task, 200, settings)
            s.commit()
        # Reconnect replay of the accept receipt: same stored outcome.
        _app2, client2 = _client(env)
        with client2:
            replay = _accept(client2, PLAYER, offer.id, key=key)
            assert replay.status_code == 201 and replay.json() == body
    rows = _knowledge(env, world_id=env.wid, predicate="helped_unload")
    roots = {r.root_event_id for r in rows}
    assert len(roots) == 1
    att = _attitude(env, env.anna_id, PLAYER)
    assert att.trust == 10.0  # counted once, not twice


def test_two_witnessed_successes_trigger_one_reaction_letter(tmp_path):
    settings = _settings(tmp_path, "s2_react.db")
    env = _seed(settings, tmp_path)
    _app, client = _client(env)
    with client:
        _complete_day0(env, client)
        with env.factory() as s:
            letters = s.query(Message).filter_by(
                from_character_id=env.anna_id,
                to_character_id=PLAYER).all()
            assert letters == []  # one success: no milestone yet
        # Day 1: provision, generate, accept, complete.
        _set_clock(env.factory, env.wid, 1440 + 100)
        _tick(env, 1440 + 101)
        offer1 = _gen_help(env, client, PLAYER, ts=1440 + 100)
        a = _accept(client, PLAYER, offer1.id)
        assert a.status_code == 201, a.text
        _tick(env, 1440 + 102)
        _tick(env, 1440 + 132)
        with env.factory() as s:
            assert s.get(NpcOffer, offer1.id).state == "completed"
            letters = s.query(Message).filter_by(
                from_character_id=env.anna_id,
                to_character_id=PLAYER).all()
            assert len(letters) == 1
            assert "разгрузк" in letters[0].body
            # No fabricated task/resource promise in the invitation.
            assert "ящик" not in letters[0].body
        att = _attitude(env, env.anna_id, PLAYER)
        assert att.trust == 20.0
        assert att.last_reaction_event_id is not None
        assert att.last_reaction_event_id == _root_event_id(env, offer1.id)


# ---------- D5 rumors: telling, trust weighting, no multi-hop ----------

def _socialize(env, actor_id, target_id, ts):
    from app.actions import lifecycle

    with env.factory() as s:
        actor = s.get(Character, actor_id)
        task = CharacterTask(
            character_id=actor_id, priority=1, task_type="SOCIALIZE",
            target_id=target_id, status="active", source="test",
            parameters=json.dumps({"target_id": target_id}),
            created_at=ts, started_at=ts, ends_at=ts + 30)
        s.add(task)
        s.flush()
        lifecycle.complete_task(s, env.wid, actor, task, ts + 30,
                                env.settings)
        s.commit()


def test_telling_weighs_by_trust_and_never_grants_verified_credit(tmp_path):
    settings = _settings(tmp_path, "s2_tell.db")
    env = _seed(settings, tmp_path)
    _app, client = _client(env)
    with client:
        _complete_day0(env, client)
    # FAR trusts Anna (directed) at 60 -> telling confidence 0.5+60/200=0.8.
    with env.factory() as s:
        s.add(ResidentAttitude(
            world_id=env.wid, from_id=FAR, to_id=env.anna_id,
            trust=60.0, respect=0.0, revision=1, updated_game=150))
        crate = s.query(WorldObject).filter_by(
            world_id=env.wid, object_type="crate").first()
        crate_owner_before = crate.owner_character_id
        crate_meta_before = crate_metadata(crate)
        s.commit()
    _socialize(env, env.anna_id, FAR, 200)

    from app.social.knowledge import aggregate_knowledge

    telling = _knowledge(env, world_id=env.wid, knower_id=FAR,
                         subject_id=PLAYER, predicate="helped_unload")
    assert len(telling) == 1
    assert telling[0].source_kind == "telling"
    assert telling[0].source_actor_id == env.anna_id
    assert telling[0].confidence == 0.8
    with env.factory() as s:
        agg = aggregate_knowledge(s, env.wid, FAR, PLAYER)
    assert agg["distinct_verified_count"] == 0  # hearsay != verified
    assert agg["telling_only"]  # weighed, but only as telling
    att = _attitude(env, FAR, PLAYER)
    assert att is not None and att.trust == 4.0  # 5.0 * 0.8 telling weight

    # Rumor changed no ownership/skill/inventory facts.
    with env.factory() as s:
        crate = s.query(WorldObject).filter_by(
            world_id=env.wid, object_type="crate").first()
        assert crate.owner_character_id == crate_owner_before
        assert crate_metadata(crate)["phase"] == crate_meta_before["phase"]

    # No multi-hop: FAR (hearsay holder) telling MOVER passes nothing.
    # (MOVER may hold his own pier observation from day 0 — that is
    # first-hand, not hearsay; assert no TELLING row arrived via FAR.)
    _socialize(env, FAR, MOVER, 300)
    assert _knowledge(env, world_id=env.wid, knower_id=MOVER,
                      subject_id=PLAYER, predicate="helped_unload",
                      source_kind="telling") == []


def test_refutation_suppresses_prediction(tmp_path):
    settings = _settings(tmp_path, "s2_refute.db")
    env = _seed(settings, tmp_path)
    _app, client = _client(env)
    with client:
        offer_id = _complete_day0(env, client)
    root_id = _root_event_id(env, offer_id)

    from app.social.knowledge import (
        admit_evidence,
        assumption_suppresses,
        project_knowledge,
        resolve_offer_assumptions,
    )

    # WITNESS predicted FOREIGN would deliver this voyage; the real
    # terminal executor was PLAYER -> the prediction is refuted.
    with env.factory() as s:
        row, is_new = admit_evidence(
            s, world_id=env.wid, knower_id=WITNESS, subject_id=FOREIGN,
            predicate="predict_deliver",
            proposition_key=f"predict_deliver:offer:{offer_id}",
            source_kind="assumption", source_actor_id=FOREIGN,
            root_event_id=root_id, acquired_event_id=root_id,
            occurred_game=100, learned_game=100, access_scope="private",
            confidence=0.5)
        assert is_new
        s.commit()
    with env.factory() as s:
        assert assumption_suppresses(s, env.wid, WITNESS, FOREIGN,
                                     offer_id) is False
        resolve_offer_assumptions(s, env.wid, offer_id, PLAYER, root_id, 200)
        s.commit()
        assert assumption_suppresses(s, env.wid, WITNESS, FOREIGN,
                                     offer_id) is True
        # Refuted predictions never project into inference context.
        proj = project_knowledge(s, env.wid, WITNESS, WITNESS)
        assert all(p["predicate"] != "predict_deliver" for p in proj)


# ---------- D6 privacy: projection, dialogue context, events ----------

def test_privacy_projection_dialogue_and_events(tmp_path):
    settings = _settings(tmp_path, "s2_priv.db")
    env = _seed(settings, tmp_path)
    _app, client = _client(env)
    with client:
        _complete_day0(env, client)

    from app.api.dialogue import build_context
    from app.social.knowledge import project_knowledge

    with env.factory() as s:
        # Third party sees nothing; knower and subject see the fact.
        assert project_knowledge(s, env.wid, env.anna_id, FAR) == []
        own = project_knowledge(s, env.wid, env.anna_id, env.anna_id)
        assert any(p["subject_id"] == PLAYER and p["verified_root_count"] == 1
                   for p in own)
        subj = project_knowledge(s, env.wid, env.anna_id, PLAYER)
        assert subj == own

        anna = s.get(Character, env.anna_id)
        foreign = s.get(Character, FOREIGN)
        player = s.get(Character, PLAYER)
        # Other player's dialogue context: no fact, no legacy summaries.
        ctx_other = build_context(s, env.wid, foreign, anna)
        assert ctx_other["npc_memories"] == []
        assert all("helped_unload" not in m
                   for m in ctx_other["npc_memories"])
        # The subject's own dialogue context carries the bounded summary.
        ctx_self = build_context(s, env.wid, player, anna)
        assert any("helped_unload verified=1" in m
                   for m in ctx_self["npc_memories"])

        # Private knowledge/reasoning never enters /world/events.
        for e in s.query(WorldEvent).all():
            payload = e.payload or ""
            assert "predict_deliver" not in payload
            assert "resident_knowledge" not in payload
            assert "helped_unload verified" not in payload


# ---------- account deletion cascade ----------

def test_account_deletion_cascades_knowledge_and_attitudes(tmp_path):
    settings = _settings(tmp_path, "s2_del.db")
    env = _seed(settings, tmp_path)
    _app, client = _client(env)
    with client:
        _complete_day0(env, client)
        assert _knowledge(env, world_id=env.wid, subject_id=PLAYER)
        r = client.post("/auth/account/delete",
                        json={"confirm": "s2_owner"})
        assert r.status_code == 200, r.text
    with env.factory() as s:
        assert s.query(ResidentKnowledge).filter(
            ResidentKnowledge.knower_id == PLAYER).count() == 0
        assert s.query(ResidentKnowledge).filter(
            ResidentKnowledge.subject_id == PLAYER).count() == 0
        assert s.query(ResidentKnowledge).filter(
            ResidentKnowledge.source_actor_id == PLAYER).count() == 0
        assert s.query(ResidentAttitude).filter(
            ResidentAttitude.from_id == PLAYER).count() == 0
        assert s.query(ResidentAttitude).filter(
            ResidentAttitude.to_id == PLAYER).count() == 0
        # Unrelated directed rows survive (Anna -> witness prediction etc.
        # may be gone with subject PLAYER; the table itself remains).
        assert s.get(Character, PLAYER) is None
        assert s.get(Character, WITNESS) is not None


# ---------- fix round 2: peer REQUEST_CHANGES ----------

def test_private_rows_never_project_to_dialogue_audience(tmp_path):
    """MAJOR-1: private predict_deliver (subject=PLAYER) is absent from
    the dialogue projection for the player; only the knower sees it."""
    settings = _settings(tmp_path, "s2_scope.db")
    env = _seed(settings, tmp_path)
    _app, client = _client(env)
    with client:
        offer_id = _complete_day0(env, client)
    root_id = _root_event_id(env, offer_id)
    from app.api.dialogue import build_context
    from app.social.knowledge import admit_evidence, project_knowledge

    with env.factory() as s:
        # A fresh PRIVATE prediction by WITNESS about PLAYER (new root
        # keeps it distinct from the confirmed pickup row).
        admit_evidence(
            s, world_id=env.wid, knower_id=WITNESS, subject_id=PLAYER,
            predicate="predict_deliver",
            proposition_key="predict_deliver:offer:999999",
            source_kind="assumption", source_actor_id=PLAYER,
            root_event_id=root_id, acquired_event_id=root_id,
            occurred_game=150, learned_game=150, access_scope="private",
            confidence=0.5)
        s.commit()
        # Subject-as-audience (dialogue): private row invisible.
        proj_player = project_knowledge(s, env.wid, WITNESS, PLAYER)
        assert all(p["predicate"] != "predict_deliver" for p in proj_player)
        # Knower-as-audience (self-inference): visible.
        proj_self = project_knowledge(s, env.wid, WITNESS, WITNESS)
        assert any(p["predicate"] == "predict_deliver" for p in proj_self)
        # Dialogue context for the player carries no private prediction.
        witness = s.get(Character, WITNESS)
        player = s.get(Character, PLAYER)
        ctx = build_context(s, env.wid, player, witness)
        assert all("predict_deliver" not in m for m in ctx["npc_memories"])


def test_worker_projection_failure_fails_closed(tmp_path, monkeypatch):
    """MAJOR-2: projection exception -> recent_memories=[] (never the
    unfiltered legacy line)."""
    settings = _settings(tmp_path, "s2_wfail.db")
    env = _seed(settings, tmp_path)
    from app.ai import worker as worker_mod
    from app.db.models import AiRequest, Memory
    from app.social import knowledge as knowledge_mod

    with env.factory() as s:
        ev = WorldEvent(
            world_id=env.wid, event_type="CONFLICT", actor_id=WITNESS,
            payload="{}", game_timestamp=5)
        s.add(ev)
        s.flush()
        s.add(Memory(
            world_id=env.wid, character_id=WITNESS, event_id=ev.id,
            memory_type="CONFLICT", importance=70, emotional_valence=-0.6,
            summary="LEGACY-SECRET-SUMMARY", created_at=10))
        req = AiRequest(
            world_id=env.wid, character_id=WITNESS, task="decide",
            context={"event_type": "TICK"}, priority="background",
            status="pending", created_at=10, game_timestamp=100)
        s.add(req)
        s.commit()
        req_id = req.id

    def _boom(*a, **kw):
        raise RuntimeError("projection down")

    monkeypatch.setattr(knowledge_mod, "project_knowledge", _boom)
    with env.factory() as s:
        req = s.get(AiRequest, req_id)
        bundle = worker_mod._build_prompt(s, env.wid, settings, req)
    assert "LEGACY-SECRET-SUMMARY" not in bundle["prompt"]
    assert "recent_memories: []" in bundle["prompt"]


def test_stale_projection_discarded_after_transport(tmp_path, monkeypatch):
    """MAJOR-3: evidence admitted DURING the transport call discards
    the LLM reply (fingerprint mismatch -> None -> fallback)."""
    settings = _settings(tmp_path, "s2_stale.db")
    env = _seed(settings, tmp_path)
    _app, client = _client(env)
    with client:
        offer_id = _complete_day0(env, client)
    root_id = _root_event_id(env, offer_id)

    from app.api.dialogue import build_context, llm_reply
    from app.db.models import DialogueSession
    from app.social.knowledge import admit_evidence

    llm_settings = settings.model_copy(update={
        "llm": settings.llm.model_copy(update={"enabled": True})})

    class _MutatingTransport:
        def complete(self, prompt, hint=None, **kw):
            with env.factory() as s:
                admit_evidence(
                    s, world_id=env.wid, knower_id=env.anna_id,
                    subject_id=PLAYER, predicate="helped_unload",
                    proposition_key=f"helped_unload:{root_id}",
                    source_kind="telling", source_actor_id=WITNESS,
                    root_event_id=root_id, acquired_event_id=root_id,
                    occurred_game=150, learned_game=150,
                    access_scope="private", confidence=0.7)
                s.commit()
            return '{"reply": "stale reply"}'

    import app.ai.transports as transports_mod

    monkeypatch.setattr(
        transports_mod, "build_transport",
        lambda cfg: _MutatingTransport())
    with env.factory() as s:
        row = DialogueSession(
            id="s2-stale-session", world_id=env.wid, user_id=env.owner.id,
            character_id=PLAYER, npc_id=env.anna_id, started_at=100)
        s.add(row)
        s.commit()
        ctx = build_context(
            s, env.wid, s.get(Character, PLAYER), s.get(Character, env.anna_id))
        reply = llm_reply(s, llm_settings, env.wid, row, [], ctx, "привет")
    assert reply is None  # stale inference discarded, caller falls back


def test_refutation_through_pipeline_suppresses_invite(tmp_path):
    """MAJOR-4: a refuted issuer prediction on the milestone offer
    suppresses the reaction invite through the real completion path."""
    settings = _settings(tmp_path, "s2_suppress.db")
    env = _seed(settings, tmp_path)
    _app, client = _client(env)
    with client:
        _complete_day0(env, client)
        _set_clock(env.factory, env.wid, 1440 + 100)
        _tick(env, 1440 + 101)
        offer1 = _gen_help(env, client, PLAYER, ts=1440 + 100)
        a = _accept(client, PLAYER, offer1.id)
        assert a.status_code == 201, a.text
        _tick(env, 1440 + 102)  # activation / pickup
        # Issuer predicts FOREIGN delivers; PLAYER actually will.
        with env.factory() as s:
            pickup = (s.query(WorldEvent)
                      .filter_by(event_type="OBJECT_CRATE_CHANGED")
                      .order_by(WorldEvent.id.desc()).first())
            from app.social.knowledge import admit_evidence

            admit_evidence(
                s, world_id=env.wid, knower_id=env.anna_id,
                subject_id=FOREIGN, predicate="predict_deliver",
                proposition_key=f"predict_deliver:offer:{offer1.id}",
                source_kind="assumption", source_actor_id=FOREIGN,
                root_event_id=pickup.id, acquired_event_id=pickup.id,
                occurred_game=1440 + 102, learned_game=1440 + 102,
                access_scope="private", confidence=0.5)
            s.commit()
        _tick(env, 1440 + 132)  # completion by PLAYER -> refutation
        with env.factory() as s:
            assert s.get(NpcOffer, offer1.id).state == "completed"
            from app.social.knowledge import REACTION_BODY, assumption_suppresses

            assert assumption_suppresses(
                s, env.wid, env.anna_id, FOREIGN, offer1.id) is True
            letters = s.query(Message).filter_by(
                from_character_id=env.anna_id, to_character_id=PLAYER,
                body=REACTION_BODY).all()
            assert letters == []  # milestone invite SUPPRESSED by refutation


def test_pending_verification_doubt_then_verify(tmp_path):
    """MAJOR-4/MINOR-9: telling -> pending verification + fallback
    verification question; direct observation clears the doubt."""
    settings = _settings(tmp_path, "s2_pending.db")
    env = _seed(settings, tmp_path)
    _app, client = _client(env)
    with client:
        offer_id = _complete_day0(env, client)
    root_id = _root_event_id(env, offer_id)
    _socialize(env, env.anna_id, FAR, 200)

    from app.api.dialogue import build_context, fallback_reply
    from app.social.knowledge import admit_verified_work, pending_verification

    with env.factory() as s:
        pending = pending_verification(s, env.wid, FAR)
        assert len(pending) == 1 and pending[0].subject_id == PLAYER
        ctx = build_context(
            s, env.wid, s.get(Character, PLAYER), s.get(Character, FAR))
        assert ctx["pending_verification_count"] == 1
        assert "проверить" in fallback_reply(ctx, "Иван")
        # FAR now verifies first-hand (direct observation of same root).
        admit_verified_work(
            s, world_id=env.wid, knower_id=FAR, subject_id=PLAYER,
            root_event_id=root_id, occurred_game=131, learned_game=300,
            source_kind="observation", source_actor_id=PLAYER,
            access_scope="shareable", confidence=0.9)
        s.commit()
        assert pending_verification(s, env.wid, FAR) == []
        ctx2 = build_context(
            s, env.wid, s.get(Character, PLAYER), s.get(Character, FAR))
        assert ctx2["pending_verification_count"] == 0
        assert "проверить" not in fallback_reply(ctx2, "Иван")


def test_issuer_pickup_requires_presence(tmp_path):
    """MAJOR-5: issuer away from the pier forms NO pickup prediction;
    the proven pier witness still does."""
    settings = _settings(tmp_path, "s2_issuer.db")
    env = _seed(settings, tmp_path)
    _app, client = _client(env)
    with client:
        offer = _gen_help(env, client, PLAYER, ts=100)
        a = _accept(client, PLAYER, offer.id)
        assert a.status_code == 201, a.text
        with env.factory() as s:
            anna = s.get(Character, env.anna_id)
            anna.location_id = env.settlement_id  # issuer NOT at pier
            s.commit()
        _tick(env, 101)  # activation / pickup capture
    assert _knowledge(env, world_id=env.wid, knower_id=env.anna_id,
                      predicate="predict_deliver") == []
    wit = _knowledge(env, world_id=env.wid, knower_id=WITNESS,
                     predicate="predict_deliver")
    assert len(wit) == 1


def test_admin_teleport_not_proven(tmp_path):
    """MINOR-7: latest tracked arrival elsewhere + unexplained current
    location (teleport) fails the presence proof closed."""
    settings = _settings(tmp_path, "s2_teleport.db")
    env = _seed(settings, tmp_path)
    from app.social.knowledge import proven_at_location

    with env.factory() as s:
        s.add(WorldEvent(
            world_id=env.wid, event_type="CHARACTER_MOVED", actor_id=FAR,
            game_timestamp=50,
            payload=json.dumps({"character_id": FAR,
                                "from_location": env.pier_id,
                                "to_location": env.settlement_id,
                                "arrived_at": 50})))
        far = s.get(Character, FAR)
        far.location_id = env.pier_id  # admin teleport, no event
        s.commit()
        assert proven_at_location(s, far, env.pier_id, 100, 131) is False
        # Positive control: tracked arrival at the pier, still there.
        s.add(WorldEvent(
            world_id=env.wid, event_type="CHARACTER_MOVED", actor_id=WITNESS,
            game_timestamp=50,
            payload=json.dumps({"character_id": WITNESS,
                                "from_location": env.settlement_id,
                                "to_location": env.pier_id,
                                "arrived_at": 50})))
        s.commit()
        wit = s.get(Character, WITNESS)
        assert proven_at_location(s, wit, env.pier_id, 100, 131) is True


def test_cancel_never_refutes_witnessed_release_does(tmp_path):
    """MAJOR-4 scope: executor=None resolution is a no-op; only a
    personally witnessed release refutes (per knower)."""
    settings = _settings(tmp_path, "s2_scope2.db")
    env = _seed(settings, tmp_path)
    _app, client = _client(env)
    with client:
        offer_id = _complete_day0(env, client)
    root_id = _root_event_id(env, offer_id)
    from app.social.knowledge import (
        admit_evidence,
        refute_witnessed_release,
        resolve_offer_assumptions,
    )

    with env.factory() as s:
        for knower in (WITNESS, FAR):
            admit_evidence(
                s, world_id=env.wid, knower_id=knower, subject_id=PLAYER,
                predicate="predict_deliver",
                proposition_key=f"predict_deliver:offer:{offer_id}",
                source_kind="assumption", source_actor_id=PLAYER,
                root_event_id=root_id, acquired_event_id=root_id,
                occurred_game=100, learned_game=100,
                access_scope="private", confidence=0.5)
        s.commit()
        # Cancel-style resolution: nothing refuted.
        assert resolve_offer_assumptions(
            s, env.wid, offer_id, None, None, 200) == 0
        rows = _knowledge(env, world_id=env.wid, predicate="predict_deliver",
                          proposition_key=f"predict_deliver:offer:{offer_id}",
                          root_event_id=root_id)
        assert rows and all(r.status == "active" for r in rows)
        # Witnessed release: WITNESS (at pier) refuted, FAR (away) not.
        refute_witnessed_release(
            s, env.wid, offer_id, root_id, 200, 100, env.pier_id)
        s.commit()
    by_knower = {
        r.knower_id: r.status
        for r in _knowledge(env, world_id=env.wid,
                            predicate="predict_deliver",
                            proposition_key=f"predict_deliver:offer:{offer_id}",
                            root_event_id=root_id)
    }
    assert by_knower[WITNESS] == "refuted"
    assert by_knower[FAR] == "active"


def test_reaction_retry_after_send_failure(tmp_path, monkeypatch):
    """MINOR-8: a failed reaction send does not burn the milestone;
    the next admitted completion retries and delivers."""
    settings = _settings(tmp_path, "s2_retry.db")
    env = _seed(settings, tmp_path)
    _app, client = _client(env)
    with client:
        _complete_day0(env, client)

        import app.social.messages as messages_mod

        def _fail(*a, **kw):
            raise RuntimeError("send down")

        monkeypatch.setattr(messages_mod, "send_message", _fail)
        _set_clock(env.factory, env.wid, 1440 + 100)
        _tick(env, 1440 + 101)
        offer1 = _gen_help(env, client, PLAYER, ts=1440 + 100)
        assert _accept(client, PLAYER, offer1.id).status_code == 201
        _tick(env, 1440 + 102)
        _tick(env, 1440 + 132)  # milestone due, send fails
        with env.factory() as s:
            from app.social.knowledge import REACTION_BODY

            assert s.query(Message).filter_by(
                from_character_id=env.anna_id, to_character_id=PLAYER,
                body=REACTION_BODY).count() == 0
            att = s.query(ResidentAttitude).filter_by(
                world_id=env.wid, from_id=env.anna_id,
                to_id=PLAYER).one()
            assert att.last_reaction_event_id is None  # not burned
        monkeypatch.undo()
        # Day 2 completion retries the pending milestone (due=1, sent=0).
        _set_clock(env.factory, env.wid, 2 * 1440 + 100)
        _tick(env, 2 * 1440 + 101)
        offer2 = _gen_help(env, client, PLAYER, ts=2 * 1440 + 100)
        assert _accept(client, PLAYER, offer2.id).status_code == 201
        _tick(env, 2 * 1440 + 102)
        _tick(env, 2 * 1440 + 132)
        with env.factory() as s:
            from app.social.knowledge import REACTION_BODY

            assert s.query(Message).filter_by(
                from_character_id=env.anna_id, to_character_id=PLAYER,
                body=REACTION_BODY).count() == 1


def test_restart_privacy_and_name_swap(tmp_path):
    """MINOR-9: after a restart (fresh app) the other player's context
    stays clean; renaming the helper neither loses nor doubles credit
    (evidence is keyed by character id, never by name)."""
    settings = _settings(tmp_path, "s2_restart.db")
    env = _seed(settings, tmp_path)
    _app, client = _client(env)
    with client:
        _complete_day0(env, client)
    # Simulated restart: brand-new app/client over the same DB.
    _app2, client2 = _client(env)
    from app.api.dialogue import build_context

    with env.factory() as s:
        ctx = build_context(
            s, env.wid, s.get(Character, FOREIGN),
            s.get(Character, env.anna_id))
        assert ctx["npc_memories"] == []
        player = s.get(Character, PLAYER)
        player.first_name = "Пётр"  # name swap
        s.commit()
    with client2:
        _set_clock(env.factory, env.wid, 1440 + 100)
        _tick(env, 1440 + 101)
        offer1 = _gen_help(env, client2, PLAYER, ts=1440 + 100)
        assert _accept(client2, PLAYER, offer1.id).status_code == 201
        _tick(env, 1440 + 102)
        _tick(env, 1440 + 132)
    rows = _knowledge(env, world_id=env.wid, knower_id=env.anna_id,
                      subject_id=PLAYER, predicate="helped_unload")
    assert len({r.root_event_id for r in rows}) == 2
    assert _attitude(env, env.anna_id, PLAYER).trust == 20.0


def test_strong_event_payload_assertions(tmp_path):
    """MINOR-9: exact HELP completion payload keys; no knowledge or
    reasoning fields anywhere in /world/events payloads."""
    settings = _settings(tmp_path, "s2_payload.db")
    env = _seed(settings, tmp_path)
    _app, client = _client(env)
    with client:
        _complete_day0(env, client)
    with env.factory() as s:
        for e in s.query(WorldEvent).all():
            payload = json.loads(e.payload or "{}")
            assert isinstance(payload, dict)
            assert "predict_deliver" not in (e.payload or "")
            assert "helped_unload verified" not in (e.payload or "")
            if e.event_type == "AI_DECISION":
                assert "reason" not in payload
        help_events = [
            e for e in s.query(WorldEvent).filter_by(
                event_type="TASK_COMPLETED").all()
            if json.loads(e.payload).get("task_type") == "HELP_UNLOAD"
        ]
        assert len(help_events) == 1
        assert set(json.loads(help_events[0].payload)) == {
            "task_type", "task_id", "pier_id", "location_id", "object_id",
            "day", "version", "placement", "executor_id", "offer_id",
        }
