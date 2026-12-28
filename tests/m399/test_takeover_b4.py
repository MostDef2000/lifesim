"""#399 PR4 A3b/B4 (C3/C5) — takeover rule and legacy mixed-queue RED acceptance.

Contract this module pins (flag-gated, real file-backed SQLite, real ticks):

Takeover (C3, spec §7 A01/A02/A04/A06/A09):
* With ``world.presence_authority_enabled`` ON and the owner PRESENT, the live
  tick starts no new AI work for that character: unstarted planned AI work is
  fenced (never activated) and no new AI decision task appears (A01/A06).
  Active AI work is preserved, not cancelled or preempted (A04): an active
  IDLE is not interrupted by an AI decision while the owner is present.
* Player work is not backdated (A09): a planned player task activated after
  join is dated at the current game clock, never at a pre-join chain end.
* After the last leave or a real-time lease expiry (TTL is real time,
  A02/A09) the AI resumes on the next unpaused tick. An administrative
  pause freezes simulation, not real-time expiry.

B4 legacy mixed queue (C5):
* With the flag ON a mixed queue keeps advancing legitimate ``planned`` work
  while legacy ``STARTED``/``queued`` rows stay UNCHANGED. They remain
  visible in the read model (``GET /characters/{cid}/tasks``) but are
  NON-ACTIONABLE: the tick never activates them, the AI prompt never selects
  them as ``current_task`` (``app/ai/prompts.py`` ``_goal_line``) and the read
  model marks them ``legacy`` so the UI can.
* The task row renderer in ``app.js`` renders that legacy marker.
* Flag OFF keeps the legacy behaviour: STARTED is still selected by the
  prompt and still exposed in the read model.

The read-model marker contract used here is
``{"legacy": <status in {"STARTED", "queued"}>}`` on every task dict.

These tests are expected RED until the A3b/B4 production gate lands.
"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.helpers import auth_client
from tests.m399.test_arbiter import arbiter_env

from app.actions import lifecycle
from app.actions.lifecycle import enqueue_task
from app.ai import prompts
from app.api import ticker
from app.api.app import create_app
from app.db.models import (
    Character,
    CharacterHealth,
    CharacterNeeds,
    CharacterPresenceEvent,
    CharacterTask,
    WorldClock,
)
from app.presence.lease import serialized

# Re-export the imported fixture so ruff treats it as a re-export (not an
# unused import) — same pattern as test_presence_api.py.
__all__ = ["arbiter_env"]

CHARACTER = "owner-a"
NPC = "npc-a"
TAB = "tab-a"
OWNER_GEN = "owner-gen"

ROOT = Path(__file__).resolve().parents[2]
APP_JS = ROOT / "backend" / "app" / "web" / "app.js"

# One real live tick at time_scale=1.0: due = 1.0 * (60 / 60) = 1 game minute.
TICK_INTERVAL_S = 60.0


# ---------------------------------------------------------------------------
# environment helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def tick_env(arbiter_env):
    """``arbiter_env`` made tick-ready: every alive character needs needs+health.

    The full engine tick (needs → character → health) reads one row per alive
    character for both tables; the arbiter fixture only seeds some of them.
    """
    env = arbiter_env
    with env.factory() as session:
        if session.get(CharacterNeeds, NPC) is None:
            session.add(CharacterNeeds(
                character_id=NPC,
                hunger=50.0, thirst=50.0, energy=50.0, hygiene=50.0,
                comfort=50.0, social=50.0, safety=50.0, entertainment=50.0,
                privacy=50.0, updated_at=0,
            ))
        if session.get(CharacterHealth, CHARACTER) is None:
            session.add(CharacterHealth(
                character_id=CHARACTER, health=100.0,
                body_temperature=36.6, stress=0.0,
            ))
        session.commit()
    return env


def _with_tick_interval(settings):
    return settings.model_copy(update={
        "world": settings.world.model_copy(
            update={"live_tick_interval_s": TICK_INTERVAL_S}
        ),
    })


def _flag_off(env):
    return env.settings.model_copy(update={
        "world": env.settings.world.model_copy(
            update={"presence_authority_enabled": False}
        ),
    })


def _join_body():
    return {"character_id": CHARACTER, "client_instance_id": TAB}


def _authority_body(epoch):
    return {
        "character_id": CHARACTER,
        "client_instance_id": TAB,
        "authority_epoch": epoch,
    }


@contextmanager
def _joined(env):
    """Publish a runtime generation, join through the real route, then close."""
    ticker._publish_runtime_generation(env.settings, env.factory)
    app = create_app(env.settings, env.factory)
    client = auth_client(app, env.settings, env.owner)
    try:
        response = client.post("/presence/join", json=_join_body())
        assert response.status_code == 200, response.text
        yield SimpleNamespace(
            client=client, epoch=response.json()["authority_epoch"],
        )
    finally:
        client.close()


def _tick(env, *, settings=None, carry=0.0):
    return ticker.step_world_live(
        env.factory, settings or _with_tick_interval(env.settings), carry,
    )


def _set_paused(env, paused=True):
    with env.factory() as session:
        session.get(WorldClock, env.world_id).is_paused = paused
        session.commit()


def _paused_tick(env):
    """Drive the real tick body directly with the world clock paused."""
    settings = _with_tick_interval(env.settings)
    with env.factory() as session:
        with serialized(session):
            ticker.step_world_live_in_session(session, settings, 0.0)
        session.commit()


def _seed_task(env, *, task_type, status, source="need", created_at=0,
               started_at=None, ends_at=None, completed_at=None):
    with env.factory() as session:
        task = CharacterTask(
            character_id=CHARACTER,
            priority=0,
            task_type=task_type,
            status=status,
            source=source,
            parameters=json.dumps({}),
            created_at=created_at,
            started_at=started_at,
            ends_at=ends_at,
            completed_at=completed_at,
        )
        session.add(task)
        session.commit()
        return task.id


def _seed_mixed_queue(env):
    """One legitimate planned task plus both legacy statuses."""
    return {
        "planned": _seed_task(
            env, task_type="EAT", status="planned", source="player",
        ),
        "started": _seed_task(
            env, task_type="SLEEP", status="STARTED", source="ai",
            started_at=0, ends_at=480,
        ),
        "queued": _seed_task(
            env, task_type="WORK", status="queued", source="goal",
        ),
    }


def _tasks(env, character_id=CHARACTER):
    with env.factory() as session:
        return (
            session.query(CharacterTask)
            .filter_by(character_id=character_id)
            .order_by(CharacterTask.id)
            .all()
        )


def _task(env, task_id):
    with env.factory() as session:
        return session.get(CharacterTask, task_id)


def _active_tasks(env, character_id=CHARACTER):
    return [row for row in _tasks(env, character_id) if row.status == "active"]


def _decision_prompt(env, settings):
    with env.factory() as session:
        return prompts.build_decision_prompt(
            session, env.world_id, CHARACTER, settings, "TICK", now=0,
        )


def _enqueue_player(env, epoch, *, key="player-eat", timestamp=1000):
    with env.factory() as session:
        character = session.get(Character, CHARACTER)
        task = enqueue_task(
            session, env.world_id, character, "EAT", "player", {},
            timestamp, env.settings,
            authority_epoch=epoch,
            session_generation=OWNER_GEN,
            idempotency_key=key,
            now_utc=env.clock.utc,
        )
        session.commit()
        return task.id


# ---------------------------------------------------------------------------
# C3 takeover: preserve active work, fence unstarted AI work
# ---------------------------------------------------------------------------

def test_flag_on_joined_player_preserves_active_ai_task(
    tick_env, monkeypatch
):
    env = tick_env
    idle_id = _seed_task(
        env, task_type="IDLE", status="active", source="need",
        started_at=0, ends_at=500,
    )
    monkeypatch.setattr(
        lifecycle, "choose_action", lambda *a, **k: ("EAT", {}, None)
    )

    with _joined(env):
        _tick(env)

    idle = _task(env, idle_id)
    assert idle.status == "active", (
        "the tick preempted/cancelled active AI work while the owner is PRESENT"
    )
    assert idle.ends_at == 500


def test_flag_on_joined_player_fences_unstarted_planned_ai_work(tick_env):
    env = tick_env
    planned_id = _seed_task(
        env, task_type="EAT", status="planned", source="ai", created_at=0,
    )

    with _joined(env):
        _tick(env)

    rows = _tasks(env)
    assert [row.id for row in rows] == [planned_id], (
        "the tick started new AI work while the owner is PRESENT"
    )
    assert rows[0].status != "active", (
        "unstarted planned AI work was activated under the player's presence"
    )
    assert rows[0].status != "STARTED"


# ---------------------------------------------------------------------------
# C3/A09: player work is not backdated
# ---------------------------------------------------------------------------

def test_flag_on_joined_player_work_is_not_backdated(tick_env):
    env = tick_env
    with env.factory() as session:
        session.add(CharacterTask(
            character_id=CHARACTER,
            priority=0,
            task_type="WORK",
            status="completed",
            source="need",
            parameters=json.dumps({}),
            created_at=0,
            started_at=0,
            ends_at=990,
            completed_at=990,
        ))
        session.get(WorldClock, env.world_id).game_timestamp = 1000
        session.commit()

    with _joined(env) as joined:
        task_id = _enqueue_player(env, joined.epoch)
        _tick(env)

    task = _task(env, task_id)
    assert task.status == "active", "player work did not advance while PRESENT"
    assert task.created_at >= 1000
    assert task.started_at >= 1000, (
        "player work was backdated to the pre-join chain end"
    )
    assert task.ends_at >= 1000 + 15, (
        "player work end was backdated to the pre-join chain end"
    )


# ---------------------------------------------------------------------------
# C3/A02/A09: AI resumes after leave/expiry once administrative pause clears
# ---------------------------------------------------------------------------

def test_flag_on_ai_after_last_leave_waits_for_resume(tick_env):
    env = tick_env
    with _joined(env) as joined:
        response = joined.client.post(
            "/presence/leave", json=_authority_body(joined.epoch),
        )
        assert response.status_code == 200, response.text

    _set_paused(env)
    _paused_tick(env)
    assert not _active_tasks(env)
    _set_paused(env, False)
    _tick(env)

    assert _active_tasks(env), (
        "AI did not resume on the first tick after the last leave"
    )


def test_flag_on_ai_after_real_time_expiry_waits_for_resume(tick_env):
    env = tick_env
    with _joined(env):
        # TTL is 45 s of REAL time; the game clock never moves here.
        env.clock.advance(46)
        _set_paused(env)
        _paused_tick(env)

    assert not _active_tasks(env)
    with env.factory() as session:
        assert session.query(CharacterPresenceEvent).filter_by(
            character_id=CHARACTER, reason="expire",
        ).count() == 1
    _set_paused(env, False)
    _tick(env)
    assert _active_tasks(env), (
        "AI did not resume after the lease expired in real time"
    )


# ---------------------------------------------------------------------------
# B4: legacy mixed queue is visible but non-actionable
# ---------------------------------------------------------------------------

def test_flag_on_mixed_queue_keeps_legacy_rows_unchanged_and_marked(tick_env):
    env = tick_env
    ids = _seed_mixed_queue(env)

    _tick(env)

    legit = _task(env, ids["planned"])
    started = _task(env, ids["started"])
    queued = _task(env, ids["queued"])
    assert legit.status == "active", "legitimate planned work did not advance"
    assert (
        started.status, started.started_at, started.ends_at, started.completed_at,
    ) == ("STARTED", 0, 480, None), "the tick mutated a legacy STARTED row"
    assert (
        queued.status, queued.started_at, queued.ends_at, queued.completed_at,
    ) == ("queued", None, None, None), "the tick mutated a legacy queued row"

    app = create_app(env.settings, env.factory)
    client = auth_client(app, env.settings, env.owner)
    try:
        response = client.get(f"/characters/{CHARACTER}/tasks")
    finally:
        client.close()
    assert response.status_code == 200, response.text
    body = response.json()
    rows = {
        row["id"]: row for row in body["planned"] + body["active"]
    }
    assert set(ids.values()) <= set(rows), (
        "legacy rows disappeared from the API read model"
    )
    assert rows[ids["started"]]["legacy"] is True
    assert rows[ids["queued"]]["legacy"] is True
    assert rows[ids["planned"]]["legacy"] is False


def test_flag_on_legacy_statuses_are_not_selected_by_the_ai_prompt(tick_env):
    env = tick_env
    _seed_task(
        env, task_type="SLEEP", status="STARTED", source="ai",
        started_at=0, ends_at=480,
    )
    _seed_task(env, task_type="WORK", status="queued", source="goal")

    bundle = _decision_prompt(env, _with_tick_interval(env.settings))

    assert "current_task: SLEEP" not in bundle["prompt"], (
        "the AI prompt selected a legacy STARTED row as the current task"
    )


def test_task_row_renders_the_legacy_marker():
    source = APP_JS.read_text(encoding="utf-8")
    match = re.search(
        r"function taskRow\(t\) \{(?P<body>.*?)\n\}", source, re.S,
    )
    assert match, "taskRow renderer not found in app.js"
    assert re.search(r"\.legacy\b", match.group("body")), (
        "the task row renderer does not mark legacy STARTED/queued rows"
    )


# ---------------------------------------------------------------------------
# Flag OFF: legacy behaviour control
# ---------------------------------------------------------------------------

def test_flag_off_keeps_legacy_behavior(tick_env):
    env = tick_env
    settings = _flag_off(env)
    ids = _seed_mixed_queue(env)

    _tick(env, settings=_with_tick_interval(settings))

    assert _task(env, ids["planned"]).status == "active"
    assert _task(env, ids["started"]).status == "STARTED"
    assert _task(env, ids["queued"]).status == "queued"

    bundle = _decision_prompt(env, settings)
    assert "current_task: SLEEP" in bundle["prompt"], (
        "flag OFF changed the legacy prompt selection"
    )

    app = create_app(settings, env.factory)
    client = auth_client(app, settings, env.owner)
    try:
        response = client.get(f"/characters/{CHARACTER}/tasks")
    finally:
        client.close()
    body = response.json()
    visible = {row["id"] for row in body["planned"] + body["active"]}
    assert {ids["started"], ids["queued"]} <= visible, (
        "flag OFF hid legacy rows from the read model"
    )
