"""#399 PR4 A3a (RED) — admin disable and death must revoke presence leases.

Contract this module pins (expected production shape, flag-gated):

* Admin disable, flag ON: ``POST /admin/users/{user_id}/disable`` rotates the
  target user's ``session_generation`` and revokes that user's lease in the
  same transaction.  A token signed before the disable cannot authenticate
  after the account is re-enabled because its ``gen`` claim is stale.
* A stale-generation admin token can never disable anybody: the request is
  rejected (401 by ``current_user`` or 409 by an in-route authority check)
  and nothing mutates.
* Death, flag ON: when a character dies through the engine's real health path
  the lease is revoked inside the caller's transaction (no inner commit), and
  the death of an NPC that never joined creates no presence row.
* Flag OFF keeps the legacy behaviour for both paths: no rotation, no revoke.

These tests intentionally fail against the pre-A3a tree (no disable/death
revoke hooks) and are expected RED until the production hooks land.  There are
no skips or xfails.

Note on the death oracle: ``handle_death``/``process_deaths`` do not receive
``Settings``, so a direct call cannot observe the feature flag.  The engine's
only production entry point (``simulation/engine.py`` -> ``apply_health_decay``)
does receive it and invokes both functions; the test drives that real path
instead of calling a private helper with a fabricated flag.
"""

from __future__ import annotations

from contextlib import contextmanager

from sqlalchemy import event
from tests.helpers import auth_client, make_user
from tests.m399.test_arbiter import arbiter_env

from app.api import ticker
from app.api.app import create_app
from app.characters.health import apply_health_decay
from app.db.models import (
    Character,
    CharacterHealth,
    CharacterNeeds,
    CharacterPresence,
    CharacterPresenceEvent,
    CharacterPresenceParticipant,
    User,
)
from app.presence.lease import join, serialized

__all__ = ["arbiter_env"]

_CHARACTER = "owner-a"
_NPC = "npc-a"
_TAB = "tab-a"


def _settings(env, *, flag: bool):
    return env.settings.model_copy(update={
        "world": env.settings.world.model_copy(update={
            "presence_authority_enabled": flag,
            "live_tick_enabled": False,
        }),
    })


def _publish(env) -> str:
    """Flock-owner stand-in: publish a durable runtime generation."""
    return ticker._publish_runtime_generation(env.settings, env.factory)


def _admin(env) -> User:
    with env.factory() as session:
        admin = make_user(
            session,
            "revoke-admin",
            "revoke-admin@example.test",
            role="admin",
            session_generation="admin-gen",
        )
    return admin


def _app_client(env, settings=None, user=None):
    settings = settings or env.settings
    app = create_app(settings, env.factory)
    return app, auth_client(app, settings, user or env.owner)


def _join_route(client, *, character_id: str = _CHARACTER, tab: str = _TAB) -> dict:
    response = client.post(
        "/presence/join",
        json={"character_id": character_id, "client_instance_id": tab},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _seed_lease(
    env, *, character_id: str = _CHARACTER, owner: User | None = None,
    generation: str | None = None, tab: str = _TAB,
):
    """Direct join for flag-OFF tests where the presence routes are absent."""
    owner = owner or env.owner
    generation = generation or owner.session_generation
    with env.factory() as session:
        with serialized(session):
            state = join(
                session,
                world_id=env.settings.world.world_id,
                character_id=character_id,
                owner_id=owner.id,
                session_generation=generation,
                client_instance_id=tab,
                runtime_generation="runtime-seed",
                game_timestamp=100,
                event_cursor=10,
                clock=env.clock,
            )
        session.commit()
    return state


def _snapshot(env, character_id: str) -> dict | None:
    with env.factory() as session:
        presence = session.get(CharacterPresence, character_id)
        if presence is None:
            return None
        participants = (
            session.query(CharacterPresenceParticipant)
            .filter_by(character_id=character_id)
            .order_by(CharacterPresenceParticipant.id)
            .all()
        )
        events = (
            session.query(CharacterPresenceEvent)
            .filter_by(character_id=character_id)
            .order_by(CharacterPresenceEvent.id)
            .all()
        )
        return {
            "state": presence.state,
            "epoch": presence.epoch,
            "session_generation": presence.session_generation,
            "runtime_generation": presence.runtime_generation,
            "expires_at": presence.expires_at,
            "last_heartbeat_at": presence.last_heartbeat_at,
            "participants": [
                (p.client_instance_id, p.left_at) for p in participants
            ],
            "events": [(e.from_state, e.to_state, e.reason) for e in events],
        }


def _assert_revoked(env, character_id: str, before: dict) -> None:
    after = _snapshot(env, character_id)
    assert after is not None, f"{character_id} lost its presence row"
    assert after["state"] != "PRESENT", (
        f"{character_id} is still PRESENT after revocation: {after['state']}"
    )
    assert after["session_generation"] is None, "lease session generation not cleared"
    assert after["expires_at"] is None, "lease expiry not cleared"
    assert after["last_heartbeat_at"] is None, "lease heartbeat not cleared"
    assert after["epoch"] > before["epoch"], "revocation did not bump the epoch"
    assert after["participants"], "join must have created a participant"
    assert all(left_at is not None for _, left_at in after["participants"]), (
        "revocation left a participant attached"
    )
    assert after["events"][-1][0] == "PRESENT", after["events"]
    assert after["events"][-1][1] == after["state"], after["events"]


def _generation(env, user_id: int) -> str:
    with env.factory() as session:
        return session.get(User, user_id).session_generation


@contextmanager
def _commit_counter(engine):
    commits = []

    def on_commit(conn):
        commits.append(conn)

    event.listen(engine, "commit", on_commit)
    try:
        yield commits
    finally:
        event.remove(engine, "commit", on_commit)


@contextmanager
def _sql_statements(engine):
    """Record every statement the engine executes, in order."""
    statements: list[str] = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.split()))

    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)


