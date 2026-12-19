"""Join return summaries through the authenticated API and real SQLite journal."""

import json
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from tests.helpers import auth_client
from tests.m399.test_arbiter import _seed_active, arbiter_env
from tests.m399.test_lease_races import _run_concurrently
from tests.m399.test_presence_api import _app_client, _hb_body, _join_body, _publish_generation

from app.db.models import (
    Character,
    CharacterCommandReceipt,
    CharacterPresence,
    CharacterPresenceEvent,
    CharacterPresenceParticipant,
    CharacterTask,
    Location,
    PresenceRuntimeState,
    User,
    World,
    WorldClock,
    WorldEvent,
)
from app.events import texts
from app.presence.lease import JOURNAL_CURSOR_FLAG, decode_journal_cursor

__all__ = ["arbiter_env"]

_GAME_TIME = 100
_PRIVATE = "private journal marker"


@pytest.fixture
def api(arbiter_env):
    env = arbiter_env
    with env.factory.begin() as session:
        session.get(WorldClock, env.world_id).game_timestamp = _GAME_TIME
    _publish_generation(env)
    app, client = _app_client(env)
    with client:
        yield app, client


def _post(client, action, body):
    response = client.post(f"/presence/{action}", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _join(client, tab="tab-a"):
    return _post(client, "join", {**_join_body(tab=tab), "return_summary": True})


def _leave(client):
    joined = _post(client, "join", _join_body())
    left = _post(client, "leave", _hb_body(epoch=joined["authority_epoch"]))
    assert left["state"] == "ABSENT"
    return left


def _history(session, env):
    return (
        session.query(CharacterPresenceEvent)
        .filter_by(character_id=env.character_id)
        .order_by(CharacterPresenceEvent.id)
        .all()
    )


def _event(
    session, env, event_type="SALARY_PAID", *, actor="owner-a", target=None,
    world=None, timestamp=_GAME_TIME, **payload,
):
    row = WorldEvent(
        world_id=world or env.world_id,
        game_timestamp=timestamp,
        event_type=event_type,
        actor_id=actor,
        target_id=target,
        location_id=1,
        payload=json.dumps({"private_note": _PRIVATE, **payload}),
    )
    session.add(row)
    session.flush()
    return row.id


def test_first_then_reconnect_second_tab_and_session_fence(arbiter_env, api):
    env = arbiter_env
    app, client = api
    first = _join(client)
    assert first["return_summary"]["state"] == "first"
    assert first["return_summary"]["events"] == []
    epoch = first["authority_epoch"]
    for tab in ("tab-a", "tab-b"):
        joined = _join(client, tab)
        assert joined["authority_epoch"] == epoch
        assert "return_summary" not in joined
    heartbeat = _post(client, "heartbeat", {**_hb_body(epoch=epoch), "return_summary": True})
    assert "return_summary" not in heartbeat

    with env.factory.begin() as session:
        user = session.get(User, env.owner_id)
        user.session_generation = "rotated-session"
    with auth_client(app, env.settings, user) as rotated_client:
        fenced = _join(rotated_client, "tab-c")
    assert fenced["authority_epoch"] > epoch
    assert "return_summary" not in fenced
    assert [row["client_instance_id"] for row in fenced["participants"]] == ["tab-c"]
    with env.factory() as session:
        presence = session.get(CharacterPresence, env.character_id)
        assert (presence.state, presence.epoch) == ("PRESENT", fenced["authority_epoch"])
        assert [(row.from_state, row.to_state, row.reason) for row in _history(session, env)] == [
            ("ABSENT", "PRESENT", "join"),
            ("PRESENT", "PRESENT", "session_generation_mismatch"),
        ]


def test_verified_return_keeps_latest_five_and_only_public_fields(arbiter_env, api):
    env = arbiter_env
    _, client = api
    _leave(client)
    with env.factory.begin() as session:
        ids = [_event(session, env, timestamp=_GAME_TIME - 5 + i) for i in range(6)]
        foreign = _event(session, env, actor=env.npc_id)
        future = _event(session, env, timestamp=_GAME_TIME + 1)

    summary = _join(client)["return_summary"]
    assert summary["state"] == "returned"
    assert summary["events"] == [
        {
            "id": event_id,
            "event_type": "SALARY_PAID",
            "game_timestamp": _GAME_TIME - 5 + i,
            "text": "Owner A получила зарплату",
        }
        for i, event_id in enumerate(ids[1:], start=1)
    ]
    assert _PRIVATE not in json.dumps(summary)
    with env.factory() as session:
        first, loss, rejoin = _history(session, env)
        assert [first.reason, loss.reason, rejoin.reason] == ["join", "leave", "join"]
        v2, lower = decode_journal_cursor(loss.event_cursor)
        assert v2 and lower < ids[0] < foreign < future
        assert decode_journal_cursor(rejoin.event_cursor) == (True, future)
        stored = session.query(WorldEvent).filter(WorldEvent.id > lower).order_by(WorldEvent.id)
        assert [row.id for row in stored] == [*ids, foreign, future]
        assert all(_PRIVATE in row.payload for row in stored)
        assert session.query(CharacterTask).count() == 0
        assert session.query(CharacterCommandReceipt).count() == 0


def test_return_cursor_endpoints_at_same_game_time(arbiter_env, api):
    env = arbiter_env
    _, client = api
    with env.factory.begin() as session:
        at_loss = _event(session, env)
    _leave(client)
    with env.factory.begin() as session:
        at_join = _event(session, env)
    # Append after join sampled the watermark, but before projection, at the same game time.
    with env.engine.begin() as connection:
        connection.exec_driver_sql("""
            CREATE TRIGGER after_join_journal AFTER INSERT ON character_presence_events
            WHEN NEW.reason = 'join'
            BEGIN
                INSERT INTO world_events (world_id, game_timestamp, event_type, actor_id, payload)
                SELECT world_id, NEW.game_timestamp, 'SALARY_PAID', NEW.character_id, '{}'
                FROM characters WHERE id = NEW.character_id;
            END
        """)

    summary = _join(client)["return_summary"]
    assert summary["state"] == "returned"
    assert [row["id"] for row in summary["events"]] == [at_join]
    with env.factory() as session:
        _, loss, rejoin = _history(session, env)
        assert decode_journal_cursor(loss.event_cursor) == (True, at_loss)
        assert decode_journal_cursor(rejoin.event_cursor) == (True, at_join)
        later = session.query(WorldEvent).filter(WorldEvent.id > at_join).one()
        assert later.actor_id == env.character_id
        assert later.game_timestamp == loss.game_timestamp == rejoin.game_timestamp == _GAME_TIME


def test_return_filters_relevance_and_world(arbiter_env, api):
    env = arbiter_env
    _, client = api
    _leave(client)
    with env.factory.begin() as session:
        session.add(World(id="elsewhere", seed=0, start_real="", config_sha256=""))
        session.flush()
        _event(session, env, world="elsewhere")
        # Object and organization targets are not characters, even when the IDs collide.
        _event(session, env, "ITEM_CONSUMED", actor=env.npc_id, target=env.character_id)
        _event(session, env, "SUPPLY_ARRIVED", actor=env.npc_id, target=env.character_id)
        _event(session, env, "SOCIAL_INTERACTION", actor=env.npc_id, target_id=env.character_id)
        for code in (
            "WEATHER_CHANGED", "AI_DECISION", "MEMORY_CREATED", "CONTROL_CHANGED",
            "MESSAGE_SENT", "UNKNOWN_JOURNAL_TYPE",
        ):
            _event(session, env, code, target=env.character_id)
        bilateral = _event(session, env, "SOCIAL_INTERACTION", actor=env.npc_id,
                           target=env.character_id)
        unilateral = _event(session, env)

    summary = _join(client)["return_summary"]
    assert summary["state"] == "returned"
    assert [(row["id"], row["event_type"], row["text"]) for row in summary["events"]] == [
        (bilateral, "SOCIAL_INTERACTION", "Npc A и Owner A пообщались"),
        (unilateral, "SALARY_PAID", "Owner A получила зарплату"),
    ]


def test_return_skips_raw_code_fallback(arbiter_env, api, monkeypatch):
    env = arbiter_env
    _, client = api
    _leave(client)
    template = texts.TEMPLATES["SALARY_PAID"]

    def render_salary(event, payload, names):
        if payload.get("amount") == []:
            raise TypeError("invalid historical salary amount")
        return template(event, payload, names)

    # Inject a payload-specific template failure, not a replacement for the renderer.
    monkeypatch.setitem(texts.TEMPLATES, "SALARY_PAID", render_salary)
    with env.factory.begin() as session:
        rendered = _event(session, env)
        malformed = _event(session, env, amount=[])
        row = session.get(WorldEvent, malformed)
        assert texts.render_event_texts(session, [row]) == {malformed: "SALARY_PAID"}

    summary = _join(client)["return_summary"]
    assert summary["state"] == "returned"
    assert [row["id"] for row in summary["events"]] == [rendered]


@pytest.mark.parametrize("active_task", [True, False], ids=["active-task", "no-task"])
def test_return_snapshots_current_location_and_task_without_mutating_them(
    arbiter_env, api, active_task,
):
    env = arbiter_env
    _, client = api
    _leave(client)
    with env.factory.begin() as session:
        location = Location(
            id=2, world_id=env.world_id, type="island", name="Return island",
            capacity=100, access_level="public",
        )
        session.add(location)
        session.flush()
        session.get(Character, env.character_id).location_id = location.id
        expected_location = {"id": location.id, "name": location.name}
    expected_task = None
    if active_task:
        task_id = _seed_active(
            env, task_type="SLEEP", started_at=_GAME_TIME - 1, ends_at=_GAME_TIME + 20,
        )
        expected_task = {
            "id": task_id, "task_type": "SLEEP", "status": "active", "ends_at": _GAME_TIME + 20,
        }

    summary = _join(client)["return_summary"]
    assert summary["state"] == "empty"
    assert summary["location"] == expected_location
    assert summary["task"] == expected_task
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        location = session.get(Location, character.location_id)
        assert {"id": character.location_id, "name": location.name} == expected_location
        tasks = session.query(CharacterTask).filter_by(character_id=env.character_id).all()
        if expected_task is None:
            assert tasks == []
        else:
            task, = tasks
            assert {field: getattr(task, field) for field in expected_task} == expected_task
            assert task.started_at == _GAME_TIME - 1
            assert task.completed_at is None


def test_verified_zero_events_is_empty(arbiter_env, api):
    env = arbiter_env
    _, client = api
    _leave(client)
    summary = _join(client)["return_summary"]
    assert summary["state"] == "empty"
    assert summary["events"] == []
    with env.factory() as session:
        _, loss, rejoin = _history(session, env)
        assert loss.event_cursor == rejoin.event_cursor
        assert decode_journal_cursor(loss.event_cursor)[0]


@pytest.mark.parametrize("gap", [
    "legacy-v1", "null-cursor", "inverted-cursor", "restart-invalidation",
    "generation-mismatch", "intervening-absent", "lost-boundary",
])
def test_unverified_loss_is_incomplete(arbiter_env, api, gap):
    env = arbiter_env
    _, client = api
    if gap == "restart-invalidation":
        _post(client, "join", _join_body())
        _publish_generation(env)
    else:
        _leave(client)
        if gap == "intervening-absent":
            _publish_generation(env)
        with env.factory.begin() as session:
            loss = _history(session, env)[1]
            if gap == "legacy-v1":
                loss.event_cursor = loss.game_timestamp
            elif gap == "null-cursor":
                loss.event_cursor = None
            elif gap == "inverted-cursor":
                loss.event_cursor = JOURNAL_CURSOR_FLAG | 1_000_000
            elif gap == "generation-mismatch":
                loss.runtime_generation = "old-runtime"
            elif gap == "intervening-absent":
                # Isolate the extra transition from the generation-mismatch check.
                loss.runtime_generation = session.get(PresenceRuntimeState, 1).generation
            elif gap == "lost-boundary":
                session.delete(loss)
    with env.factory.begin() as session:
        _event(session, env)

    summary = _join(client)["return_summary"]
    assert summary["state"] == "incomplete"
    assert summary["events"] == []
    assert summary["message"] == "Часть истории отсутствует"
    with env.factory() as session:
        transitions = _history(session, env)
        assert transitions[-1].from_state == "ABSENT"
        assert transitions[-1].reason == "join"
        if gap == "intervening-absent":
            assert (transitions[2].from_state, transitions[2].to_state) == ("ABSENT", "ABSENT")
        elif gap == "restart-invalidation":
            assert (transitions[1].from_state, transitions[1].reason) == (
                "PRESENT", "runtime_invalidated",
            )
        elif gap == "generation-mismatch":
            assert transitions[1].runtime_generation != transitions[-1].runtime_generation


@pytest.mark.parametrize("gap", ["legacy-v1", "null-cursor", "inverted-cursor"])
def test_unverified_join_cursor_is_incomplete(arbiter_env, api, gap):
    env = arbiter_env
    _, client = api
    with env.factory.begin() as session:
        at_loss = _event(session, env)
    _leave(client)
    with env.factory.begin() as session:
        _event(session, env)
    cursor = {
        "legacy-v1": _GAME_TIME,
        "null-cursor": None,
        "inverted-cursor": JOURNAL_CURSOR_FLAG | (at_loss - 1),
    }[gap]
    sql_cursor = "NULL" if cursor is None else str(cursor)
    # Change only the rejoin row, before the API projects its journal window.
    with env.engine.begin() as connection:
        connection.exec_driver_sql(f"""
            CREATE TRIGGER untrusted_join_cursor AFTER INSERT ON character_presence_events
            WHEN NEW.reason = 'join'
            BEGIN
                UPDATE character_presence_events SET event_cursor = {sql_cursor}
                WHERE id = NEW.id;
            END
        """)

    summary = _join(client)["return_summary"]
    assert summary["state"] == "incomplete"
    assert summary["events"] == []
    assert summary["message"] == "Часть истории отсутствует"
    with env.factory() as session:
        _, loss, rejoin = _history(session, env)
        assert decode_journal_cursor(loss.event_cursor) == (True, at_loss)
        assert rejoin.event_cursor == cursor


def test_concurrent_return_joins_share_epoch_and_only_one_summary(arbiter_env, api):
    env = arbiter_env
    app, first_client = api
    _leave(first_client)
    with env.factory.begin() as session:
        event_id = _event(session, env)
    with TestClient(app, cookies=first_client.cookies) as second_client:
        results = _run_concurrently(
            lambda: _join(first_client, "tab-a"), lambda: _join(second_client, "tab-b"),
        )
    summaries = [row["return_summary"] for row in results if "return_summary" in row]
    assert len(summaries) == 1
    assert summaries[0]["state"] == "returned"
    assert [row["id"] for row in summaries[0]["events"]] == [event_id]
    with env.factory() as session:
        presence = session.get(CharacterPresence, env.character_id)
        assert {row["authority_epoch"] for row in results} == {presence.epoch}
        assert [row.reason for row in _history(session, env)] == ["join", "leave", "join"]
        participants = session.query(CharacterPresenceParticipant).filter_by(left_at=None)
        assert {row.client_instance_id for row in participants} == {"tab-a", "tab-b"}


def test_failed_commit_emits_no_summary_and_return_can_be_retried(arbiter_env, api):
    env = arbiter_env
    app, client = api
    left = _leave(client)
    with env.factory.begin() as session:
        event_id = _event(session, env)
    # An insert succeeds inside the transaction, but SQLite rejects the commit.
    with env.engine.begin() as connection:
        connection.exec_driver_sql("""
            CREATE TABLE commit_guard (
                character_id TEXT REFERENCES characters(id) DEFERRABLE INITIALLY DEFERRED
            )
        """)
        connection.exec_driver_sql("""
            CREATE TRIGGER reject_join_commit AFTER INSERT ON character_presence_events
            WHEN NEW.reason = 'join'
            BEGIN INSERT INTO commit_guard VALUES ('missing-character'); END
        """)
    with TestClient(app, cookies=client.cookies, raise_server_exceptions=False) as failing:
        response = failing.post("/presence/join", json={**_join_body(), "return_summary": True})
    assert response.status_code == 500, response.text
    assert "return_summary" not in response.text
    with closing(sqlite3.connect(env.settings.persistence.db_path)) as observer:
        assert observer.execute("SELECT COUNT(*) FROM commit_guard").fetchone() == (0,)
        assert observer.execute(
            "SELECT state, epoch FROM character_presence WHERE character_id = ?",
            (env.character_id,),
        ).fetchone() == ("ABSENT", left["epoch"])
    with env.factory() as session:
        presence = session.get(CharacterPresence, env.character_id)
        assert (presence.state, presence.epoch) == ("ABSENT", left["epoch"])
        assert [row.reason for row in _history(session, env)] == ["join", "leave"]
        assert session.query(CharacterPresenceParticipant).filter_by(left_at=None).count() == 0
        assert session.get(WorldEvent, event_id) is not None
    with env.engine.begin() as connection:
        connection.exec_driver_sql("DROP TRIGGER reject_join_commit")
    summary = _join(client)["return_summary"]
    assert summary["state"] == "returned"
    assert [row["id"] for row in summary["events"]] == [event_id]


def test_old_join_body_retains_shape_and_does_not_defer_summary(arbiter_env, api):
    env = arbiter_env
    _, client = api
    _leave(client)
    joined = _post(client, "join", _join_body())
    assert set(joined) == {
        "authority_epoch", "character_id", "world_id", "owner_id", "state", "epoch",
        "runtime_generation", "session_generation", "joined_game_timestamp", "event_cursor",
        "last_heartbeat_at", "expires_at", "updated_at", "participants",
    }
    assert joined["state"] == "PRESENT"
    assert joined["authority_epoch"] == joined["epoch"]
    assert "return_summary" not in _join(client)
    with env.factory() as session:
        assert [row.reason for row in _history(session, env)] == ["join", "leave", "join"]
        assert joined["runtime_generation"] == session.get(PresenceRuntimeState, 1).generation


def test_summary_opt_in_does_not_mount_join_when_flag_off(arbiter_env):
    env = arbiter_env
    settings = env.settings.model_copy(update={
        "world": env.settings.world.model_copy(update={"presence_authority_enabled": False}),
    })
    with _app_client(env, settings)[1] as client:
        response = client.post("/presence/join", json={**_join_body(), "return_summary": True})
    assert response.status_code == 404
    with env.factory() as session:
        assert session.get(CharacterPresence, env.character_id) is None
        assert _history(session, env) == []
