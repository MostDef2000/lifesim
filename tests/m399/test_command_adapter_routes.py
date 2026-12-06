"""#399 PR4 A2b-1 — flag-ON command adapter for the actor routes (RED).

Contract this module pins (expected production shape, flag-gated):

* With ``world.presence_authority_enabled`` ON, ``POST /scene/act``,
  ``POST /travel/plan`` and ``POST /build`` become authoritative
  player-command adapters on the SAME fence+receipt contract as
  ``POST /actions`` (A2a): the command carries the caller's live fencing
  epoch (``expected_epoch``, the ``authority_epoch`` issued by
  ``POST /presence/join``) and a stable ``idempotency_key``. A command
  with a valid fence + key succeeds (201 for /scene/act and
  /travel/plan, 200 for /build) and creates exactly one task that is
  stamped with a ``CharacterTaskAuthority`` fencing row and recorded in
  ``CharacterCommandReceipt``.
* A command whose ``expected_epoch`` is from a previous epoch (after a
  leave/rejoin bumped the lease) is rejected with 409 ``PRESENCE_STALE``
  and writes no task.
* A retried command with the same key + payload replays the recorded
  outcome: the same ``task_id``, exactly one task and one receipt.
* The same key with a different payload is rejected with 409
  ``COMMAND_CONFLICT`` and writes no second task.
* Flag OFF keeps the legacy behaviour byte-for-byte on all three routes:
  no fence fields required, no authority row, no receipt.

These tests intentionally fail against the pre-A2b-1 tree:
``/scene/act`` and ``/travel/plan`` ignore ``expected_epoch``/
``idempotency_key`` and their player enqueue hits the arbiter gate
without authority (409 ``PRESENCE_UNAVAILABLE``); ``/build`` reads
``authority_epoch`` instead of ``expected_epoch`` and rejects the
command with 403 ``authority_required``. They are expected RED until
the production gate lands. They reuse the ``arbiter_env`` fixture (real
file-backed SQLite WAL, deterministic clock, flag ON) and the shared
auth helpers; nothing mocks away authority behaviour.
"""

from __future__ import annotations

from tests.helpers import auth_client
from tests.m399.test_arbiter import arbiter_env

from app.api import ticker
from app.api.app import create_app
from app.db.models import (
    Character,
    CharacterCommandReceipt,
    CharacterTask,
    CharacterTaskAuthority,
    Location,
    LocationLink,
)
from app.presence.lease import COMMAND_CONFLICT, PRESENCE_STALE

# Re-export the imported fixture so ruff treats it as a re-export (not an
# unused import / redefinition) — same pattern as test_command_adapter.py.
__all__ = ["arbiter_env"]

_TAB = "tab-a"
# "поспать" → SLEEP (validates in the fixture: energy 50 < 100, at home);
# "ничего не делать" → IDLE (direct enqueue, no validator) — a second
# valid action so the changed-payload conflict is about the key, not a
# validator rejection.
_SCENE_TEXT = "поспать"
_SCENE_TEXT_ALT = "ничего не делать"
_TRAVEL_TARGET = "Arbiter dock"
_TRAVEL_TARGET_ALT = "Arbiter wharf"
# Both blueprints exist in the default settings.construction.costs.
_BUILD_BLUEPRINT = "shed"
_BUILD_BLUEPRINT_ALT = "pier_extension"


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


def _seed_travel_target(env, loc_id: int, name: str) -> None:
    """A second location reachable from the fixture island (id=1) so
    /travel/plan can ground a real MOVE (exact display-name grounding)."""
    with env.factory() as session:
        session.add(Location(
            id=loc_id,
            world_id=env.world_id,
            type="pier",
            name=name,
            capacity=10,
            access_level="public",
        ))
        session.add(LocationLink(
            world_id=env.world_id,
            from_location_id=1,
            to_location_id=loc_id,
            travel_minutes=10,
        ))
        session.commit()


def _task_rows(env, character_id: str | None = None):
    with env.factory() as session:
        return (
            session.query(CharacterTask)
            .filter_by(character_id=character_id or env.character_id)
            .order_by(CharacterTask.id)
            .all()
        )


def _construct_rows(env):
    return [row for row in _task_rows(env) if row.task_type == "CONSTRUCT"]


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


def _receipts_for_key(env, key: str):
    return [r for r in _receipts(env) if r.idempotency_key == key]


