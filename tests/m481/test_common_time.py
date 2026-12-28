"""Committed time and command recovery on real, independent SQLite sessions."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.orm import sessionmaker
from tests.helpers import auth_client
from tests.m399.test_arbiter import arbiter_env
from tests.m399.test_takeover_b4 import tick_env

from app.api import command_receipts, dialogue, ticker
from app.api.app import create_app
from app.db.models import (
    Character,
    CharacterHealth,
    CharacterPresenceEvent,
    CharacterReturnCheckpoint,
    CharacterTask,
    CommandReceipt,
    DialogueMessage,
    User,
    World,
    WorldClock,
    WorldEvent,
    bootstrap,
    create_engine_factory,
)

__all__ = ["arbiter_env", "tick_env"]


def _settings(env, authority=False):
    return env.settings.model_copy(update={
        "world": env.settings.world.model_copy(update={
            "presence_authority_enabled": authority,
            "live_tick_interval_s": 60,
        }),
    })


def _event(session, env, event_type="SALARY_PAID", *, world=None, actor=None, payload=None):
    row = WorldEvent(
        world_id=world or env.world_id, game_timestamp=1000, event_type=event_type,
        actor_id=actor or env.character_id, location_id=1, payload=json.dumps(payload or {}),
    )
    session.add(row)
    session.flush()
    return row.id


def _task(env, *, character_id=None, status="active", end=1001):
    return CharacterTask(
        character_id=character_id or env.character_id, priority=1, task_type="SLEEP", status=status,
        source="player", parameters="{}", created_at=1000,
        started_at=1000 if status != "planned" else None, ends_at=end,
        completed_at=1000 if status == "completed" else None,
    )


def _ready_clock(env):
    with env.factory.begin() as session:
        clock = session.get(WorldClock, env.world_id)
        clock.game_timestamp = 1000
        clock.time_scale = 1.0
        session.get(Character, env.character_id).control_mode = "DIRECT"
        # Keep the NPC asleep during the short observation window so the
        # arbiter fixture's trips and trade balances are not part of this test.
        session.get(CharacterHealth, env.npc_id).health = 100.0
        session.add(_task(env, character_id=env.npc_id, end=1480))


@pytest.fixture
def api(arbiter_env):
    env = arbiter_env
    settings = _settings(env)
    app = create_app(settings, env.factory)
    with auth_client(app, settings, env.owner) as client:
        yield env, client


def test_two_clients_share_time_while_one_reads_menu_and_task_completes_once(tick_env):
    env = tick_env
    settings = _settings(env)
    _ready_clock(env)
    with env.factory.begin() as session:
        task = _task(env)
        session.add(task)
    app = create_app(settings, env.factory)
    with (
        auth_client(app, settings, env.owner) as menu,
        auth_client(app, settings, env.owner) as other,
    ):
        prefix = f"/characters/{env.character_id}"
        assert menu.get(f"{prefix}/tasks").json()["active"][0]["id"] == task.id
        for expected in [1001, 1002, 1003]:
            assert ticker.step_world_live(env.factory, settings, 0) == 0
            assert menu.get("/world").json()["game_timestamp"] == expected
            assert other.get("/world").json()["game_timestamp"] == expected
        assert menu.get(f"{prefix}/tasks").json()["recent_terminal"][0]["id"] == task.id
    with env.factory() as session:
        rows = session.query(WorldEvent).filter_by(
            world_id=env.world_id, actor_id=env.character_id, event_type="TASK_COMPLETED",
        ).all()
        assert [json.loads(row.payload) for row in rows] == [
            {"task_type": "SLEEP", "task_id": task.id},
        ]
        assert session.get(CharacterTask, task.id).status == "completed"


@pytest.mark.parametrize("authority", [False, True])
def test_admin_pause_freezes_both_modes_but_expiry_still_commits(tick_env, authority):
    env = tick_env
    settings = _settings(env, authority)
    _ready_clock(env)
    app = create_app(settings, env.factory)
    with env.factory.begin() as session:
        admin = User(
            username="time-admin", email="time-admin@example.test", created_at=0,
            session_generation="admin-session", role="admin",
        )
        session.add(admin)
        task = _task(env, end=1002)
        session.add(task)
    with auth_client(app, settings, admin) as client:
        assert client.post("/admin/world/pause").json() == {"is_paused": True}
        if authority:
            ticker._publish_runtime_generation(settings, env.factory)
            with auth_client(app, settings, env.owner) as owner:
                joined = owner.post("/presence/join", json={
                    "character_id": env.character_id, "client_instance_id": "time-test",
                })
                assert joined.status_code == 200, joined.text
        env.clock.advance(46)
        for _ in range(3):
            assert ticker.step_world_live(env.factory, settings, .25) == .25
        with env.factory() as session:
            assert session.query(CharacterPresenceEvent).filter_by(
                character_id=env.character_id, reason="expire",
            ).count() == int(authority)
            assert session.get(CharacterTask, task.id).status == "active"
        assert client.get("/world").json()["game_timestamp"] == 1000
        assert client.post("/admin/world/resume").json() == {"is_paused": False}
        assert ticker.step_world_live(env.factory, settings, .25) == .25
        assert client.get("/world").json()["game_timestamp"] == 1001


def test_lost_response_service_and_concurrent_http_retries(api):
    env, client = api
    key = str(uuid4())

    def effect(session):
        event_id = _event(session, env)
        return 201, {"event_id": event_id}

    with env.factory() as session:
        command_receipts.execute_command(
            session, method="POST", route="/test", path_params=None, body={"value": 1},
            idempotency_key=key,
            resolve=lambda _: (env.character_id, env.owner_id, env.world_id),
            execute=effect,
        )  # The response is lost.
    prefix = f"/characters/{env.character_id}"
    recovered = client.get(f"{prefix}/commands/{key}")
    assert recovered.headers["Cache-Control"] == "no-store"
    assert recovered.json() == {
        "state": "committed", "http_status": 201,
        "result": {"event_id": recovered.json()["event_cursor"]},
        "event_cursor": recovered.json()["event_cursor"], "game_timestamp": 0,
    }
    with env.factory() as session:
        assert session.query(WorldEvent).count() == 1

    headers = {"Idempotency-Key": str(uuid4())}
    route = f"{prefix}/outfit"
    start = threading.Barrier(2)

    def duplicate():
        settings = _settings(env)
        with auth_client(create_app(settings, env.factory), settings, env.owner) as peer:
            start.wait(timeout=5)
            return peer.patch(route, headers=headers, json={"outfit_mode": "formal"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: duplicate(), range(2)))
    assert [r.status_code for r in results] == [200, 200]
    assert results[0].json() == results[1].json()
    bad = client.patch(route, headers=headers, json={"outfit_mode": "casual"})
    assert (bad.status_code, bad.json()) == (409, {"detail": "COMMAND_CONFLICT"})
    mismatch = client.patch(route, headers=headers, json={
        "idempotency_key": "different", "outfit_mode": "casual",
    })
    assert (mismatch.status_code, mismatch.json()) == (409, {"detail": "idempotency_key_mismatch"})
    with env.factory() as session:
        assert session.get(Character, env.character_id).outfit == "formal"
        assert session.query(CommandReceipt).filter_by(
            idempotency_key=headers["Idempotency-Key"],
        ).count() == 1


def test_summary_honest_states_pagination_and_task_correlation(api):
    env, client = api
    prefix = f"/characters/{env.character_id}"
    summary, checkpoint = f"{prefix}/return-summary", f"{prefix}/return-checkpoint"
    first = client.get(summary).json()
    assert first["state"] == "first"
    assert first["boundary"] == "acknowledged_snapshot"
    assert first["hero"] == {"alive": True, "location": {"id": 1, "name": "Arbiter island"}}
    assert first["events"] == []
    assert client.post(checkpoint, json={"event_id": first["through"]}).status_code == 200
    assert client.get(summary).json()["state"] == "empty"

    with env.factory.begin() as session:
        session.add(World(id="elsewhere", seed=1, start_real="", config_sha256=""))
        tasks = [_task(env, status=s) for s in ("completed", "completed", "planned")]
        session.add_all(tasks)
        session.flush()
        historical = _event(session, env, "TASK_COMPLETED", payload={"task_type": "SLEEP"})
        real = _event(session, env, "TASK_COMPLETED", payload={
            "task_type": "SLEEP", "task_id": tasks[1].id,
        })
        last = _event(session, env)
        _event(session, env, world="elsewhere")
    page1 = client.get(summary, params={"limit": 1}).json()
    assert page1["state"] == "returned"
    assert (page1["next"], page1["through"], page1["has_more"]) == (historical, last, True)
    assert page1["tasks"]["completed"] == []
    assert page1["tasks"]["planned"][0]["id"] == tasks[2].id
    with env.factory.begin() as session:
        later = _event(session, env)
    page2 = client.get(summary, params={
        "since": page1["next"], "through": page1["through"],
    }).json()
    assert (page2["next"], page2["through"], page2["has_more"]) == (last, last, False)
    assert [event["id"] for event in page2["events"]] == [real, last]
    assert {event["game_timestamp"] for event in page2["events"]} == {1000}
    assert [row["id"] for row in page2["tasks"]["completed"]] == [tasks[1].id]
    inverted = client.get(summary, params={"since": later, "through": last})
    assert inverted.json()["state"] == "incomplete"
    assert client.post(checkpoint, json={"event_id": later + 1}).status_code == 422
    acknowledged = client.post(checkpoint, json={"event_id": later}).json()
    assert client.post(checkpoint, json={"event_id": last}).json() == acknowledged
    assert client.get(summary).json()["state"] == "empty"


def test_scan_bound_counts_unrelated_events_and_keeps_cursor(api):
    env, client = api
    prefix = f"/characters/{env.character_id}"
    assert client.post(f"{prefix}/return-checkpoint", json={"event_id": 0}).status_code == 200
    with env.factory.begin() as session:
        ids = [_event(session, env, actor=env.npc_id) for _ in range(500)]
        qualifying = _event(session, env)
    route = f"{prefix}/return-summary"
    page = client.get(route).json()
    assert (page["state"], page["next"], page["through"], page["has_more"]) == (
        "incomplete", ids[-1], qualifying, True,
    )
    assert page["events"] == []
    continuation = client.get(route, params={"since": page["next"], "through": qualifying}).json()
    assert [event["id"] for event in continuation["events"]] == [qualifying]
    assert continuation["has_more"] is False


def test_off_mode_slow_dialogue_does_not_block_tick_and_retry_is_one_exchange(
    tick_env, monkeypatch,
):
    env = tick_env
    settings = _settings(env)
    _ready_clock(env)
    entered, finish = threading.Event(), threading.Event()
    calls = []

    def delayed_reply(session, *_):
        calls.append(True)
        assert not session.in_transaction()
        entered.set()
        assert finish.wait(timeout=10)
        return "Да, давай поговорим."

    monkeypatch.setattr(dialogue, "llm_reply", delayed_reply)
    app = create_app(settings, env.factory)
    with auth_client(app, settings, env.owner) as client:
        start = client.post("/dialogue/start", json={"npc_id": env.npc_id})
        assert start.status_code == 201, start.text
        sid = start.json()["session_id"]
        route = f"/dialogue/{sid}/message"
        headers = {"Idempotency-Key": str(uuid4())}

        def send():
            return client.post(route, headers=headers, json={"content": "Привет!"})

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(send)
            try:
                assert entered.wait(timeout=5)
                assert ticker.step_world_live(env.factory, settings, 0) == 0
                assert client.get("/world").json()["game_timestamp"] == 1001
                assert not pending.done()
            finally:
                finish.set()
            committed = pending.result(timeout=5)
        assert committed.status_code == 200, committed.text
        assert send().json() == committed.json()
        assert len(calls) == 1
        with env.factory() as session:
            messages = session.query(DialogueMessage).filter_by(session_id=sid).order_by(
                DialogueMessage.id,
            ).all()
            assert [(m.sender, m.game_timestamp) for m in messages] == [
                ("user", 1001), ("npc", 1001),
            ]


def test_legacy_additive_bootstrap_restart_ownership_and_account_deletion(arbiter_env):
    env = arbiter_env
    settings = _settings(env)
    with env.factory.begin() as session:
        session.execute(text("DROP TABLE command_receipts"))
        session.execute(text("DROP TABLE character_return_checkpoints"))
        stranger = User(
            username="stranger", email="stranger@example.test", created_at=0,
            session_generation="other-session",
        )
        session.add(stranger)
        event_id = _event(session, env)
    assert "command_receipts" not in inspect(env.engine).get_table_names()
    bootstrap(env.engine, settings, seed=42)
    prefix = f"/characters/{env.character_id}"
    key = str(uuid4())
    with auth_client(create_app(settings, env.factory), settings, env.owner) as owner:
        checkpoint = owner.post(f"{prefix}/return-checkpoint", json={"event_id": event_id})
        assert checkpoint.status_code == 200
        response = owner.patch(f"{prefix}/outfit", headers={"Idempotency-Key": key}, json={
            "outfit_mode": "formal",
        })
        assert response.status_code == 200, response.text
    env.engine.dispose()
    engine = create_engine_factory(settings)
    try:
        bootstrap(engine, settings, seed=42)
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        app = create_app(settings, factory)
        with auth_client(app, settings, stranger) as foreign:
            assert foreign.get(f"{prefix}/return-summary").status_code == 403
            denied = foreign.post(f"{prefix}/return-checkpoint", json={"event_id": 0})
            assert denied.status_code == 403
            assert foreign.get(f"{prefix}/commands/{key}").status_code == 403
        with auth_client(app, settings, env.owner) as owner:
            assert owner.get(f"{prefix}/return-summary").json()["state"] == "empty"
            assert owner.get(f"{prefix}/commands/{key}").json()["result"]["outfit_mode"] == "formal"
            missing = owner.get(f"{prefix}/commands/unseen")
            assert (missing.status_code, missing.json()) == (404, {"detail": "COMMAND_NOT_FOUND"})
            assert missing.headers["Cache-Control"] == "no-store"
            deleted = owner.post("/auth/account/delete", json={"confirm": env.owner.username})
            assert deleted.status_code == 200, deleted.text
        with factory() as session:
            assert session.query(CommandReceipt).count() == 0
            assert session.query(CharacterReturnCheckpoint).count() == 0
            assert session.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
            assert session.execute(text("PRAGMA foreign_key_check")).all() == []
            assert session.get(User, stranger.id) is not None
    finally:
        engine.dispose()