def _assert_write_lock_precedes_first_read(statements: list[str]) -> None:
    """Same oracle as test_transaction_boundary: BEGIN IMMEDIATE < first read."""
    normalized = [statement.upper() for statement in statements]
    assert "BEGIN IMMEDIATE" in normalized, (
        f"flag-ON live tick never took the write lock: {normalized[:8]}"
    )
    begin = normalized.index("BEGIN IMMEDIATE")
    first_read = next(
        index
        for index, statement in enumerate(normalized)
        if statement.startswith(("SELECT", "WITH"))
    )
    assert begin < first_read, (
        "the live tick must take BEGIN IMMEDIATE before its first read"
    )


def _live_tick_settings(env, *, flag: bool):
    """One whole game-minute per beat so the tick reaches a real read."""
    return env.settings.model_copy(update={
        "world": env.settings.world.model_copy(update={
            "presence_authority_enabled": flag,
            "live_tick_enabled": False,
            "live_tick_interval_s": 60.0,
        }),
    })


def _seed_tick_rows(env) -> None:
    """Minimal rows every alive character needs for one real engine minute."""
    with env.factory() as session:
        for character_id in (_CHARACTER, _NPC):
            if session.get(CharacterNeeds, character_id) is None:
                session.add(CharacterNeeds(
                    character_id=character_id,
                    hunger=50.0, thirst=50.0, energy=50.0, hygiene=50.0,
                    comfort=50.0, social=50.0, safety=50.0,
                    entertainment=50.0, privacy=50.0, updated_at=0,
                ))
            if session.get(CharacterHealth, character_id) is None:
                session.add(CharacterHealth(
                    character_id=character_id,
                    health=100.0,
                    body_temperature=36.6,
                    stress=0.0,
                ))
        session.commit()


# ---------------------------------------------------------------------------
# 1. admin disable revokes the target lease and rotates its generation
# ---------------------------------------------------------------------------

def test_flag_on_admin_disable_revokes_lease_and_rotates_generation(arbiter_env):
    env = arbiter_env
    _publish(env)
    admin = _admin(env)
    app, target_client = _app_client(env)
    admin_client = auth_client(app, env.settings, admin)
    try:
        _join_route(target_client)
        before = _snapshot(env, _CHARACTER)
        assert before["state"] == "PRESENT"
        generation_before = _generation(env, env.owner_id)

        response = admin_client.post(f"/admin/users/{env.owner_id}/disable")

        assert response.status_code == 200, response.text
        assert _generation(env, env.owner_id) != generation_before, (
            "admin disable did not rotate the target's session generation"
        )
        _assert_revoked(env, _CHARACTER, before)

        reenable = admin_client.post(f"/admin/users/{env.owner_id}/enable")
        assert reenable.status_code == 200, reenable.text
        stale = target_client.get("/auth/me")
        assert stale.status_code == 401, (
            "a token signed before the disable still authenticates after re-enable"
        )
    finally:
        admin_client.close()
        target_client.close()


# ---------------------------------------------------------------------------
# 2. a stale admin token changes nothing
# ---------------------------------------------------------------------------

def test_flag_on_admin_disable_with_stale_admin_token_changes_nothing(arbiter_env):
    env = arbiter_env
    _publish(env)
    admin = _admin(env)
    app, target_client = _app_client(env)
    try:
        _join_route(target_client)
        # The admin object keeps the old generation while the live row moves
        # on: the signed cookie is signature-valid but carries a stale gen.
        with env.factory() as session:
            session.get(User, admin.id).session_generation = "admin-gen-rotated"
            session.commit()
        before = _snapshot(env, _CHARACTER)
        generation_before = _generation(env, env.owner_id)
        stale_admin = auth_client(app, env.settings, admin)
        try:
            response = stale_admin.post(f"/admin/users/{env.owner_id}/disable")
        finally:
            stale_admin.close()

        assert response.status_code in (401, 409), response.text
        with env.factory() as session:
            assert session.get(User, env.owner_id).disabled is False
        assert _generation(env, env.owner_id) == generation_before
        assert _snapshot(env, _CHARACTER) == before
    finally:
        target_client.close()


