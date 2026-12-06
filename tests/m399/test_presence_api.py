"""#399 PR4 part A1 — presence actor routes + runtime generation singleton (RED).

Contract this module pins (expected production shape, flag-gated):

* With ``world.presence_authority_enabled`` OFF the presence routes are not
  mounted at all: ``POST /presence/join``, ``POST /presence/heartbeat``,
  ``POST /presence/leave`` and ``GET /presence/{cid}`` all return 404 for an
  authenticated owner (route absence, not an auth error).
* With the flag ON and a published runtime generation, an authenticated owner
  with NO prior presence row can ``POST /presence/join`` and gets 200 with an
  ``authority_epoch`` fencing token; a ``CharacterPresence`` PRESENT row exists
  at that epoch.
* Join is the entry point that CREATES the lease: it must not gate on
  ``arbiter.validate_authority`` (which fails closed with
  ``PRESENCE_UNAVAILABLE`` when there is no live PRESENT lease). The first join
  succeeds even though ``validate_authority`` would reject the same caller.
* After join, ``POST /presence/heartbeat`` and ``POST /presence/leave`` succeed
  with the issued epoch; a stale epoch is rejected with 409 ``PRESENCE_STALE``.
* Runtime generation is fail-closed: with the flag ON but no published
  singleton generation, join returns 503 ``PRESENCE_UNAVAILABLE``; after the
  ticker flock owner publishes a generation, join succeeds.
* The additive ``presence_runtime_state`` singleton table raises the schema
  table count 53 -> 54 (pinned in ``tests/db/test_bootstrap.py`` and
  ``tests/m186/test_partnership.py``).

These tests intentionally fail against the pre-PR4-A1 tree (no presence routes,
no ``presence_runtime_state`` table) and are expected RED until the production
gate lands. They reuse the ``arbiter_env`` fixture (real file-backed SQLite
WAL, deterministic clock, flag ON) and the shared auth helpers; nothing mocks
away authority behaviour.
"""

from __future__ import annotations

import pytest
from tests.helpers import auth_client
from tests.m399.test_arbiter import arbiter_env

from app.actions import arbiter
from app.api import ticker
from app.api.app import create_app
from app.db.models import CharacterPresence
from app.presence.lease import PRESENCE_STALE, PRESENCE_UNAVAILABLE, PresenceError

# Re-export the imported fixture so ruff treats it as a re-export (not an
# unused import / redefinition) — same pattern as test_command_receipts.py.
__all__ = ["arbiter_env"]

_CHARACTER = "owner-a"
_TAB = "tab-a"
_OWNER_GEN = "owner-gen"


def _join_body(character_id: str = _CHARACTER, tab: str = _TAB) -> dict:
    return {"character_id": character_id, "client_instance_id": tab}


def _hb_body(character_id: str = _CHARACTER, tab: str = _TAB, epoch: int = 1) -> dict:
    return {
        "character_id": character_id,
        "client_instance_id": tab,
        "authority_epoch": epoch,
    }


def _leave_body(character_id: str = _CHARACTER, tab: str = _TAB, epoch: int = 1) -> dict:
    return {
        "character_id": character_id,
        "client_instance_id": tab,
        "authority_epoch": epoch,
    }


def _publish_generation(env) -> str:
    """Flock-owner simulation: run the exact production publish path (B2).

    ``start_tick_driver`` calls this once the process owns the tick flock and
    the flag is on; invoking it directly is the controlled stand-in for the
    flock owner publishing a fresh durable runtime generation.
    """
    return ticker._publish_runtime_generation(env.settings, env.factory)


def _app_client(env, settings=None):
    settings = settings or env.settings
    app = create_app(settings, env.factory)
    return app, auth_client(app, settings, env.owner)


# ---------------------------------------------------------------------------
# 1. flag OFF: presence routes are not mounted
# ---------------------------------------------------------------------------