def _seed_wearable(env, obj_type: str = "jacket", worn: bool = False) -> int:
    """Seed the character's OWN wearable (the only writer is toggle_wear)."""
    import json as _json

    from app.db.models import WorldObject

    with env.factory() as session:
        obj = WorldObject(
            world_id=env.world_id,
            object_type=obj_type,
            owner_character_id=env.character_id,
            location_id=1,
            quantity=1,
            object_metadata=_json.dumps({"worn": worn}),
        )
        session.add(obj)
        session.commit()
        return obj.id


def _worn_state(env, obj_id: int) -> bool:
    import json as _json

    from app.db.models import WorldObject

    with env.factory() as session:
        obj = session.get(WorldObject, obj_id)
        meta = _json.loads(obj.object_metadata or "{}")
        return bool(meta.get("worn"))


# ---------------------------------------------------------------------------
# POST /scene/act
# ---------------------------------------------------------------------------

def test_scene_act_flag_on_fence_and_key_succeeds_and_stamps(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        response = client.post("/scene/act", json={
            "text": _SCENE_TEXT,
            "expected_epoch": epoch,
            "idempotency_key": "scene-1",
        })
    finally:
        client.close()

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["task_type"] == "SLEEP"
    task_id = body["task_id"]
    rows = _task_rows(env)
    assert [row.id for row in rows] == [task_id]
    assert rows[0].status == "planned"
    authority = _authority_for(env, task_id)
    assert authority is not None, "accepted task must carry a fencing row"
    assert authority.authority_epoch == epoch


def test_scene_act_flag_on_stale_epoch_rejected_without_mutation(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        first_epoch = _join(client, env.character_id)
        _leave(client, env.character_id, first_epoch)
        # Rejoin bumps the lease epoch, so first_epoch is now stale.
        _join(client, env.character_id)
        stale = client.post("/scene/act", json={
            "text": _SCENE_TEXT,
            "expected_epoch": first_epoch,
            "idempotency_key": "scene-stale",
        })
    finally:
        client.close()

    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"] == PRESENCE_STALE
    assert _task_rows(env) == []


def test_scene_act_flag_on_same_key_replay_returns_same_task(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        first = client.post("/scene/act", json={
            "text": _SCENE_TEXT,
            "expected_epoch": epoch,
            "idempotency_key": "scene-replay",
        })
        second = client.post("/scene/act", json={
            "text": _SCENE_TEXT,
            "expected_epoch": epoch,
            "idempotency_key": "scene-replay",
        })
    finally:
        client.close()

    assert first.status_code == 201, first.text
    assert second.status_code in (200, 201), second.text
    assert first.json()["task_id"] == second.json()["task_id"], (
        "same-key replay must return the recorded task_id"
    )
    assert len(_task_rows(env)) == 1
    assert len(_receipts(env)) == 1


def test_scene_act_flag_on_same_key_changed_payload_conflicts(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        first = client.post("/scene/act", json={
            "text": _SCENE_TEXT,
            "expected_epoch": epoch,
            "idempotency_key": "scene-clash",
        })
        second = client.post("/scene/act", json={
            "text": _SCENE_TEXT_ALT,
            "expected_epoch": epoch,
            "idempotency_key": "scene-clash",
        })
    finally:
        client.close()

    assert first.status_code == 201, first.text
    assert second.status_code == 409, second.text
    assert second.json()["detail"] == COMMAND_CONFLICT
    assert len(_task_rows(env)) == 1


def test_scene_act_flag_off_legacy_behavior_unchanged(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    app, client = _app_client(env, _flag_off_settings(env))
    try:
        response = client.post("/scene/act", json={"text": _SCENE_TEXT})
    finally:
        client.close()

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["task_type"] == "SLEEP"
    rows = _task_rows(env)
    assert len(rows) == 1
    assert rows[0].status == "planned"
    assert _authority_for(env, rows[0].id) is None, (
        "legacy path must not stamp authority"
    )
    assert _receipts(env) == []


def test_scene_act_flag_on_same_key_wear_replay_toggles_once(arbiter_env):
    """#399 PR4 A2b-1 peer finding (RED): flag-ON /scene/act wear/take_off
    has NO receipt and commits inside the lock, so a same-key retry is not
    replayed — it re-runs the wear branch. The contract this test pins: a
    retried wear command with the same idempotency_key must leave the item
    in the SAME worn state (toggled exactly once) and record exactly ONE
    CharacterCommandReceipt for that key.

    On the pre-fix tree the wear branch returns task_id=None, so no receipt
    is written; the retry re-enters the wear branch and the item is toggled
    back (or the receipt count stays 0). Expected RED until the production
    gate records a receipt for the wear outcome and replays it.
    """
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    obj_id = _seed_wearable(env, "jacket", worn=False)
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        first = client.post("/scene/act", json={
            "text": "надеть куртку",
            "expected_epoch": epoch,
            "idempotency_key": "wear-once",
        })
        second = client.post("/scene/act", json={
            "text": "надеть куртку",
            "expected_epoch": epoch,
            "idempotency_key": "wear-once",
        })
    finally:
        client.close()

    assert first.status_code in (200, 201), first.text
    assert _worn_state(env, obj_id) is True, (
        "first wear must leave the item worn"
    )
    assert second.status_code in (200, 201), second.text
    assert _worn_state(env, obj_id) is True, (
        "same-key replay must not toggle the item back"
    )
    assert len(_receipts_for_key(env, "wear-once")) == 1, (
        "exactly one receipt for the wear command key"
    )


# ---------------------------------------------------------------------------
# POST /travel/plan
# ---------------------------------------------------------------------------

def test_travel_plan_flag_on_fence_and_key_succeeds_and_stamps(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    _seed_travel_target(env, 2, _TRAVEL_TARGET)
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        response = client.post("/travel/plan", json={
            "text": _TRAVEL_TARGET,
            "expected_epoch": epoch,
            "idempotency_key": "travel-1",
        })
    finally:
        client.close()

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_type"] == "MOVE"
    assert body["location_id"] == 2
    assert body["name"] == _TRAVEL_TARGET
    assert body["travel_minutes"] == 10
    task_id = body["task_id"]
    rows = _task_rows(env)
    assert [row.id for row in rows] == [task_id]
    assert rows[0].status == "planned"
    authority = _authority_for(env, task_id)
    assert authority is not None, "accepted task must carry a fencing row"
    assert authority.authority_epoch == epoch


def test_travel_plan_flag_on_stale_epoch_rejected_without_mutation(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    _seed_travel_target(env, 2, _TRAVEL_TARGET)
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        first_epoch = _join(client, env.character_id)
        _leave(client, env.character_id, first_epoch)
        # Rejoin bumps the lease epoch, so first_epoch is now stale.
        _join(client, env.character_id)
        stale = client.post("/travel/plan", json={
            "text": _TRAVEL_TARGET,
            "expected_epoch": first_epoch,
            "idempotency_key": "travel-stale",
        })
    finally:
        client.close()

    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"] == PRESENCE_STALE
    assert _task_rows(env) == []


def test_travel_plan_flag_on_same_key_replay_returns_same_task(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    _seed_travel_target(env, 2, _TRAVEL_TARGET)
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        first = client.post("/travel/plan", json={
            "text": _TRAVEL_TARGET,
            "expected_epoch": epoch,
            "idempotency_key": "travel-replay",
        })
        second = client.post("/travel/plan", json={
            "text": _TRAVEL_TARGET,
            "expected_epoch": epoch,
            "idempotency_key": "travel-replay",
        })
    finally:
        client.close()

    assert first.status_code == 201, first.text
    assert second.status_code in (200, 201), second.text
    assert first.json()["task_id"] == second.json()["task_id"], (
        "same-key replay must return the recorded task_id"
    )
    assert len(_task_rows(env)) == 1
    assert len(_receipts(env)) == 1


def test_travel_plan_flag_on_same_key_changed_payload_conflicts(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    _seed_travel_target(env, 2, _TRAVEL_TARGET)
    _seed_travel_target(env, 3, _TRAVEL_TARGET_ALT)
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        first = client.post("/travel/plan", json={
            "text": _TRAVEL_TARGET,
            "expected_epoch": epoch,
            "idempotency_key": "travel-clash",
        })
        second = client.post("/travel/plan", json={
            "text": _TRAVEL_TARGET_ALT,
            "expected_epoch": epoch,
            "idempotency_key": "travel-clash",
        })
    finally:
        client.close()

    assert first.status_code == 201, first.text
    assert second.status_code == 409, second.text
    assert second.json()["detail"] == COMMAND_CONFLICT
    assert len(_task_rows(env)) == 1


def test_travel_plan_flag_off_legacy_behavior_unchanged(arbiter_env):
    env = arbiter_env
    _set_control_mode(env, "GUIDED")
    _seed_travel_target(env, 2, _TRAVEL_TARGET)
    app, client = _app_client(env, _flag_off_settings(env))
    try:
        response = client.post("/travel/plan", json={"text": _TRAVEL_TARGET})
    finally:
        client.close()

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_type"] == "MOVE"
    assert body["location_id"] == 2
    rows = _task_rows(env)
    assert len(rows) == 1
    assert rows[0].status == "planned"
    assert _authority_for(env, rows[0].id) is None, (
        "legacy path must not stamp authority"
    )
    assert _receipts(env) == []


# ---------------------------------------------------------------------------
# POST /build
# ---------------------------------------------------------------------------

def test_build_flag_on_fence_and_key_succeeds_and_stamps(arbiter_env):
    env = arbiter_env
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        response = client.post("/build", json={
            "object_type": _BUILD_BLUEPRINT,
            "expected_epoch": epoch,
            "idempotency_key": "build-1",
        })
    finally:
        client.close()

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["object_type"] == _BUILD_BLUEPRINT
    task_id = body["task_id"]
    rows = _construct_rows(env)
    assert [row.id for row in rows] == [task_id]
    assert rows[0].status == "planned"
    authority = _authority_for(env, task_id)
    assert authority is not None, "accepted task must carry a fencing row"
    assert authority.authority_epoch == epoch


def test_build_flag_on_stale_epoch_rejected_without_mutation(arbiter_env):
    env = arbiter_env
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        first_epoch = _join(client, env.character_id)
        _leave(client, env.character_id, first_epoch)
        # Rejoin bumps the lease epoch, so first_epoch is now stale.
        _join(client, env.character_id)
        stale = client.post("/build", json={
            "object_type": _BUILD_BLUEPRINT,
            "expected_epoch": first_epoch,
            "idempotency_key": "build-stale",
        })
    finally:
        client.close()

    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"] == PRESENCE_STALE
    assert _construct_rows(env) == []


def test_build_flag_on_same_key_replay_returns_same_task(arbiter_env):
    env = arbiter_env
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        first = client.post("/build", json={
            "object_type": _BUILD_BLUEPRINT,
            "expected_epoch": epoch,
            "idempotency_key": "build-replay",
        })
        second = client.post("/build", json={
            "object_type": _BUILD_BLUEPRINT,
            "expected_epoch": epoch,
            "idempotency_key": "build-replay",
        })
    finally:
        client.close()

    assert first.status_code == 200, first.text
    assert second.status_code in (200, 201), second.text
    assert first.json()["task_id"] == second.json()["task_id"], (
        "same-key replay must return the recorded task_id"
    )
    assert len(_construct_rows(env)) == 1
    assert len(_receipts(env)) == 1


def test_build_flag_on_same_key_changed_payload_conflicts(arbiter_env):
    env = arbiter_env
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        first = client.post("/build", json={
            "object_type": _BUILD_BLUEPRINT,
            "expected_epoch": epoch,
            "idempotency_key": "build-clash",
        })
        second = client.post("/build", json={
            "object_type": _BUILD_BLUEPRINT_ALT,
            "expected_epoch": epoch,
            "idempotency_key": "build-clash",
        })
    finally:
        client.close()

    assert first.status_code == 200, first.text
    assert second.status_code == 409, second.text
    assert second.json()["detail"] == COMMAND_CONFLICT
    assert len(_construct_rows(env)) == 1


def test_build_flag_off_legacy_behavior_unchanged(arbiter_env):
    env = arbiter_env
    app, client = _app_client(env, _flag_off_settings(env))
    try:
        response = client.post("/build", json={"object_type": _BUILD_BLUEPRINT})
    finally:
        client.close()

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["object_type"] == _BUILD_BLUEPRINT
    rows = _construct_rows(env)
    assert len(rows) == 1
    assert rows[0].status == "planned"
    assert _authority_for(env, rows[0].id) is None, (
        "legacy path must not stamp authority"
    )
    assert _receipts(env) == []