# ---------------------------------------------------------------------------
# 3. death revokes, without an inner commit and without NPC rows
# ---------------------------------------------------------------------------

def test_flag_on_death_revokes_lease_without_inner_commit_and_no_npc_row(
    arbiter_env,
):
    env = arbiter_env
    _publish(env)
    app, client = _app_client(env)
    try:
        _join_route(client)
    finally:
        client.close()
    before = _snapshot(env, _CHARACTER)
    assert before["state"] == "PRESENT"

    with env.factory() as session:
        # owner-a dies of critical needs: 1.0 health - 0.01/min * 100 min = 0.
        session.get(CharacterNeeds, _CHARACTER).hunger = 0.0
        session.add(CharacterHealth(
            character_id=_CHARACTER,
            health=1.0,
            body_temperature=36.6,
            stress=0.0,
        ))
        session.add(CharacterNeeds(
            character_id=_NPC,
            hunger=50.0, thirst=50.0, energy=50.0, hygiene=50.0, comfort=50.0,
            social=50.0, safety=50.0, entertainment=50.0, privacy=50.0,
            updated_at=0,
        ))
        session.get(CharacterHealth, _NPC).health = 0.0
        session.commit()

        with _commit_counter(env.engine) as commits:
            apply_health_decay(session, env.world_id, 100, 100, env.settings)
        assert commits == [], "death path committed inside the caller's transaction"
        session.commit()

    with env.factory() as session:
        assert session.get(Character, _CHARACTER).alive is False
        assert session.get(Character, _NPC).alive is False
    _assert_revoked(env, _CHARACTER, before)
    with env.factory() as session:
        assert session.get(CharacterPresence, _NPC) is None, (
            "NPC death created a presence row"
        )


# ---------------------------------------------------------------------------
# 4. flag OFF keeps the legacy behaviour (controls)
# ---------------------------------------------------------------------------

def test_flag_off_admin_disable_keeps_legacy_behavior(arbiter_env):
    env = arbiter_env
    settings = _settings(env, flag=False)
    _seed_lease(env)
    admin = _admin(env)
    app = create_app(settings, env.factory)
    admin_client = auth_client(app, settings, admin)
    try:
        before = _snapshot(env, _CHARACTER)
        generation_before = _generation(env, env.owner_id)
        response = admin_client.post(f"/admin/users/{env.owner_id}/disable")
    finally:
        admin_client.close()

    assert response.status_code == 200, response.text
    with env.factory() as session:
        assert session.get(User, env.owner_id).disabled is True
    assert _generation(env, env.owner_id) == generation_before
    assert _snapshot(env, _CHARACTER) == before


def test_flag_off_death_keeps_legacy_behavior(arbiter_env):
    env = arbiter_env
    settings = _settings(env, flag=False)
    _seed_lease(env)
    before = _snapshot(env, _CHARACTER)

    with env.factory() as session:
        session.get(CharacterNeeds, _CHARACTER).hunger = 0.0
        session.add(CharacterHealth(
            character_id=_CHARACTER,
            health=1.0,
            body_temperature=36.6,
            stress=0.0,
        ))
        session.add(CharacterNeeds(
            character_id=_NPC,
            hunger=50.0, thirst=50.0, energy=50.0, hygiene=50.0, comfort=50.0,
            social=50.0, safety=50.0, entertainment=50.0, privacy=50.0,
            updated_at=0,
        ))
        session.commit()
        apply_health_decay(session, env.world_id, 100, 100, settings)
        session.commit()

    with env.factory() as session:
        assert session.get(Character, _CHARACTER).alive is False
    assert _snapshot(env, _CHARACTER) == before


# ---------------------------------------------------------------------------
# 5. the production live tick serializes before its first read (flag ON)
# ---------------------------------------------------------------------------

def test_flag_on_live_tick_serializes_before_first_read(arbiter_env):
    env = arbiter_env
    _publish(env)  # durable runtime generation, outside the observed window
    _seed_tick_rows(env)
    settings = _live_tick_settings(env, flag=True)

    with _sql_statements(env.engine) as statements:
        ticker.step_world_live(env.factory, settings, 0.0)

    _assert_write_lock_precedes_first_read(statements)


def test_flag_off_live_tick_takes_no_write_lock(arbiter_env):
    env = arbiter_env
    _seed_tick_rows(env)
    settings = _live_tick_settings(env, flag=False)

    with _sql_statements(env.engine) as statements:
        ticker.step_world_live(env.factory, settings, 0.0)

    normalized = [statement.upper() for statement in statements]
    assert not any(
        statement.startswith("BEGIN IMMEDIATE") for statement in normalized
    ), "flag OFF must keep the legacy plain transaction"
    assert any(
        statement.startswith(("SELECT", "WITH")) for statement in normalized
    ), "the legacy tick must still read the clock"
