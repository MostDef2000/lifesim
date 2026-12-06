"""#399 PR4 A2a — flag-ON command adapter for ``POST /actions`` (RED).

Contract this module pins (expected production shape, flag-gated):

* With ``world.presence_authority_enabled`` ON, ``POST /actions`` becomes the
  authoritative player-command adapter. A command must carry the caller's live
  fencing epoch (``expected_epoch``, the ``authority_epoch`` issued by
  ``POST /presence/join``) and a stable ``idempotency_key``. A command with a
  valid fence + key succeeds (201) and creates exactly one task that is stamped
  with a ``CharacterTaskAuthority`` fencing row and recorded in
  ``CharacterCommandReceipt``.
* A command whose ``expected_epoch`` is from a previous epoch (after a
  leave/rejoin bumped the lease) is rejected with 409 ``PRESENCE_STALE`` and
  writes no task.
* A command missing ``expected_epoch`` or missing ``idempotency_key`` is
  rejected with 409 and writes no task.
* A retried command with the same key + payload replays the recorded outcome:
  the same ``task_id``, exactly one task and one receipt.
* The same key with a different payload is rejected with 409
  ``COMMAND_CONFLICT`` and writes no second task.
* The legacy ``POST /characters/{cid}/control`` is removed under the flag: it
  returns 409 ``LEGACY_CONTROL_REMOVED`` without changing ``control_mode``,
  cancelling any task, or logging a ``CONTROL_CHANGED`` event. Flag OFF keeps
  the legacy control path byte-for-byte.
* Under the flag ON the legacy ``AUTONOMOUS`` mode-guard no longer blocks a
  joined player from enqueuing via ``/actions``; flag OFF still rejects
  ``AUTONOMOUS`` with 409.

These tests intentionally fail against the pre-A2a tree (the ``/actions``
route ignores ``expected_epoch``/``idempotency_key`` and raises
``PresenceError`` → 409; ``/control`` still mutates; ``AUTONOMOUS`` still
blocks) and are expected RED until the production gate lands. They reuse the
``arbiter_env`` fixture (real file-backed SQLite WAL, deterministic clock,
flag ON) and the shared auth helpers; nothing mocks away authority behaviour.
"""

from __future__ import annotations

import json

from tests.helpers import auth_client
from tests.m399.test_arbiter import arbiter_env

from app.api import ticker
from app.api.app import create_app
from app.db.models import (
    Character,
    CharacterCommandReceipt,
    CharacterTask,
    CharacterTaskAuthority,
    WorldEvent,
)
from app.presence.lease import COMMAND_CONFLICT, PRESENCE_STALE

# Re-export the imported fixture so ruff treats it as a re-export (not an
# unused import / redefinition) — same pattern as test_presence_api.py.
__all__ = ["arbiter_env"]

_TAB = "tab-a"
_LEGACY_CONTROL_REMOVED = "LEGACY_CONTROL_REMOVED"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _publish_generation(env) -> str:
    """Flock-owner simulation: run the exact production publish path (B2)."""
    return ticker._publish_runtime_generation(env.settings, env.factory)


def _app_client(env, settings=None):
    settings = settings or env.settings
    app = create_app(settings, env.factory)
    return app, auth_client(app, settings, env.owner)


def _flag_off_settings(env):
    return env.settings.model_copy(update={
        "world": env.settings.world.model_copy(
            update={"presence_authority_enabled": False}
        ),
    })


def _set_control_mode(env, mode: str) -> None:
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        character.control_mode = mode
        session.commit()


def _join(client, character_id: str, tab: str = _TAB) -> int:
    response = client.post("/presence/join", json={
        "character_id": character_id,
        "client_instance_id": tab,
    })
    assert response.status_code == 200, response.text
    return response.json()["authority_epoch"]


def _leave(client, character_id: str, epoch: int, tab: str = _TAB) -> None:
    response = client.post("/presence/leave", json={
        "character_id": character_id,
        "client_instance_id": tab,
        "authority_epoch": epoch,
    })
    assert response.status_code == 200, response.text


def _action_body(
    character_id: str,
    action_type: str = "SLEEP",
    params: dict | None = None,
    epoch: int | None = None,
    key: str | None = None,
) -> dict:
    body = {
        "character_id": character_id,
        "action_type": action_type,
        "params": params or {},
    }
    if epoch is not None:
        body["expected_epoch"] = epoch
    if key is not None:
        body["idempotency_key"] = key
    return body


def _task_rows(env, character_id: str | None = None):
    with env.factory() as session:
        return (
            session.query(CharacterTask)
            .filter_by(character_id=character_id or env.character_id)
            .order_by(CharacterTask.id)
            .all()
        )


def _authority_for(env, task_id: int):
    with env.factory() as session:
        return session.get(CharacterTaskAuthority, task_id)


def _receipts(env, character_id: str | None = None):
    with env.factory() as session:
        return (
            session.query(CharacterCommandReceipt)
            .filter_by(character_id=character_id or env.character_id)
            .all()
        )


def _events(env, event_type: str | None = None):
    with env.factory() as session:
        query = session.query(WorldEvent).filter_by(world_id=env.world_id)
        if event_type is not None:
            query = query.filter_by(event_type=event_type)
        return query.all()


def _seed_active_task(env, task_type: str = "WORK") -> int:
    """A non-player active task a legacy DIRECT switch would cancel."""
    with env.factory() as session:
        task = CharacterTask(
            character_id=env.character_id,
            priority=0,
            task_type=task_type,
            status="active",
            source="need",
            parameters=json.dumps({}),
            created_at=0,
            started_at=0,
            ends_at=500,
        )
        session.add(task)
        session.commit()
        return task.id


