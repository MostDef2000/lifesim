"""C2b: only a verified loss bounds new autonomous work during catch-up."""

from contextlib import closing

import pytest
from tests.m399.test_arbiter import _join
from tests.m399.test_journal_boundary import V2, G, _append_event
from tests.m399.test_presence_api import _publish_generation
from tests.m399.test_revoke_hooks import _admin, _app_client
from tests.m399.test_takeover_b4 import (
    _flag_off,
    _joined,
    _seed_task,
    _task,
    _tick,
    _with_tick_interval,
    arbiter_env,
    tick_env,
)

from app.characters.health import process_deaths
from app.db.models import (
    Character,
    CharacterHealth,
    CharacterPresence,
    CharacterPresenceEvent,
    WorldClock,
)
from app.presence import lease

__all__ = ["arbiter_env", "tick_env"]


def _lose_presence_at_boundary(env, *, verified):
    joined = _join(env)
    with env.factory() as session:
        with lease.serialized(session):
            session.get(WorldClock, env.world_id).game_timestamp = G
            tail = _append_event(session, env.world_id, G)
            # Seed either historical encoding, independent of the current
            # writer, so the exact same rows can exercise the old reader.
            loss = lease.leave(
                session,
                character_id=env.character_id,
                owner_id=env.owner_id,
                session_generation=joined["session_generation"],
                client_instance_id="tab-a",
                runtime_generation=joined["runtime_generation"],
                game_timestamp=G,
                event_cursor=(V2 | tail) if verified else G // 10,
                clock=env.clock,
            )
        session.commit()
    assert loss["state"] == "ABSENT"


@pytest.mark.parametrize(("flag", "verified", "start"), [
    pytest.param(True, True, G, id="verified"),
    pytest.param(True, False, 400, id="legacy"),
    pytest.param(False, True, 400, id="flag-off"),
])
def test_catchup_chains_new_work_from_verified_loss_only(tick_env, flag, verified, start):
    env = tick_env
    _seed_task(env, task_type="WORK", status="completed", started_at=390,
               ends_at=400, completed_at=400)
    first_id = _seed_task(env, task_type="EAT", status="planned", created_at=400)
    next_id = _seed_task(env, task_type="SLEEP", status="planned", created_at=400)
    _lose_presence_at_boundary(env, verified=verified)

    settings = env.settings if flag else _flag_off(env)
    _tick(env, settings=_with_tick_interval(settings), carry=19)  # advance to 460

    first = _task(env, first_id)
    successor = _task(env, next_id)
    assert (first.status, first.started_at, successor.status, successor.started_at) == (
        "completed", start, "active", start + env.settings.actions.EAT.duration_minutes,
    )
    assert first.completed_at == successor.started_at


def test_catchup_preserves_active_work_that_spans_verified_loss(tick_env):
    env = tick_env
    active_id = _seed_task(env, task_type="EAT", status="active", started_at=435, ends_at=450)
    successor_id = _seed_task(env, task_type="SLEEP", status="planned", created_at=435)
    _lose_presence_at_boundary(env, verified=True)

    _tick(env, carry=4)  # 445: active work crosses G without restarting
    active = _task(env, active_id)
    assert (active.status, active.started_at, active.ends_at) == ("active", 435, 450)
    assert _task(env, successor_id).started_at is None

    _tick(env, carry=4)  # 450: it completes on its original schedule
    assert _task(env, active_id).completed_at == 450
    successor = _task(env, successor_id)
    assert (successor.status, successor.started_at) == ("active", 450)


@pytest.mark.parametrize("reason", ["logout", "disable", "runtime_invalidated"])
def test_catchup_clamps_to_verified_system_loss(tick_env, reason):
    env = tick_env
    _seed_task(env, task_type="WORK", status="completed", started_at=390,
               ends_at=400, completed_at=400)
    with _joined(env) as joined:
        with env.factory() as session:
            session.get(WorldClock, env.world_id).game_timestamp = G
            tail = _append_event(session, env.world_id, G)
            session.commit()

        if reason == "logout":
            response = joined.client.post("/auth/logout")
            assert response.status_code == 200, response.text
        elif reason == "disable":
            _, admin = _app_client(env, user=_admin(env))
            with closing(admin):
                response = admin.post(f"/admin/users/{env.owner_id}/disable")
                assert response.status_code == 200, response.text
        else:
            _publish_generation(env)

    with env.factory() as session:
        loss = session.query(CharacterPresenceEvent).filter_by(
            character_id=env.character_id, reason=reason,
        ).one()
    assert (loss.from_state, loss.to_state, loss.game_timestamp) == ("PRESENT", "ABSENT", G)

    # Disable cancels the existing queue; exercise fresh autonomous work
    # against the same historical chain end for all three loss writers.
    planned_id = _seed_task(env, task_type="SLEEP", status="planned", created_at=G)
    _tick(env, carry=4)

    task = _task(env, planned_id)
    assert (task.status, task.started_at) == ("active", G)
    assert loss.event_cursor == V2 | tail


def test_catchup_clamps_to_verified_death_only(tick_env):
    env = tick_env
    _seed_task(env, task_type="WORK", status="completed", started_at=390,
               ends_at=400, completed_at=400)
    _join(env)
    with env.factory() as session:
        with lease.serialized(session):
            session.get(WorldClock, env.world_id).game_timestamp = G
            tail = _append_event(session, env.world_id, G)
            session.get(CharacterHealth, env.character_id).health = 0.0
            process_deaths(session, env.world_id, G, env.settings)
        session.commit()

    with env.factory() as session:
        character = session.get(Character, env.character_id)
        presence = session.get(CharacterPresence, env.character_id)
        death = session.query(CharacterPresenceEvent).filter_by(
            character_id=env.character_id, reason="death",
        ).one()
        assert (character.alive, character.death_game_timestamp) == (False, G)
        assert (death.from_state, death.to_state, death.game_timestamp) == (
            "PRESENT", "UNAVAILABLE", G,
        )
        assert lease.decode_journal_cursor(death.event_cursor) == (True, tail)

        # Restore the fixture to alive/ABSENT so the tick can catch it up.
        character.alive = True
        character.death_game_timestamp = character.death_cause = None
        session.get(CharacterHealth, env.character_id).health = 100.0
        presence.state = "ABSENT"
        # Either newer row would shift the start past G if accepted as a loss.
        for offset, reason, cursor in ((1, "leave", V2 | tail), (2, "death", G // 10)):
            session.add(CharacterPresenceEvent(
                character_id=env.character_id, from_state="PRESENT", to_state="UNAVAILABLE",
                epoch=death.epoch + offset, game_timestamp=G + offset,
                event_cursor=cursor, reason=reason, created_at=env.clock.utc + offset,
            ))
        session.get(WorldClock, env.world_id).game_timestamp = G + 2
        session.commit()

    planned_id = _seed_task(env, task_type="SLEEP", status="planned", created_at=400)
    _tick(env, carry=4)

    task = _task(env, planned_id)
    assert (task.status, task.started_at) == ("active", G)
