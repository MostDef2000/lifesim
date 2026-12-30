"""#480 PR-8a — NPC offers backend (real SQLite, separate sessions).

Covers: provisioning (fresh/existing/concurrent/idempotent), generation rules,
accept/decline idempotency + busy + expiry + foreign scope, cross-mode command
replay, HELP_UNLOAD activation/completion exactly once (affection + diary),
evening fish gift, expiry boundaries, FLUX reservation isolation + rollback.
"""

from __future__ import annotations

import hashlib
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from sqlalchemy.orm import sessionmaker

from app.actions import lifecycle
from app.api import command_receipts
from app.api.app import create_app
from app.config.config import load_config
from app.db.models import (
    Character,
    CharacterHealth,
    CharacterNeeds,
    CharacterTask,
    CommandReceipt,
    DiaryEntry,
    Location,
    NpcOffer,
    Relationship,
    VisualObservation,
    VisualObservationRender,
    World,
    WorldClock,
    WorldEvent,
    WorldObject,
    bootstrap,
    create_engine_factory,
)
from app.simulation.engine import (
    Engine,
    TickScheduler,
    ensure_offer_facts,
    ensure_offer_facts_locked,
    offer_anna_character_id,
    offer_crate_visual_instance_id,
    sanitize_world_id_token,
)
from app.simulation.engine import (
    WorldClock as EngineClock,
)
from tests.helpers import auth_client, make_user

SETTINGS = None
PIER = "pier"
SETTLEMENT = "settlement"
PLAYER = "plr_offer"
FOREIGN = "plr_foreign"
WID = "reineke_001"


def setup_module(module):
    global SETTINGS
    SETTINGS = load_config("config/default.yaml")


def _idem():
    return {"Idempotency-Key": str(uuid.uuid4())}