# ---------------------------------------------------------------------------
# 1. flag-ON enqueue with fence
# ---------------------------------------------------------------------------

def test_flag_on_enqueue_with_fence_succeeds_and_stamps(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        response = client.post("/actions", json=_action_body(
            env.character_id, epoch=epoch, key="cmd-1",
        ))
    finally:
        client.close()

    assert response.status_code == 201, response.text
    task_id = response.json()["task_id"]
    rows = _task_rows(env)
    assert [row.id for row in rows] == [task_id]
    assert rows[0].status == "planned"
    authority = _authority_for(env, task_id)
    assert authority is not None, "accepted task must carry a fencing row"
    assert authority.authority_epoch == epoch


# ---------------------------------------------------------------------------
# 2. stale epoch rejected
# ---------------------------------------------------------------------------

def test_flag_on_stale_epoch_rejected_without_mutation(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        first_epoch = _join(client, env.character_id)
        _leave(client, env.character_id, first_epoch)
        # Rejoin bumps the lease epoch, so first_epoch is now stale.
        _join(client, env.character_id)
        stale = client.post("/actions", json=_action_body(
            env.character_id, epoch=first_epoch, key="stale-cmd",
        ))
    finally:
        client.close()

    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"] == PRESENCE_STALE
    assert _task_rows(env) == []


# ---------------------------------------------------------------------------
# 3. missing fence / key rejected
# ---------------------------------------------------------------------------

def test_flag_on_missing_fence_rejected_without_mutation(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        _join(client, env.character_id)
        response = client.post("/actions", json=_action_body(
            env.character_id, key="no-fence",
        ))
    finally:
        client.close()

    assert response.status_code == 409, response.text
    assert _task_rows(env) == []


def test_flag_on_missing_key_rejected_without_mutation(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        response = client.post("/actions", json=_action_body(
            env.character_id, epoch=epoch,
        ))
    finally:
        client.close()

    assert response.status_code == 409, response.text
    assert _task_rows(env) == []


# ---------------------------------------------------------------------------
# 4. same-key replay
# ---------------------------------------------------------------------------

def test_flag_on_same_key_replay_returns_same_task(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        first = client.post("/actions", json=_action_body(
            env.character_id, epoch=epoch, key="replay-cmd",
        ))
        second = client.post("/actions", json=_action_body(
            env.character_id, epoch=epoch, key="replay-cmd",
        ))
    finally:
        client.close()

    assert first.status_code == 201, first.text
    assert second.status_code in (200, 201), second.text
    assert first.json()["task_id"] == second.json()["task_id"], (
        "same-key replay must return the recorded task_id"
    )
    assert len(_task_rows(env)) == 1
    assert len(_receipts(env)) == 1


# ---------------------------------------------------------------------------
# 5. changed payload conflict
# ---------------------------------------------------------------------------

def test_flag_on_same_key_changed_payload_conflicts(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        first = client.post("/actions", json=_action_body(
            env.character_id, epoch=epoch, key="clash-cmd",
            params={"object_id": 1},
        ))
        second = client.post("/actions", json=_action_body(
            env.character_id, epoch=epoch, key="clash-cmd",
            params={"object_id": 2},
        ))
    finally:
        client.close()

    assert first.status_code == 201, first.text
    assert second.status_code == 409, second.text
    assert second.json()["detail"] == COMMAND_CONFLICT
    assert len(_task_rows(env)) == 1


# ---------------------------------------------------------------------------
# 6. legacy control removed
# ---------------------------------------------------------------------------

def test_flag_on_legacy_control_removed(arbiter_env):
    env = arbiter_env
    # Seed a non-player active task so a legacy DIRECT switch would cancel it.
    _seed_active_task(env)
    app, client = _app_client(env)
    try:
        response = client.post(
            f"/characters/{env.character_id}/control", json={"mode": "DIRECT"}
        )
    finally:
        client.close()

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == _LEGACY_CONTROL_REMOVED
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        assert character.control_mode == "AUTONOMOUS", (
            "legacy control must not change control_mode under the flag"
        )
    assert all(row.status != "cancelled" for row in _task_rows(env)), (
        "legacy control must not cancel tasks under the flag"
    )
    assert _events(env, "CONTROL_CHANGED") == [], (
        "legacy control must not log a CONTROL_CHANGED event under the flag"
    )


def test_flag_off_legacy_control_still_works(arbiter_env):
    env = arbiter_env
    app, client = _app_client(env, _flag_off_settings(env))
    try:
        response = client.post(
            f"/characters/{env.character_id}/control", json={"mode": "DIRECT"}
        )
    finally:
        client.close()

    assert response.status_code == 200, response.text
    with env.factory() as session:
        character = session.get(Character, env.character_id)
        assert character.control_mode == "DIRECT"


# ---------------------------------------------------------------------------
# 7. AUTONOMOUS no longer blocks a joined player
# ---------------------------------------------------------------------------

def test_flag_on_autonomous_no_longer_blocks_joined_player(arbiter_env):
    env = arbiter_env
    # The fixture character is AUTONOMOUS; under the flag ON a joined player
    # must still be able to enqueue via /actions.
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        response = client.post("/actions", json=_action_body(
            env.character_id, epoch=epoch, key="auto-cmd",
        ))
    finally:
        client.close()

    assert response.status_code == 201, response.text
    assert len(_task_rows(env)) == 1


def test_flag_off_autonomous_still_rejects(arbiter_env):
    env = arbiter_env
    app, client = _app_client(env, _flag_off_settings(env))
    try:
        response = client.post("/actions", json=_action_body(
            env.character_id,
        ))
    finally:
        client.close()

    assert response.status_code == 409, response.text
    assert "AUTONOMOUS" in response.json()["detail"]
    assert _task_rows(env) == []
