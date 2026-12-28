"""C2a: live ticks record expiry before allowing autonomous progress."""

from unittest.mock import Mock

import pytest
from tests.m399.test_journal_boundary import V2, G, _append_event
from tests.m399.test_presence_api import _join_body
from tests.m399.test_takeover_b4 import (
    _flag_off,
    _joined,
    _seed_task,
    _task,
    _tasks,
    _tick,
    _with_tick_interval,
    arbiter_env,
    tick_env,
)

from app.db.models import (
    Character,
    CharacterHealth,
    CharacterPresence,
    CharacterPresenceEvent,
    CharacterPresenceParticipant,
    WorldClock,
)
from app.presence import lease

__all__ = ["arbiter_env", "tick_env"]


def _set_clock(env, *, paused, scale=1.0):
    with env.factory() as session:
        clock = session.get(WorldClock, env.world_id)
        clock.game_timestamp = G
        clock.is_paused = paused
        clock.time_scale = scale
        tail = _append_event(session, env.world_id, G)
        session.commit()
    return tail


def _presence_at_tick(env):
    with env.factory() as session:
        state = session.get(CharacterPresence, env.character_id).state
        now = session.get(WorldClock, env.world_id).game_timestamp
        loss = session.query(CharacterPresenceEvent).filter_by(
            character_id=env.character_id, reason="expire",
        ).one_or_none()
    return state, now, loss


@pytest.mark.parametrize("flag", [True, False], ids=["on", "off"])
def test_paused_subminute_tick_commits_only_flag_on_expiry(tick_env, monkeypatch, flag):
    env = tick_env
    tail = _set_clock(env, paused=True, scale=0.25)
    with _joined(env):
        env.clock.advance(lease.LEASE_TTL_SEC)
        utc = Mock(wraps=env.clock.now_utc)
        monkeypatch.setattr(env.clock, "now_utc", utc)
        settings = env.settings if flag else _flag_off(env)
        # Administrative pause freezes simulation carry in both modes.
        assert _tick(env, settings=_with_tick_interval(settings)) == 0.0

    state, now, loss = _presence_at_tick(env)
    assert now == G
    if flag:
        assert state == "ABSENT"
        assert loss is not None
        assert (loss.from_state, loss.to_state, loss.game_timestamp) == ("PRESENT", "ABSENT", G)
        assert loss.event_cursor == V2 | tail
        utc.assert_called_once_with()
    else:
        assert state == "PRESENT"
        assert loss is None
        utc.assert_not_called()


def test_utc_crossing_does_not_allow_work_before_recorded_expiry(tick_env, monkeypatch):
    env = tick_env
    _set_clock(env, paused=False)
    task_id = _seed_task(env, task_type="SLEEP", status="planned", created_at=G - 10)
    with _joined(env):
        with env.factory() as session:
            expiry = session.get(CharacterPresence, env.character_id).expires_at
        # From the second wall-clock read onward the lease has expired. The
        # first tick must still see PRESENT in progression, just as at entry.
        samples = iter([expiry - 1])
        utc = Mock(side_effect=lambda: next(samples, expiry))
        monkeypatch.setattr(env.clock, "now_utc", utc)
        _tick(env)
        utc.assert_called_once_with()
        assert _presence_at_tick(env) == ("PRESENT", G + 1, None)
        assert [(row.id, row.status, row.started_at) for row in _tasks(env)] == [
            (task_id, "planned", None),
        ]

        utc.reset_mock()
        _tick(env)
        utc.assert_called_once_with()

    state, now, loss = _presence_at_tick(env)
    assert (state, now) == ("ABSENT", G + 2)
    assert loss is not None
    assert (loss.from_state, loss.to_state, loss.game_timestamp, loss.created_at) == (
        "PRESENT", "ABSENT", G + 1, expiry,
    )
    task = _task(env, task_id)
    assert task.status == "active"
    assert loss.game_timestamp <= task.started_at <= now


def test_death_revocation_uses_the_ticks_utc_instant(tick_env, monkeypatch):
    env = tick_env
    _set_clock(env, paused=False)
    with _joined(env):
        with env.factory() as session:
            session.get(CharacterHealth, env.character_id).health = 0.0
            session.commit()
        instant = env.clock.utc
        samples = iter([instant])
        utc = Mock(side_effect=lambda: next(samples, instant + 1))
        monkeypatch.setattr(env.clock, "now_utc", utc)
        _tick(env)

    with env.factory() as session:
        assert session.get(Character, env.character_id).alive is False
        loss = session.query(CharacterPresenceEvent).filter_by(
            character_id=env.character_id, reason="death",
        ).one()
        participant = session.query(CharacterPresenceParticipant).filter_by(
            character_id=env.character_id,
        ).one()
        assert (loss.from_state, loss.to_state) == ("PRESENT", "UNAVAILABLE")
        assert (loss.created_at, participant.left_at) == (instant, instant)
    utc.assert_called_once_with()


@pytest.mark.parametrize("flag", [True, False], ids=["on", "off"])
@pytest.mark.parametrize("paused", [True, False], ids=["paused", "subminute"])
def test_two_tabs_commit_participant_only_expiry(tick_env, flag, paused):
    env = tick_env
    _set_clock(env, paused=paused, scale=0.25)
    with _joined(env) as joined:
        env.clock.advance(1)
        response = joined.client.post("/presence/join", json=_join_body(tab="tab-b"))
        assert response.status_code == 200, response.text
        assert response.json()["authority_epoch"] == joined.epoch
        env.clock.advance(lease.LEASE_TTL_SEC - 1)
        instant = env.clock.utc
        with env.factory() as session:
            participants = session.query(CharacterPresenceParticipant).filter_by(
                character_id=env.character_id,
            ).order_by(CharacterPresenceParticipant.client_instance_id).all()
            first, second = participants
            assert first.expires_at <= instant < second.expires_at
            assert (first.left_at, second.left_at) == (None, None)

        settings = env.settings if flag else _flag_off(env)
        assert _tick(env, settings=_with_tick_interval(settings)) == (0 if paused else 0.25)

    state, now, loss = _presence_at_tick(env)
    assert (state, now, loss) == ("PRESENT", G, None)
    with env.factory() as session:
        assert session.get(CharacterPresence, env.character_id).epoch == joined.epoch
        left_at = {
            row.client_instance_id: row.left_at
            for row in session.query(CharacterPresenceParticipant).filter_by(
                character_id=env.character_id,
            )
        }
    assert left_at == {"tab-a": instant if flag else None, "tab-b": None}