def test_flag_off_presence_routes_absent(arbiter_env):
    env = arbiter_env
    settings = env.settings.model_copy(update={
        "world": env.settings.world.model_copy(
            update={"presence_authority_enabled": False}
        ),
    })
    app, client = _app_client(env, settings)
    try:
        assert client.post("/presence/join", json=_join_body()).status_code == 404
        assert client.post("/presence/heartbeat", json=_hb_body()).status_code == 404
        assert client.post("/presence/leave", json=_leave_body()).status_code == 404
        assert client.get(f"/presence/{_CHARACTER}").status_code == 404
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 2. first join succeeds (flag ON, published generation)
# ---------------------------------------------------------------------------

def test_flag_on_first_join_succeeds_and_stamps_present_row(arbiter_env):
    env = arbiter_env
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        response = client.post("/presence/join", json=_join_body())
    finally:
        client.close()

    assert response.status_code == 200, response.text
    body = response.json()
    assert "authority_epoch" in body, body
    with env.factory() as session:
        presence = session.get(CharacterPresence, _CHARACTER)
    assert presence is not None, "first join must create the presence row"
    assert presence.state == "PRESENT"
    assert presence.epoch == body["authority_epoch"]


# ---------------------------------------------------------------------------
# 3. join does not require a pre-existing PRESENT lease
# ---------------------------------------------------------------------------

def test_flag_on_join_does_not_require_preexisting_lease(arbiter_env):
    env = arbiter_env
    # Prove the precondition is false: with no presence row, validate_authority
    # fails closed with PRESENCE_UNAVAILABLE. If the join route gated on this
    # check, the first join could never succeed.
    with env.factory() as session:
        with pytest.raises(PresenceError) as caught:
            arbiter.validate_authority(
                session,
                _CHARACTER,
                authority_epoch=1,
                session_generation=_OWNER_GEN,
                now_utc=env.clock.utc,
            )
    assert caught.value.code == PRESENCE_UNAVAILABLE

    # The first join must still succeed, proving the route does not gate on
    # validate_authority.
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        response = client.post("/presence/join", json=_join_body())
    finally:
        client.close()
    assert response.status_code == 200, response.text


# ---------------------------------------------------------------------------
# 4. heartbeat / leave with authority; stale epoch -> 409 PRESENCE_STALE
# ---------------------------------------------------------------------------

def test_flag_on_heartbeat_and_leave_with_authority(arbiter_env):
    env = arbiter_env
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        join_resp = client.post("/presence/join", json=_join_body())
        assert join_resp.status_code == 200, join_resp.text
        epoch = join_resp.json()["authority_epoch"]

        # Heartbeat with the issued epoch succeeds (lease still PRESENT).
        hb = client.post("/presence/heartbeat", json=_hb_body(epoch=epoch))
        assert hb.status_code == 200, hb.text

        # A stale epoch is rejected with 409 PRESENCE_STALE. The heartbeat does
        # not bump the epoch, so the lease is still PRESENT at the issued epoch
        # and the mismatch is a genuine stale-authority rejection.
        stale = client.post("/presence/heartbeat", json=_hb_body(epoch=epoch + 1))
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"] == PRESENCE_STALE

        # Leave with the issued epoch succeeds.
        lv = client.post("/presence/leave", json=_leave_body(epoch=epoch))
        assert lv.status_code == 200, lv.text
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 5. runtime generation fail-closed
# ---------------------------------------------------------------------------

def test_flag_on_join_fails_closed_without_published_generation(arbiter_env):
    env = arbiter_env
    app, client = _app_client(env)
    try:
        # No published singleton generation yet -> fail closed, no mutation.
        response = client.post("/presence/join", json=_join_body())
        assert response.status_code == 503, response.text
        assert response.json()["detail"] == PRESENCE_UNAVAILABLE
        with env.factory() as session:
            assert session.get(CharacterPresence, _CHARACTER) is None

        # After the flock owner publishes a generation, join succeeds.
        _publish_generation(env)
        response = client.post("/presence/join", json=_join_body())
        assert response.status_code == 200, response.text
        assert "authority_epoch" in response.json()
    finally:
        client.close()