def _settings(tmp_path, name="offers.db", *, observations=False, flag=False):
    return SETTINGS.model_copy(update={
        "persistence": SETTINGS.persistence.model_copy(update={
            "db_path": str(tmp_path / name),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
        "world": SETTINGS.world.model_copy(update={
            "live_tick_enabled": False,
            "presence_authority_enabled": flag,
        }),
        "visual": SETTINGS.visual.model_copy(update={
            "observations_enabled": observations,
        }),
    })


def _seed(settings, tmp_path, *, ensure=True, observations=False):
    engine = create_engine_factory(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    bootstrap(engine, settings, seed=42)
    wid = settings.world.world_id
    with factory() as s:
        pier = Location(world_id=wid, type="pier", name="Причал",
                        access_level="public")
        settlement = Location(world_id=wid, type="settlement", name="Посёлок",
                              access_level="public")
        s.add_all([pier, settlement])
        s.flush()
        owner = make_user(s, "offer_owner", "oo@example.com")
        other = make_user(s, "offer_other", "ot@example.com")
        player = Character(
            id=PLAYER, world_id=wid, user_id=owner.id, type="player",
            first_name="Иван", last_name="Петров", birth_date="1990-01-01",
            age=36, sex="M", alive=True, location_id=pier.id,
            control_mode="DIRECT", created_at=0, updated_at=0,
        )
        foreign = Character(
            id=FOREIGN, world_id=wid, user_id=other.id, type="player",
            first_name="Чужой", last_name="Игрок", birth_date="1991-01-01",
            age=35, sex="M", alive=True, location_id=pier.id,
            control_mode="DIRECT", created_at=0, updated_at=0,
        )
        s.add_all([player, foreign])
        s.commit()
        if ensure:
            ensure_offer_facts(s, wid, timestamp=0)
            s.flush()
        for ch in s.query(Character).filter_by(world_id=wid).all():
            if s.get(CharacterNeeds, ch.id) is None:
                s.add(CharacterNeeds(
                    character_id=ch.id,
                    hunger=50.0, thirst=50.0, energy=50.0, hygiene=50.0,
                    comfort=50.0, social=50.0, safety=50.0,
                    entertainment=50.0, privacy=50.0, updated_at=0,
                ))
            if s.get(CharacterHealth, ch.id) is None:
                s.add(CharacterHealth(
                    character_id=ch.id, health=100.0,
                    body_temperature=36.6, stress=0.0,
                ))
        s.commit()
        env = SimpleNamespace(
            settings=settings, engine=engine, factory=factory, wid=wid,
            owner=owner, other=other, pier_id=pier.id,
            settlement_id=settlement.id,
            anna_id=offer_anna_character_id(wid),
        )
    return env


def _app_client(env, *, settings=None, user=None):
    app = create_app(settings or env.settings, env.factory)
    return app, auth_client(app, settings or env.settings, user or env.owner)


def _set_clock(factory, wid, ts):
    with factory() as s:
        clock = s.query(WorldClock).filter_by(world_id=wid).first()
        clock.game_timestamp = ts
        s.commit()


def _anna(env):
    with env.factory() as s:
        return s.get(Character, env.anna_id)


def _crate(env):
    with env.factory() as s:
        visual = offer_crate_visual_instance_id(env.wid, env.pier_id)
        return s.query(WorldObject).filter_by(visual_instance_id=visual).first()


def _dialogue_start(client, npc_id):
    return client.post("/dialogue/start", json={"npc_id": npc_id})


def _offers(env, cid=PLAYER):
    with env.factory() as s:
        return (
            s.query(NpcOffer)
            .filter_by(player_character_id=cid)
            .order_by(NpcOffer.id)
            .all()
        )


def _tick(env, ts, *, commit=True):
    with env.factory() as s:
        engine = Engine(EngineClock(int(ts)), TickScheduler())
        engine.step(0, session=s, world_id=env.wid, settings=env.settings,
                    commit_interval=False)
        if commit:
            s.commit()
        return s


def _activate_and_complete(env, ts_start, ts_complete):
    _tick(env, ts_start)
    _tick(env, ts_complete)


def _gen_help(env, client, ts=100):
    _set_clock(env.factory, env.wid, ts)
    r = _dialogue_start(client, env.anna_id)
    assert r.status_code == 201, r.text
    rows = [o for o in _offers(env) if o.kind == "help_unload"]
    assert rows, "help offer not generated"
    return rows[-1]


# ---------- provisioning ----------

def test_provisioning_fresh_and_existing_and_idempotent(tmp_path):
    settings = _settings(tmp_path, "prov.db")
    env = _seed(settings, tmp_path, ensure=False)
    with env.factory() as s:
        first = ensure_offer_facts(s, env.wid, timestamp=10)
        second = ensure_offer_facts(s, env.wid, timestamp=20)
        s.commit()
        anna, crate = first
        assert anna.id == env.anna_id
        assert anna.world_id == env.wid and anna.type == "npc"
        assert anna.location_id == env.pier_id and anna.alive
        assert crate is not None and crate.location_id == env.pier_id
        assert crate.visual_instance_id == offer_crate_visual_instance_id(
            env.wid, env.pier_id)
        assert '"offer_crate"' in crate.object_metadata
        assert second[0].id == anna.id and second[1].id == crate.id
        assert s.query(Character).filter_by(id=env.anna_id).count() == 1
        assert s.query(WorldObject).filter(
            WorldObject.visual_instance_id == crate.visual_instance_id).count() == 1
        # repeated ensure remains one Anna / one crate
        ensure_offer_facts(s, env.wid)
        s.commit()
        assert s.query(Character).filter_by(id=env.anna_id).count() == 1
        assert s.query(WorldObject).filter(
            WorldObject.visual_instance_id == crate.visual_instance_id).count() == 1


def test_provisioning_concurrent_independent_sessions(tmp_path):
    settings = _settings(tmp_path, "prov_race.db")
    env = _seed(settings, tmp_path, ensure=False)
    barrier = threading.Barrier(2)

    def run(idx):
        with env.factory() as s:
            barrier.wait(timeout=5)
            if idx == 0:
                # standalone writer-lock path (fresh session; caller commits)
                ensure_offer_facts_locked(s, env.wid)
                s.commit()
            else:
                # savepoint path inside an existing writer transaction
                with command_receipts.writer_txn(s):
                    ensure_offer_facts(s, env.wid)
                    s.commit()
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(run, range(2))) == [True, True]
    with env.factory() as s:
        assert s.query(Character).filter_by(id=env.anna_id).count() == 1
        assert s.query(WorldObject).filter(
            WorldObject.visual_instance_id == offer_crate_visual_instance_id(
                env.wid, env.pier_id)).count() == 1


def test_provisioning_sanitization_and_two_worlds_no_collision(tmp_path):
    settings = _settings(tmp_path, "prov_two.db")
    env = _seed(settings, tmp_path, ensure=False)
    a = offer_anna_character_id("world.1")
    b = offer_anna_character_id("world_1")
    d = offer_anna_character_id("world/1")
    assert a != b and a != d and b != d
    assert a.startswith("npc_anna_") and b.startswith("npc_anna_")
    # safe id preserved verbatim; sanitized ids carry sha256[:8] suffix
    assert sanitize_world_id_token("world_1") == "world_1"
    digest_a = hashlib.sha256(b"world.1").hexdigest()[:8]
    digest_d = hashlib.sha256(b"world/1").hexdigest()[:8]
    assert sanitize_world_id_token("world.1") == f"world_1_{digest_a}"
    assert sanitize_world_id_token("world/1") == f"world_1_{digest_d}"
    assert a == f"npc_anna_world_1_{digest_a}"
    assert d == f"npc_anna_world_1_{digest_d}"
    with env.factory() as s:
        world = World(id="other-world", seed=1, start_real="0",
                      config_sha256="x")
        s.add(world)
        s.flush()
        pier = Location(world_id="other-world", type="pier", name="Пирс")
        s.add(pier)
        s.flush()
        other_user = make_user(s, "prov_other", "po@example.com")
        s.add(Character(
            id="plr_other_world", world_id="other-world", user_id=other_user.id,
            type="player", first_name="Тест", last_name="Мир",
            birth_date="1990-01-01", age=30, sex="M", alive=True,
            location_id=pier.id, control_mode="DIRECT",
            created_at=0, updated_at=0,
        ))
        s.commit()
        a1, c1 = ensure_offer_facts(s, env.wid, timestamp=1)
        a2, c2 = ensure_offer_facts(s, "other-world", timestamp=1)
        s.commit()
        assert a1.id != a2.id
        assert a2.id == offer_anna_character_id("other-world")
        assert c1.id != c2.id
        assert c2.world_id == "other-world"


# ---------- generation ----------

def test_generation_co_located_once_and_get_never_creates(tmp_path):
    settings = _settings(tmp_path, "gen.db")
    env = _seed(settings, tmp_path)
    app, client = _app_client(env)
    with client:
        _set_clock(env.factory, env.wid, 100)
        # GET before any dialogue start creates nothing
        r = client.get(f"/characters/{PLAYER}/offers")
        assert r.status_code == 200, r.text
        assert r.json() == {"offers": []}
        r1 = _dialogue_start(client, env.anna_id)
        assert r1.status_code == 201, r1.text
        rows = _offers(env)
        assert len(rows) == 1
        offer = rows[0]
        assert offer.kind == "help_unload" and offer.state == "offered"
        assert offer.game_day == 0
        assert offer.expires_game_ts == 1080
        assert offer.crate_id is not None
        # same-day repeat reuses the row
        r2 = _dialogue_start(client, env.anna_id)
        assert r2.status_code == 201, r2.text
        assert len(_offers(env)) == 1
        # GET again still one row, read-only
        listed = client.get(f"/characters/{PLAYER}/offers")
        assert listed.status_code == 200
        items = listed.json()["offers"]
        assert len(items) == 1 and set(items[0]) == {
            "id", "kind", "state", "npc_id", "npc_name", "expires_game_ts",
            "task_id", "gift_object_id", "observation_id", "game_day",
        }
        assert items[0]["npc_name"] == "Анна Ким"


def test_generation_requires_colocation_and_grounded_facts(tmp_path):
    settings = _settings(tmp_path, "gen_neg.db")
    env = _seed(settings, tmp_path)
    app, client = _app_client(env)
    with client:
        _set_clock(env.factory, env.wid, 100)
        with env.factory() as s:
            s.get(Character, PLAYER).location_id = env.settlement_id
            s.commit()
        r = _dialogue_start(client, env.anna_id)
        assert r.status_code == 201
        assert _offers(env) == []
        # back at pier but Anna not at pier -> still none
        with env.factory() as s:
            s.get(Character, PLAYER).location_id = env.pier_id
            s.get(Character, env.anna_id).location_id = env.settlement_id
            s.commit()
        _dialogue_start(client, env.anna_id)
        assert _offers(env) == []
        # crate removed -> grounded facts missing -> none
        with env.factory() as s:
            s.get(Character, env.anna_id).location_id = env.pier_id
            crate = s.query(WorldObject).filter_by(
                visual_instance_id=offer_crate_visual_instance_id(
                    env.wid, env.pier_id)).one()
            s.delete(crate)
            s.commit()
        _dialogue_start(client, env.anna_id)
        assert _offers(env) == []


# ---------- accept / decline ----------

def test_accept_happy_replay_different_key_and_busy(tmp_path):
    settings = _settings(tmp_path, "accept.db")
    env = _seed(settings, tmp_path)
    app, client = _app_client(env)
    with client:
        offer = _gen_help(env, client, ts=100)
        key = str(uuid.uuid4())
        r = client.post(f"/characters/{PLAYER}/offers/{offer.id}/accept",
                        headers={"Idempotency-Key": key})
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["offer_id"] == offer.id and body["state"] == "accepted"
        assert isinstance(body["task_id"], int)
        # replay same key -> same body (original status)
        again = client.post(f"/characters/{PLAYER}/offers/{offer.id}/accept",
                            headers={"Idempotency-Key": key})
        assert again.status_code == r.status_code and again.json() == body
        # different key on accepted -> 200 original task, no second task
        other_key = str(uuid.uuid4())
        diff = client.post(f"/characters/{PLAYER}/offers/{offer.id}/accept",
                           headers={"Idempotency-Key": other_key})
        assert diff.status_code == 200 and diff.json() == body
        with env.factory() as s:
            tasks = s.query(CharacterTask).filter_by(character_id=PLAYER).all()
            assert len(tasks) == 1
            task = tasks[0]
            assert task.task_type == "HELP_UNLOAD" and task.source == "player"
            assert task.status == "planned"
            params = __import__("json").loads(task.parameters)
            assert params["offer_id"] == offer.id and params["crate_id"] == offer.crate_id
            assert s.get(NpcOffer, offer.id).state == "accepted"
        # busy: second offered help is unavailable same day, use new day/env path
    # separate env for busy check (fresh offer + active task)
    env2 = _seed(_settings(tmp_path, "accept_busy.db"), tmp_path)
    app2, client2 = _app_client(env2)
    with client2:
        offer2 = _gen_help(env2, client2, ts=100)
        with env2.factory() as s:
            active = CharacterTask(
                character_id=PLAYER, priority=0, task_type="SLEEP",
                status="active", source="player", parameters="{}",
                created_at=90, started_at=90, ends_at=500,
            )
            s.add(active)
            s.commit()
        busy = client2.post(
            f"/characters/{PLAYER}/offers/{offer2.id}/accept",
            headers=_idem())
        assert busy.status_code == 409 and busy.json() == {"detail": "BUSY"}
        with env2.factory() as s:
            assert s.get(NpcOffer, offer2.id).state == "offered"
            assert s.query(CharacterTask).filter_by(
                character_id=PLAYER, task_type="HELP_UNLOAD").count() == 0


def test_accept_expired_decline_and_foreign_scope(tmp_path):
    settings = _settings(tmp_path, "scope.db")
    env = _seed(settings, tmp_path)
    app, client = _app_client(env)
    app_o, other_client = _app_client(env, user=env.other)
    with client, other_client:
        offer = _gen_help(env, client, ts=100)
        # decline + replay
        key = str(uuid.uuid4())
        d = client.post(f"/characters/{PLAYER}/offers/{offer.id}/decline",
                        headers={"Idempotency-Key": key})
        assert d.status_code == 200 and d.json() == {
            "offer_id": offer.id, "state": "declined"}
        d2 = client.post(f"/characters/{PLAYER}/offers/{offer.id}/decline",
                         headers={"Idempotency-Key": key})
        assert d2.status_code == 200 and d2.json() == d.json()
        with env.factory() as s:
            assert s.get(NpcOffer, offer.id).state == "declined"
        # foreign character 403; missing offer 404
        r = other_client.post(
            f"/characters/{PLAYER}/offers/{offer.id}/accept", headers=_idem())
        assert r.status_code == 403
        r = client.post(
            f"/characters/{PLAYER}/offers/999999/accept", headers=_idem())
        assert r.status_code == 404
        # foreign player's offer is 404 through own cid
        _set_clock(env.factory, env.wid, 100)
        r_foreign_gen = _dialogue_start(other_client, env.anna_id)
        assert r_foreign_gen.status_code == 201, r_foreign_gen.text
        with env.factory() as s:
            foreign_offer = s.query(NpcOffer).filter_by(
                player_character_id=FOREIGN).one()
            fid = foreign_offer.id
        r = client.post(
            f"/characters/{PLAYER}/offers/{fid}/accept", headers=_idem())
        assert r.status_code == 404
    # expiry stale deadline 409 and persisted on command
    env2 = _seed(_settings(tmp_path, "expire.db"), tmp_path)
    app2, c2 = _app_client(env2)
    with c2:
        offer2 = _gen_help(env2, c2, ts=100)
        _set_clock(env2.factory, env2.wid, 1080)
        stale = c2.post(
            f"/characters/{PLAYER}/offers/{offer2.id}/accept", headers=_idem())
        assert stale.status_code == 409 and stale.json() == {"detail": "OFFER_EXPIRED"}
        with env2.factory() as s:
            assert s.get(NpcOffer, offer2.id).state == "expired"
        listed = c2.get(f"/characters/{PLAYER}/offers").json()["offers"]
        assert listed[0]["state"] == "expired"


# ---------- cross-mode replay ----------

def test_cross_mode_replay_both_directions(tmp_path):
    from app.db.models import PresenceRuntimeState

    settings_on = _settings(tmp_path, "cross_on.db", flag=True)
    env = _seed(settings_on, tmp_path)
    with env.factory() as s:
        s.add(PresenceRuntimeState(id=1, generation="rt-cross", published_at=time.time()))
        s.commit()
    app_on, client_on = _app_client(env, settings=settings_on)
    with client_on:
        offer = _gen_help(env, client_on, ts=100)
        joined = client_on.post("/presence/join", json={
            "character_id": PLAYER, "client_instance_id": "tab-cross"})
        assert joined.status_code == 200, joined.text
        epoch = joined.json()["authority_epoch"]
        key = str(uuid.uuid4())
        first = client_on.post(
            f"/characters/{PLAYER}/offers/{offer.id}/accept",
            headers={"Idempotency-Key": key}, json={"expected_epoch": epoch})
        assert first.status_code == 201, first.text
        body = first.json()
        with env.factory() as s:
            from app.db.models import CharacterCommandReceipt
            assert s.query(CommandReceipt).filter_by(
                character_id=PLAYER, idempotency_key=key).count() == 1
            assert s.query(CharacterCommandReceipt).filter_by(
                character_id=PLAYER, idempotency_key=key).count() == 1
        # flag ON -> OFF replay same key
        settings_off = _settings(tmp_path, "cross_off_same.db",
                                 observations=False, flag=False)
        # reuse the same db path? _settings created new name; build copy of on with flag false
        settings_off = settings_on.model_copy(update={
            "world": settings_on.world.model_copy(
                update={"presence_authority_enabled": False})})
        app_off, client_off = _app_client(env, settings=settings_off)
        with client_off:
            replay = client_off.post(
                f"/characters/{PLAYER}/offers/{offer.id}/accept",
                headers={"Idempotency-Key": key})
            assert replay.status_code == 201 and replay.json() == body
            assert len([t for t in _tasks(env) if t.task_type == "HELP_UNLOAD"]) == 1
    # flag OFF -> flag ON replay (separate env/offer)
    settings_off2 = _settings(tmp_path, "cross_off.db", flag=False)
    env2 = _seed(settings_off2, tmp_path)
    with env2.factory() as s:
        s.add(PresenceRuntimeState(id=1, generation="rt-cross2", published_at=time.time()))
        s.commit()
    app_off2, client_off2 = _app_client(env2, settings=settings_off2)
    with client_off2:
        off_offer = _gen_help(env2, client_off2, ts=100)
        key2 = str(uuid.uuid4())
        r_off = client_off2.post(
            f"/characters/{PLAYER}/offers/{off_offer.id}/accept",
            headers={"Idempotency-Key": key2})
        assert r_off.status_code == 201, r_off.text
        body2 = r_off.json()
        settings_on2 = settings_off2.model_copy(update={
            "world": settings_off2.world.model_copy(
                update={"presence_authority_enabled": True})})
        app_on2, client_on2 = _app_client(env2, settings=settings_on2)
        with client_on2:
            joined2 = client_on2.post("/presence/join", json={
                "character_id": PLAYER, "client_instance_id": "tab-cross2"})
            assert joined2.status_code == 200, joined2.text
            epoch2 = joined2.json()["authority_epoch"]
            r_on = client_on2.post(
                f"/characters/{PLAYER}/offers/{off_offer.id}/accept",
                headers={"Idempotency-Key": key2},
                json={"expected_epoch": epoch2})
            assert r_on.status_code == 201 and r_on.json() == body2
            assert len([t for t in _tasks(env2) if t.task_type == "HELP_UNLOAD"]) == 1


def _tasks(env):
    with env.factory() as s:
        return s.query(CharacterTask).all()


def test_flag_on_stale_epoch_zero_writes(tmp_path):
    from app.db.models import CharacterCommandReceipt, PresenceRuntimeState

    settings_on = _settings(tmp_path, "stale_epoch.db", flag=True)
    env = _seed(settings_on, tmp_path)
    with env.factory() as s:
        s.add(PresenceRuntimeState(id=1, generation="rt-se", published_at=time.time()))
        s.commit()
    app, client = _app_client(env, settings=settings_on)
    with client:
        offer = _gen_help(env, client, ts=100)
        joined = client.post("/presence/join", json={
            "character_id": PLAYER, "client_instance_id": "tab-stale"})
        assert joined.status_code == 200
        epoch = joined.json()["authority_epoch"]
        r = client.post(
            f"/characters/{PLAYER}/offers/{offer.id}/accept",
            headers=_idem(), json={"expected_epoch": epoch + 77})
        assert r.status_code == 409
        with env.factory() as s:
            assert s.get(NpcOffer, offer.id).state == "offered"
            assert s.query(CharacterTask).filter_by(character_id=PLAYER).count() == 0
            assert s.query(CommandReceipt).count() == 0
            assert s.query(CharacterCommandReceipt).count() == 0


# ---------- execution / completion ----------

def test_help_completion_once_affection_diary(tmp_path):
    settings = _settings(tmp_path, "complete.db")
    env = _seed(settings, tmp_path)
    app, client = _app_client(env)
    with client:
        offer = _gen_help(env, client, ts=100)
        a = client.post(f"/characters/{PLAYER}/offers/{offer.id}/accept",
                        headers=_idem())
        assert a.status_code == 201, a.text
        task_id = a.json()["task_id"]
        # activate at 101, complete at 131 (30-minute duration)
        _tick(env, 101)
        with env.factory() as s:
            task = s.get(CharacterTask, task_id)
            assert task.status == "active"
            assert task.ends_at == 131
        # simulate ticks while client idle ("menu open")
        _tick(env, 200)
        with env.factory() as s:
            off = s.get(NpcOffer, offer.id)
            task = s.get(CharacterTask, task_id)
            assert off.state == "completed" and off.observation_id is None
            assert task.status == "completed" and task.completed_at == 131
            lo, hi = sorted([PLAYER, env.anna_id])
            rel = s.query(Relationship).filter_by(
                world_id=env.wid, character_a=lo, character_b=hi).one()
            aff = rel.affection
            assert aff == settings.social.initial_affection + 2.0
            diary = s.query(DiaryEntry).filter_by(
                character_id=PLAYER, source_type="task", source_id=task_id).all()
            assert len(diary) == 1 and diary[0].kind == "task_completed"
            events = s.query(WorldEvent).filter_by(
                world_id=env.wid, event_type="TASK_COMPLETED").all()
            assert len(events) == 1
        # duplicate terminal completion cannot double-apply
        with env.factory() as s:
            task = s.get(CharacterTask, task_id)
            char = s.get(Character, PLAYER)
            lifecycle.complete_task(s, env.wid, char, task, 200, settings)
            s.commit()
            rel = s.query(Relationship).filter_by(
                world_id=env.wid, character_a=lo, character_b=hi).one()
            assert rel.affection == aff
            assert s.query(CharacterTask).filter_by(
                character_id=PLAYER, task_type="HELP_UNLOAD").count() == 1
        diary_feed = client.get(f"/characters/{PLAYER}/diary").json()["items"]
        entry = next(i for i in diary_feed if i["kind"] == "task_completed")
        assert "Разгрузка ящика" in entry["body"]
        # second tick after completion does not re-emit completion
        _tick(env, 300)
        with env.factory() as s:
            events = s.query(WorldEvent).filter_by(
                world_id=env.wid, event_type="TASK_COMPLETED").all()
            assert len(events) == 1


def test_cancellation_and_failure_settle_offer(tmp_path):
    settings = _settings(tmp_path, "cancel.db")
    env = _seed(settings, tmp_path)
    app, client = _app_client(env)
    admin = make_user_with_role(env, "admin_off", "admin")
    app_a, admin_client = _app_client(env, user=admin)
    with client, admin_client:
        offer = _gen_help(env, client, ts=100)
        a = client.post(f"/characters/{PLAYER}/offers/{offer.id}/accept",
                        headers=_idem())
        task_id = a.json()["task_id"]
        cancel = admin_client.post(f"/admin/tasks/{task_id}/cancel")
        assert cancel.status_code == 200, cancel.text
        with env.factory() as s:
            assert s.get(CharacterTask, task_id).status == "cancelled"
            assert s.get(NpcOffer, offer.id).state == "cancelled"
    # failure path: crate removed after activation -> completion fails task/offer
    env2 = _seed(_settings(tmp_path, "fail.db"), tmp_path)
    app2, c2 = _app_client(env2)
    with c2:
        offer2 = _gen_help(env2, c2, ts=100)
        a2 = c2.post(f"/characters/{PLAYER}/offers/{offer2.id}/accept",
                     headers=_idem())
        tid2 = a2.json()["task_id"]
        _tick(env2, 101)
        with env2.factory() as s:
            crate = s.query(WorldObject).filter_by(
                visual_instance_id=offer_crate_visual_instance_id(
                    env2.wid, env2.pier_id)).one()
            s.delete(crate)
            s.commit()
        with env2.factory() as s:
            lifecycle.progress_tick(s, env2.wid, 200, env2.settings)
            s.commit()
            assert s.get(CharacterTask, tid2).status == "failed"
            assert s.get(NpcOffer, offer2.id).state == "failed"


def make_user_with_role(env, username, role):
    with env.factory() as s:
        return make_user(s, username, f"{username}@example.com", role=role)


# ---------- evening / gift / expiry ----------

def test_evening_gift_and_expiry_chain(tmp_path):
    settings = _settings(tmp_path, "evening.db")
    env = _seed(settings, tmp_path)
    app, client = _app_client(env)
    with client:
        offer = _gen_help(env, client, ts=100)
        client.post(f"/characters/{PLAYER}/offers/{offer.id}/accept",
                    headers=_idem())
        _tick(env, 101)
        _tick(env, 200)
        with env.factory() as s:
            assert s.get(NpcOffer, offer.id).state == "completed"
        # evening at 20:00 same day -> evening_fish offered on encounter
        _set_clock(env.factory, env.wid, 1200)
        r = _dialogue_start(client, env.anna_id)
        assert r.status_code == 201, r.text
        with env.factory() as s:
            rows = s.query(NpcOffer).filter_by(kind="evening_fish").all()
            assert len(rows) == 1
            e_offer = rows[0]
            assert e_offer.state == "offered" and e_offer.expires_game_ts == 1440
            eid = e_offer.id
        # accept gift -> exactly one fish object, visual defaults
        key = str(uuid.uuid4())
        g1 = client.post(f"/characters/{PLAYER}/offers/{eid}/accept",
                         headers={"Idempotency-Key": key})
        assert g1.status_code == 201, g1.text
        assert g1.json()["state"] == "completed"
        with env.factory() as s:
            fish = s.query(WorldObject).filter_by(object_type="fish").all()
            assert len(fish) == 1
            f = fish[0]
            assert f.quantity == 1 and f.owner_character_id == PLAYER
            assert f.location_id == env.pier_id
            assert f.object_metadata == "{}"
            assert f.visual_instance_id and f.appearance_version == 1
            assert s.get(NpcOffer, eid).gift_object_id == f.id
            assert s.get(NpcOffer, eid).state == "completed"
        # double gift accept (new key) -> one object
        g2 = client.post(f"/characters/{PLAYER}/offers/{eid}/accept",
                         headers=_idem())
        assert g2.status_code == 200 and g2.json()["state"] == "completed"
        with env.factory() as s:
            assert s.query(WorldObject).filter_by(object_type="fish").count() == 1
    # expired unaccepted help -> no evening offer; list shows expired variant
    env2 = _seed(_settings(tmp_path, "expired_variant.db"), tmp_path)
    app2, c2 = _app_client(env2)
    with c2:
        _gen_help(env2, c2, ts=100)
        _set_clock(env2.factory, env2.wid, 1200)
        _dialogue_start(c2, env2.anna_id)
        with env2.factory() as s:
            assert s.query(NpcOffer).filter_by(kind="evening_fish").count() == 0
        listed = c2.get(f"/characters/{PLAYER}/offers").json()["offers"]
        assert listed[0]["kind"] == "help_unload"
        assert listed[0]["state"] == "expired"
    # midnight boundary: evening expires at 1440; at 1439 accept ok, at 1440 expires
    env3 = _seed(_settings(tmp_path, "boundary.db"), tmp_path)
    app3, c3 = _app_client(env3)
    with c3:
        offer3 = _gen_help(env3, c3, ts=100)
        # complete help quickly
        c3.post(f"/characters/{PLAYER}/offers/{offer3.id}/accept",
                headers=_idem())
        _tick(env3, 101)
        _tick(env3, 200)
        _set_clock(env3.factory, env3.wid, 1200)
        _dialogue_start(c3, env3.anna_id)
        with env3.factory() as s:
            eve = s.query(NpcOffer).filter_by(kind="evening_fish").one()
            eid3 = eve.id
        _set_clock(env3.factory, env3.wid, 1440)
        stale = c3.post(f"/characters/{PLAYER}/offers/{eid3}/accept",
                        headers=_idem())
        assert stale.status_code == 409 and stale.json() == {"detail": "OFFER_EXPIRED"}
        # new day morning generates a fresh help offer (day 1)
        _set_clock(env3.factory, env3.wid, 1441)
        _dialogue_start(c3, env3.anna_id)
        with env3.factory() as s:
            days = {o.game_day for o in s.query(NpcOffer).filter_by(
                kind="help_unload").all()}
            assert days == {0, 1}


def test_boundary_help_cutoff_strict_joint(tmp_path):
    settings = _settings(tmp_path, "cutoff.db")
    env = _seed(settings, tmp_path)
    app, client = _app_client(env)
    with client:
        _set_clock(env.factory, env.wid, 1079)
        r = _dialogue_start(client, env.anna_id)
        assert r.status_code == 201
        with env.factory() as s:
            off = s.query(NpcOffer).filter_by(kind="help_unload").one()
            oid = off.id
            assert off.expires_game_ts == 1080
        # at exactly 1080 accept is expired
        _set_clock(env.factory, env.wid, 1080)
        r = client.post(f"/characters/{PLAYER}/offers/{oid}/accept",
                        headers=_idem())
        assert r.status_code == 409 and r.json() == {"detail": "OFFER_EXPIRED"}
    # after 18:00 no new help offer generated
    env2 = _seed(_settings(tmp_path, "cutoff2.db"), tmp_path)
    app2, c2 = _app_client(env2)
    with c2:
        _set_clock(env2.factory, env2.wid, 1080)
        _dialogue_start(c2, env2.anna_id)
        assert _offers(env2) == []


# ---------- FLUX isolation ----------

def test_flux_reservation_disabled_and_enabled(tmp_path):
    # disabled: no reservation, honest missing frame (observation_id null)
    settings = _settings(tmp_path, "flux_off.db", observations=False)
    env = _seed(settings, tmp_path)
    app, client = _app_client(env)
    with client:
        offer = _gen_help(env, client, ts=100)
        client.post(f"/characters/{PLAYER}/offers/{offer.id}/accept",
                    headers=_idem())
        _tick(env, 101)
        _tick(env, 200)
        with env.factory() as s:
            assert s.get(NpcOffer, offer.id).state == "completed"
            assert s.get(NpcOffer, offer.id).observation_id is None
            assert s.query(VisualObservation).count() == 0
    # enabled: reservation created inside savepoint, observation_id stored
    settings_on = _settings(tmp_path, "flux_on.db", observations=True)
    env_on = _seed(settings_on, tmp_path)
    app_on, c_on = _app_client(env_on)
    with c_on:
        offer_on = _gen_help(env_on, c_on, ts=100)
        c_on.post(f"/characters/{PLAYER}/offers/{offer_on.id}/accept",
                  headers=_idem())
        _tick(env_on, 101)
        _tick(env_on, 200)
        with env_on.factory() as s:
            off = s.get(NpcOffer, offer_on.id)
            assert off.state == "completed"
            assert off.observation_id is not None
            obs = s.get(VisualObservation, off.observation_id)
            assert obs is not None and obs.observer_character_id == PLAYER
            render = s.get(VisualObservationRender, obs.asset_id)
            assert render is not None and render.status == "pending"


def test_flux_reservation_failure_does_not_rollback_help(tmp_path, monkeypatch):
    settings = _settings(tmp_path, "flux_fail.db", observations=True)
    env = _seed(settings, tmp_path)
    app, client = _app_client(env)
    with client:
        offer = _gen_help(env, client, ts=100)
        a = client.post(f"/characters/{PLAYER}/offers/{offer.id}/accept",
                        headers=_idem())
        task_id = a.json()["task_id"]

        def boom(*args, **kwargs):
            raise RuntimeError("stub reservation failure")

        from app.visual import observations as obs_module
        monkeypatch.setattr(obs_module, "reserve_observation_no_commit", boom)
        _tick(env, 101)
        _tick(env, 200)
        with env.factory() as s:
            off = s.get(NpcOffer, offer.id)
            task = s.get(CharacterTask, task_id)
            assert off.state == "completed" and off.observation_id is None
            assert task.status == "completed"
            assert s.query(VisualObservation).count() == 0
            lo, hi = sorted([PLAYER, env.anna_id])
            rel = s.query(Relationship).filter_by(
                world_id=env.wid, character_a=lo, character_b=hi).one()
            assert rel.affection == settings.social.initial_affection + 2.0


def test_flux_rollback_before_outer_commit_leaves_neither(tmp_path):
    settings = _settings(tmp_path, "flux_rollback.db", observations=True)
    env = _seed(settings, tmp_path)
    app, client = _app_client(env)
    with client:
        offer = _gen_help(env, client, ts=100)
        a = client.post(f"/characters/{PLAYER}/offers/{offer.id}/accept",
                        headers=_idem())
        task_id = a.json()["task_id"]
        _tick(env, 101)  # activate and commit
        with env.factory() as s:
            task = s.get(CharacterTask, task_id)
            char = s.get(Character, PLAYER)
            assert task.status == "active"
            lifecycle.complete_task(s, env.wid, char, task, 131, settings)
            # pre-commit state inside this transaction has gameplay + reservation
            assert s.get(NpcOffer, offer.id).state == "completed"
            assert s.query(VisualObservation).count() == 1
            s.rollback()
        with env.factory() as s:
            assert s.get(CharacterTask, task_id).status == "active"
            assert s.get(NpcOffer, offer.id).state == "accepted"
            assert s.query(VisualObservation).count() == 0
            assert s.query(VisualObservationRender).count() == 0
            assert s.query(DiaryEntry).filter_by(source_type="task").count() == 0
