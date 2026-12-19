"""C1: presence boundaries record a versioned, world-local journal position."""

from contextlib import closing

from tests.m399.test_arbiter import arbiter_env
from tests.m399.test_presence_api import _app_client, _join_body, _publish_generation

from app.db.models import (
    Character,
    CharacterPresenceEvent,
    Location,
    WorldClock,
    WorldEvent,
    bootstrap,
)
from app.presence import lease

__all__ = ["arbiter_env"]

V2 = 1 << 60
G = 440


def _append_event(session, world_id, game_timestamp):
    event = WorldEvent(
        world_id=world_id, game_timestamp=game_timestamp, event_type="TEST", payload="{}",
    )
    session.add(event)
    session.flush()
    return event.id


def _second_world(env):
    other = env.settings.model_copy(update={
        "world": env.settings.world.model_copy(update={"world_id": "other-world"}),
    })
    bootstrap(env.engine, other, seed=43)
    return other


def _move_second_owner(session, env, world_id):
    # Reuse the second character as an owned character in the other world.
    location = Location(
        world_id=world_id, type="island", name="Second island", capacity=100,
        access_level="public",
    )
    session.add(location)
    session.flush()
    character = session.get(Character, env.npc_id)
    character.world_id = world_id
    character.type = "player"
    character.user_id = env.owner_id
    character.location_id = character.home_location_id = location.id


def test_join_and_leave_use_each_worlds_same_minute_journal_tail(arbiter_env):
    env = arbiter_env
    other = _second_world(env)
    other_id = other.world.world_id
    with env.factory() as session:
        _move_second_owner(session, env, other_id)
        for world_id in (env.world_id, other_id):
            session.get(WorldClock, world_id).game_timestamp = G
        legacy = CharacterPresenceEvent(
            character_id=env.character_id, from_state="PRESENT", to_state="ABSENT",
            epoch=0, game_timestamp=430, event_cursor=43, reason="leave", created_at=900,
        )
        session.add(legacy)
        first_join = _append_event(session, env.world_id, G)
        second_join = _append_event(session, other_id, G)
        session.commit()
        legacy_id = legacy.id

    _publish_generation(env)
    _, first = _app_client(env)
    _, second = _app_client(env, other)
    clients = ((first, env.character_id), (second, env.npc_id))
    with closing(first), closing(second):
        joined = []
        for client, character_id in clients:
            response = client.post("/presence/join", json=_join_body(character_id))
            assert response.status_code == 200, response.text
            joined.append(response.json())

        with env.factory() as session:
            first_leave = _append_event(session, env.world_id, G)
            second_leave = _append_event(session, other_id, G)
            session.commit()

        for (client, character_id), body in zip(clients, joined, strict=True):
            response = client.post("/presence/leave", json={
                **_join_body(character_id), "authority_epoch": body["authority_epoch"],
            })
            assert response.status_code == 200, response.text
            assert response.json()["state"] == "ABSENT"

    assert first_join < second_join < first_leave < second_leave
    with env.factory() as session:
        rows = session.query(CharacterPresenceEvent).order_by(CharacterPresenceEvent.id).all()
    assert [(row.character_id, row.reason, row.game_timestamp) for row in rows] == [
        (env.character_id, "leave", 430),
        (env.character_id, "join", G),
        (env.npc_id, "join", G),
        (env.character_id, "leave", G),
        (env.npc_id, "leave", G),
    ]
    assert (rows[0].id, rows[0].event_cursor) == (legacy_id, 43)
    assert [row.event_cursor for row in rows[1:]] == [
        V2 | tail for tail in (first_join, second_join, first_leave, second_leave)
    ]
    assert [lease.decode_journal_cursor(row.event_cursor) for row in rows] == [
        (False, 43),
        (True, first_join), (True, second_join),
        (True, first_leave), (True, second_leave),
    ]
    assert [(body["joined_game_timestamp"], body["event_cursor"]) for body in joined] == [
        (G, V2 | first_join), (G, V2 | second_join),
    ]


def test_logout_uses_local_journal_tail_not_the_global_tail(arbiter_env):
    env = arbiter_env
    other = _second_world(env)
    _publish_generation(env)
    _, client = _app_client(env)
    with closing(client):
        joined = client.post("/presence/join", json=_join_body())
        assert joined.status_code == 200, joined.text
        with env.factory() as session:
            session.get(WorldClock, env.world_id).game_timestamp = G
            local = _append_event(session, env.world_id, G)
            foreign = _append_event(session, other.world.world_id, G)
            session.commit()
        response = client.post("/auth/logout")
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}

    assert foreign > local
    with env.factory() as session:
        loss = session.query(CharacterPresenceEvent).filter_by(
            character_id=env.character_id, reason="logout",
        ).one()
    assert (loss.from_state, loss.to_state, loss.game_timestamp) == ("PRESENT", "ABSENT", G)
    assert loss.event_cursor == V2 | local
    assert lease.decode_journal_cursor(loss.event_cursor) == (True, local)


def test_invalidate_runtime_stamps_each_worlds_cursor_unless_explicit(arbiter_env):
    env = arbiter_env
    other_id = _second_world(env).world.world_id
    worlds = {env.character_id: env.world_id, env.npc_id: other_id}
    with env.factory() as session:
        _move_second_owner(session, env, other_id)
        tails = {char_id: _append_event(session, world_id, G)
                 for char_id, world_id in worlds.items()}
        session.commit()
    assert tails[env.character_id] < tails[env.npc_id]

    explicit = V2 | (max(tails.values()) + 1)
    for generation, cursor in enumerate((None, explicit)):
        boundary = G + generation
        with env.factory() as session:
            with lease.serialized(session):
                for char_id, world_id in worlds.items():
                    lease.join(
                        session, world_id=world_id, character_id=char_id, owner_id=env.owner_id,
                        session_generation=env.owner.session_generation, client_instance_id="tab-a",
                        runtime_generation=f"runtime-{generation}", game_timestamp=boundary,
                        event_cursor=V2 | tails[char_id], clock=env.clock,
                    )
                lease.invalidate_runtime(
                    session, old_generation=f"runtime-{generation}",
                    new_generation=f"runtime-{generation + 1}", game_timestamp=boundary,
                    event_cursor=cursor, clock=env.clock,
                )
            session.commit()

        with env.factory() as session:
            rows = session.query(CharacterPresenceEvent).filter_by(
                reason="runtime_invalidated", game_timestamp=boundary,
            ).all()
        assert len(rows) == len(worlds)
        assert {row.character_id for row in rows} == worlds.keys()
        for row in rows:
            assert (row.from_state, row.to_state) == ("PRESENT", "ABSENT")
            if cursor is None:
                assert row.event_cursor is not None
                assert lease.decode_journal_cursor(row.event_cursor) == (
                    True, tails[row.character_id],
                )
            else:
                assert row.event_cursor == explicit
