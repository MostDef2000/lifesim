"""#399 PR2 — observable lease/authority acceptance on real SQLite files."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.db.models import (
    Character,
    CharacterPresence,
    CharacterPresenceEvent,
    CharacterPresenceParticipant,
    Location,
    User,
    WorldClock,
    WorldEvent,
    bootstrap,
    create_engine_factory,
)
from app.presence.lease import (
    CLOCK_UNAVAILABLE,
    LEASE_TTL_SEC,
    PRESENCE_EXPIRED,
    PRESENCE_STALE,
    PRESENCE_UNAVAILABLE,
    SESSION_NOT_FRESH,
    STATE_ABSENT,
    STATE_NPC,
    STATE_PRESENT,
    STATE_UNAVAILABLE,
    PresenceError,
    expire,
    get_state,
    heartbeat,
    invalidate_runtime,
    join,
    leave,
    revoke,
    serialized,
)

_PRESENCE_FIELDS = (
    "character_id", "world_id", "owner_id", "state", "epoch",
    "runtime_generation", "session_generation", "joined_game_timestamp",
    "event_cursor", "last_heartbeat_at", "expires_at", "updated_at",
)
_PARTICIPANT_FIELDS = (
    "id", "character_id", "client_instance_id", "session_generation",
    "joined_at", "last_heartbeat_at", "expires_at", "left_at",
)
_EVENT_FIELDS = (
    "id", "character_id", "from_state", "to_state", "epoch",
    "runtime_generation", "game_timestamp", "event_cursor", "reason", "created_at",
)


class FakeClock:
    """Deterministic UTC/monotonic source; regression fails closed like SystemClock."""

    def __init__(self, utc: float = 1000.0, monotonic: float = 500.0):
        self.utc = float(utc)
        self.monotonic = float(monotonic)
        self._last_monotonic: float | None = None

    def now_utc(self) -> float:
        return self.utc

    def monotonic_now(self) -> float:
        if self._last_monotonic is not None and self.monotonic < self._last_monotonic:
            raise PresenceError(CLOCK_UNAVAILABLE, 503, "monotonic clock moved backwards")
        self._last_monotonic = self.monotonic
        return self.monotonic

    def advance(self, seconds: float) -> None:
        self.utc += seconds
        self.monotonic += seconds


@pytest.fixture
def lease_env(tmp_path, default_settings):
    settings = default_settings.model_copy(update={
        "persistence": default_settings.persistence.model_copy(
            update={"db_path": str(tmp_path / "lease.db")},
        ),
    })
    engine = create_engine_factory(settings)
    try:
        bootstrap(engine, settings, seed=42)
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        with factory() as session:
            session.add(Location(
                id=1, world_id=settings.world.world_id, type="island", name="Test island",
                capacity=100, access_level="public",
            ))
            owner = User(
                username="lease-owner", email="lease-owner@example.test",
                created_at=0, session_generation="genA",
            )
            other = User(
                username="lease-other", email="lease-other@example.test",
                created_at=0, session_generation="genB",
            )
            session.add_all([owner, other])
            session.flush()
            common = {
                "world_id": settings.world.world_id,
                "birth_date": "1990-01-01", "age": 30, "sex": "M",
                "location_id": 1, "home_location_id": 1,
                "created_at": 0, "updated_at": 0,
            }
            session.add_all([
                Character(
                    id="player", type="player", first_name="Player", last_name="One",
                    alive=True, user_id=owner.id, **common,
                ),
                Character(
                    id="player2", type="player", first_name="Player", last_name="Two",
                    alive=True, user_id=other.id, **common,
                ),
                Character(
                    id="npc", type="npc", first_name="NPC", last_name="One",
                    alive=True, user_id=None, **common,
                ),
                Character(
                    id="dead", type="player", first_name="Dead", last_name="One",
                    alive=False, user_id=owner.id, **common,
                ),
            ])
            session.commit()
        yield SimpleNamespace(
            settings=settings, engine=engine, factory=factory,
            world_id=settings.world.world_id, owner_id=owner.id, other_owner_id=other.id,
            character_id="player", second_character_id="player2", npc_id="npc",
            dead_character_id="dead",
        )
    finally:
        engine.dispose()


def _join(env, clock: FakeClock | None = None, **overrides):
    params = {
        "world_id": env.world_id,
        "character_id": env.character_id,
        "owner_id": env.owner_id,
        "session_generation": "genA",
        "client_instance_id": "tab-a",
        "runtime_generation": "runtime-1",
        "game_timestamp": 100,
        "event_cursor": 10,
    }
    params.update(overrides)
    with env.factory() as session:
        with serialized(session):
            state = join(session, clock=clock or FakeClock(), **params)
        session.commit()
    return state


def _snapshot(factory, character_id: str):
    with factory() as session:
        row = session.get(CharacterPresence, character_id)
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
            "presence": None if row is None else tuple(
                getattr(row, field) for field in _PRESENCE_FIELDS
            ),
            "participants": [tuple(getattr(row, field) for field in _PARTICIPANT_FIELDS)
                             for row in participants],
            "events": [tuple(getattr(row, field) for field in _EVENT_FIELDS) for row in events],
        }


def _events(factory, character_id: str):
    with factory() as session:
        rows = (
            session.query(CharacterPresenceEvent)
            .filter_by(character_id=character_id)
            .order_by(CharacterPresenceEvent.id)
            .all()
        )
        return [
            (row.from_state, row.to_state, row.epoch, row.game_timestamp,
             row.event_cursor, row.reason, row.runtime_generation)
            for row in rows
        ]


def _counts(session, character_id: str):
    return (
        session.query(CharacterPresence).filter_by(character_id=character_id).count(),
        session.query(CharacterPresenceParticipant)
        .filter_by(character_id=character_id).count(),
        session.query(CharacterPresenceEvent).filter_by(character_id=character_id).count(),
    )


def test_serialized_rejects_nonfresh_session(lease_env):
    with lease_env.factory() as session:
        session.execute(text("SELECT 1"))
        with pytest.raises(PresenceError) as caught:
            with serialized(session):
                pytest.fail("a non-fresh session entered serialized()")
        assert caught.value.code == SESSION_NOT_FRESH


def test_serialized_rejects_nested_use_and_releases_lock(lease_env):
    with lease_env.factory() as session:
        with pytest.raises(PresenceError) as caught:
            with serialized(session):
                with serialized(session):
                    pytest.fail("nested serialized() was accepted")
        assert caught.value.code == SESSION_NOT_FRESH
        assert not session.in_transaction()

    with lease_env.factory() as locker:
        with serialized(locker):
            assert locker.execute(text("SELECT 1")).scalar_one() == 1
        locker.commit()


def test_serialized_outer_commit_persists_once(lease_env):
    clock = FakeClock()
    with lease_env.factory() as session:
        with serialized(session):
            join(
                session, world_id=lease_env.world_id,
                character_id=lease_env.character_id, owner_id=lease_env.owner_id,
                session_generation="genA", client_instance_id="tab-a",
                runtime_generation="runtime-1", game_timestamp=100, event_cursor=10,
                clock=clock,
            )
            assert _counts(session, lease_env.character_id) == (1, 1, 1)
            assert session.in_transaction()
        with lease_env.factory() as observer:
            assert _counts(observer, lease_env.character_id) == (0, 0, 0)
        session.commit()

    with lease_env.factory() as observer:
        assert _counts(observer, lease_env.character_id) == (1, 1, 1)


def test_serialized_error_rolls_back_and_releases_lock(lease_env):
    clock = FakeClock()
    with lease_env.factory() as session:
        with pytest.raises(RuntimeError, match="injected failure"):
            with serialized(session):
                join(
                    session, world_id=lease_env.world_id,
                    character_id=lease_env.character_id, owner_id=lease_env.owner_id,
                    session_generation="genA", client_instance_id="tab-a",
                    runtime_generation="runtime-1", game_timestamp=100, event_cursor=10,
                    clock=clock,
                )
                raise RuntimeError("injected failure")
        assert not session.in_transaction()

    with lease_env.factory() as observer:
        assert _counts(observer, lease_env.character_id) == (0, 0, 0)
    with lease_env.factory() as locker:
        with serialized(locker):
            assert locker.execute(text("SELECT 1")).scalar_one() == 1
        locker.commit()


@pytest.mark.parametrize("case", ["missing-character", "wrong-world", "wrong-owner", "dead"])
def test_join_validates_character_world_owner_and_alive(lease_env, case):
    character_id = lease_env.character_id
    overrides = {}
    if case == "missing-character":
        character_id = "missing"
        overrides["character_id"] = character_id
    elif case == "wrong-world":
        overrides["world_id"] = "wrong-world"
    elif case == "wrong-owner":
        overrides["owner_id"] = lease_env.other_owner_id
    else:
        character_id = lease_env.dead_character_id
        overrides["character_id"] = character_id

    before = _snapshot(lease_env.factory, character_id)
    with pytest.raises(PresenceError) as caught:
        _join(lease_env, clock=FakeClock(), **overrides)
    assert caught.value.code == PRESENCE_UNAVAILABLE
    assert _snapshot(lease_env.factory, character_id) == before


def test_join_multi_tab_heartbeat_and_last_leave(lease_env):
    clock = FakeClock()
    first = _join(lease_env, clock=clock, game_timestamp=100, event_cursor=10)
    assert first["state"] == STATE_PRESENT
    assert first["epoch"] == 1
    assert first["joined_game_timestamp"] == 100
    assert first["event_cursor"] == 10
    assert first["expires_at"] == clock.utc + LEASE_TTL_SEC
    assert [p["client_instance_id"] for p in first["participants"]] == ["tab-a"]

    clock.advance(10)
    second = _join(
        lease_env, clock=clock, client_instance_id="tab-b",
        game_timestamp=999, event_cursor=99,
    )
    assert second["state"] == STATE_PRESENT
    assert second["epoch"] == first["epoch"]
    assert second["joined_game_timestamp"] == 100
    assert second["event_cursor"] == 10
    assert {p["client_instance_id"] for p in second["participants"]} == {"tab-a", "tab-b"}
    assert len(_events(lease_env.factory, lease_env.character_id)) == 1

    clock.advance(10)
    with lease_env.factory() as session:
        with serialized(session):
            renewed = heartbeat(
                session, character_id=lease_env.character_id,
                owner_id=lease_env.owner_id, session_generation="genA",
                client_instance_id="tab-b", runtime_generation="runtime-1", clock=clock,
            )
        session.commit()
    assert renewed["epoch"] == first["epoch"]
    assert renewed["last_heartbeat_at"] == clock.utc
    assert renewed["expires_at"] == clock.utc + LEASE_TTL_SEC
    assert len(_events(lease_env.factory, lease_env.character_id)) == 1

    with lease_env.factory() as session:
        with serialized(session):
            one_left = leave(
                session, character_id=lease_env.character_id,
                owner_id=lease_env.owner_id, session_generation="genA",
                client_instance_id="tab-a", runtime_generation="runtime-1",
                game_timestamp=200, event_cursor=20, clock=clock,
            )
        session.commit()
    assert one_left["state"] == STATE_PRESENT
    assert one_left["epoch"] == first["epoch"]
    assert [p["client_instance_id"] for p in one_left["participants"]] == ["tab-b"]
    assert len(_events(lease_env.factory, lease_env.character_id)) == 1

    clock.advance(10)
    with lease_env.factory() as session:
        with serialized(session):
            last_left = leave(
                session, character_id=lease_env.character_id,
                owner_id=lease_env.owner_id, session_generation="genA",
                client_instance_id="tab-b", runtime_generation="runtime-1",
                game_timestamp=300, event_cursor=30, clock=clock,
            )
        session.commit()
    assert last_left["state"] == STATE_ABSENT
    assert last_left["epoch"] == first["epoch"] + 1
    assert last_left["session_generation"] is None
    assert last_left["joined_game_timestamp"] is None
    assert last_left["event_cursor"] is None
    assert last_left["participants"] == []
    assert _events(lease_env.factory, lease_env.character_id) == [
        (STATE_ABSENT, STATE_PRESENT, 1, 100, 10, "join", "runtime-1"),
        (STATE_PRESENT, STATE_ABSENT, 2, 300, 30, "leave", "runtime-1"),
    ]


def test_join_utc_regression_fails_closed_without_write(lease_env):
    clock = FakeClock(utc=1000.0, monotonic=500.0)
    first = _join(lease_env, clock=clock)
    assert first["epoch"] == 1
    before = _snapshot(lease_env.factory, lease_env.character_id)
    clock.utc -= 1
    clock.monotonic += 1

    with pytest.raises(PresenceError) as caught:
        _join(
            lease_env,
            clock=clock,
            session_generation="genA",
            client_instance_id="tab-b",
            game_timestamp=200,
            event_cursor=20,
        )

    assert caught.value.code == CLOCK_UNAVAILABLE
    assert _snapshot(lease_env.factory, lease_env.character_id) == before


def test_heartbeat_at_44_seconds_renews_without_epoch_change(lease_env):
    clock = FakeClock()
    joined = _join(lease_env, clock=clock)
    clock.advance(44)
    with lease_env.factory() as session:
        with serialized(session):
            renewed = heartbeat(
                session, character_id=lease_env.character_id,
                owner_id=lease_env.owner_id, session_generation="genA",
                client_instance_id="tab-a", runtime_generation="runtime-1", clock=clock,
            )
        session.commit()
    assert renewed["epoch"] == joined["epoch"]
    assert renewed["last_heartbeat_at"] == 1044.0
    assert renewed["expires_at"] == 1089.0
    assert len(_events(lease_env.factory, lease_env.character_id)) == 1


def test_heartbeat_at_exactly_45_seconds_is_expired_without_write(lease_env):
    clock = FakeClock()
    _join(lease_env, clock=clock)
    before = _snapshot(lease_env.factory, lease_env.character_id)
    clock.advance(45)
    with lease_env.factory() as session:
        with pytest.raises(PresenceError) as caught:
            with serialized(session):
                heartbeat(
                    session, character_id=lease_env.character_id,
                    owner_id=lease_env.owner_id, session_generation="genA",
                    client_instance_id="tab-a", runtime_generation="runtime-1", clock=clock,
                )
        assert caught.value.code == PRESENCE_EXPIRED
        assert not session.in_transaction()
    assert _snapshot(lease_env.factory, lease_env.character_id) == before


def test_expire_uses_real_time_without_moving_paused_game_clock(lease_env):
    clock = FakeClock()
    with lease_env.factory() as session:
        row = session.get(WorldClock, lease_env.world_id)
        row.game_timestamp = 321
        row.time_scale = 7.0
        row.is_paused = True
        session.commit()
    _join(lease_env, clock=clock, game_timestamp=321, event_cursor=8)
    clock.advance(45)

    with lease_env.factory() as session:
        with serialized(session):
            expired = expire(
                session, runtime_generation="runtime-1",
                game_timestamp=321, event_cursor=8, clock=clock,
            )
        session.commit()
    assert len(expired) == 1
    assert expired[0]["state"] == STATE_ABSENT
    assert expired[0]["epoch"] == 2
    assert expired[0]["participants"] == []
    assert _events(lease_env.factory, lease_env.character_id) == [
        (STATE_ABSENT, STATE_PRESENT, 1, 321, 8, "join", "runtime-1"),
        (STATE_PRESENT, STATE_ABSENT, 2, 321, 8, "expire", "runtime-1"),
    ]
    with lease_env.factory() as session:
        row = session.get(WorldClock, lease_env.world_id)
        assert (row.game_timestamp, row.time_scale, row.is_paused) == (321, 7.0, True)
        assert session.query(WorldEvent).count() == 0


@pytest.mark.parametrize("fence", ["owner", "session", "client", "runtime"])
def test_heartbeat_rejects_wrong_authority_without_write(lease_env, fence):
    clock = FakeClock()
    _join(lease_env, clock=clock)
    before = _snapshot(lease_env.factory, lease_env.character_id)
    params = {
        "character_id": lease_env.character_id,
        "owner_id": lease_env.owner_id,
        "session_generation": "genA",
        "client_instance_id": "tab-a",
        "runtime_generation": "runtime-1",
    }
    if fence == "owner":
        params["owner_id"] = lease_env.other_owner_id
    elif fence == "session":
        params["session_generation"] = "stale-session"
    elif fence == "client":
        params["client_instance_id"] = "unknown-tab"
    else:
        params["runtime_generation"] = "old-runtime"

    with lease_env.factory() as session:
        with pytest.raises(PresenceError) as caught:
            with serialized(session):
                heartbeat(session, clock=clock, **params)
        assert caught.value.code == PRESENCE_STALE
        assert not session.in_transaction()
    assert _snapshot(lease_env.factory, lease_env.character_id) == before


def test_runtime_mismatch_invalidates_old_participants_and_bumps_epoch(lease_env):
    clock = FakeClock()
    first = _join(lease_env, clock=clock)
    clock.advance(1)
    second = _join(
        lease_env, clock=clock, client_instance_id="tab-b",
        runtime_generation="runtime-2", game_timestamp=101, event_cursor=11,
    )
    assert second["state"] == STATE_PRESENT
    assert second["epoch"] == first["epoch"] + 2
    assert second["runtime_generation"] == "runtime-2"
    assert second["joined_game_timestamp"] == 101
    assert second["event_cursor"] == 11
    assert [p["client_instance_id"] for p in second["participants"]] == ["tab-b"]
    assert _events(lease_env.factory, lease_env.character_id) == [
        (STATE_ABSENT, STATE_PRESENT, 1, 100, 10, "join", "runtime-1"),
        (STATE_PRESENT, STATE_ABSENT, 2, 101, 11,
         "runtime_generation_mismatch", "runtime-2"),
        (STATE_ABSENT, STATE_PRESENT, 3, 101, 11, "join", "runtime-2"),
    ]
    with lease_env.factory() as session:
        old = session.query(CharacterPresenceParticipant).filter_by(
            character_id=lease_env.character_id, client_instance_id="tab-a",
        ).one()
        assert old.left_at == 1001.0


def test_invalidate_runtime_is_bulk_and_appends_events(lease_env):
    clock = FakeClock()
    _join(lease_env, clock=clock)
    _join(
        lease_env, clock=clock, character_id=lease_env.second_character_id,
        owner_id=lease_env.other_owner_id, session_generation="genB",
        client_instance_id="tab-c",
    )
    clock.advance(1)
    with lease_env.factory() as session:
        with serialized(session):
            count = invalidate_runtime(
                session, old_generation="runtime-1", new_generation="runtime-2",
                game_timestamp=500, event_cursor=50, clock=clock,
            )
        session.commit()
    assert count == 2
    for character_id in (lease_env.character_id, lease_env.second_character_id):
        with lease_env.factory() as session:
            state = get_state(session, character_id)
        assert state["state"] == STATE_ABSENT
        assert state["epoch"] == 2
        assert state["runtime_generation"] == "runtime-2"
        assert state["participants"] == []
        assert _events(lease_env.factory, character_id)[-1] == (
            STATE_PRESENT, STATE_ABSENT, 2, 500, 50, "runtime_invalidated", "runtime-2",
        )


@pytest.mark.parametrize("alive,target", [(True, STATE_ABSENT), (False, STATE_UNAVAILABLE)])
def test_revoke_leaves_all_participants_and_appends_event(lease_env, alive, target):
    clock = FakeClock()
    _join(lease_env, clock=clock)
    if not alive:
        with lease_env.factory() as session:
            character = session.get(Character, lease_env.character_id)
            character.alive = False
            session.commit()
    clock.advance(1)
    reason = "logout" if alive else "death"
    with lease_env.factory() as session:
        with serialized(session):
            state = revoke(
                session, character_id=lease_env.character_id,
                owner_id=lease_env.owner_id, reason=reason,
                runtime_generation="runtime-1", game_timestamp=600,
                event_cursor=60, clock=clock,
            )
        session.commit()
    assert state["state"] == target
    assert state["epoch"] == 2
    assert state["participants"] == []
    assert state["session_generation"] is None
    assert state["joined_game_timestamp"] is None
    assert state["event_cursor"] is None
    assert _events(lease_env.factory, lease_env.character_id) == [
        (STATE_ABSENT, STATE_PRESENT, 1, 100, 10, "join", "runtime-1"),
        (STATE_PRESENT, target, 2, 600, 60, reason, "runtime-1"),
    ]
    with lease_env.factory() as session:
        participant = session.query(CharacterPresenceParticipant).filter_by(
            character_id=lease_env.character_id,
        ).one()
        assert participant.left_at == 1001.0


@pytest.mark.parametrize("character_key,expected", [
    ("character_id", STATE_ABSENT), ("npc_id", STATE_NPC),
])
def test_get_state_missing_row_is_read_only(lease_env, character_key, expected):
    character_id = getattr(lease_env, character_key)
    before = _snapshot(lease_env.factory, character_id)
    with lease_env.factory() as session:
        state = get_state(session, character_id)
    assert state["state"] == expected
    assert state["epoch"] == 0
    assert state["world_id"] == lease_env.world_id
    assert state["participants"] == []
    assert _snapshot(lease_env.factory, character_id) == before


@pytest.mark.parametrize("regression", ["monotonic", "utc"])
def test_heartbeat_clock_regression_fails_closed_without_write(lease_env, regression):
    clock = FakeClock()
    _join(lease_env, clock=clock)
    before = _snapshot(lease_env.factory, lease_env.character_id)
    if regression == "monotonic":
        clock.monotonic -= 1
    else:
        clock.utc -= 1
        clock.monotonic += 1
    with lease_env.factory() as session:
        with pytest.raises(PresenceError) as caught:
            with serialized(session):
                heartbeat(
                    session, character_id=lease_env.character_id,
                    owner_id=lease_env.owner_id, session_generation="genA",
                    client_instance_id="tab-a", runtime_generation="runtime-1", clock=clock,
                )
        assert caught.value.code == CLOCK_UNAVAILABLE
        assert not session.in_transaction()
    assert _snapshot(lease_env.factory, lease_env.character_id) == before


def test_new_session_generation_invalidates_active_tab_and_records_authority_change(lease_env):
    clock = FakeClock()
    first = _join(lease_env, clock=clock, session_generation="genA")
    clock.advance(1)
    second = _join(
        lease_env, clock=clock, session_generation="genB", client_instance_id="tab-b",
        game_timestamp=200, event_cursor=20,
    )

    assert second["epoch"] > first["epoch"], "genB must fence the active genA lease"
    assert second["state"] == STATE_PRESENT
    assert second["session_generation"] == "genB"
    assert second["joined_game_timestamp"] == 200
    assert second["event_cursor"] == 20
    assert [p["client_instance_id"] for p in second["participants"]] == ["tab-b"]
    with lease_env.factory() as session:
        row = session.get(CharacterPresence, lease_env.character_id)
        assert row.session_generation == "genB"
        old = session.query(CharacterPresenceParticipant).filter_by(
            character_id=lease_env.character_id, client_instance_id="tab-a",
        ).one()
        assert old.left_at == 1001.0
        active = session.query(CharacterPresenceParticipant).filter_by(
            character_id=lease_env.character_id,
        ).filter(CharacterPresenceParticipant.left_at.is_(None)).all()
        assert [p.client_instance_id for p in active] == ["tab-b"]
        assert all(p.session_generation == "genB" for p in active)
    assert any(
        event[0] == STATE_PRESENT and event[2] > first["epoch"]
        and event[3] == 200 and event[4] == 20
        for event in _events(lease_env.factory, lease_env.character_id)[1:]
    )


def test_join_at_inclusive_ttl_fences_expired_session_before_sweep(lease_env):
    clock = FakeClock()
    first = _join(lease_env, clock=clock, session_generation="genA")
    clock.advance(LEASE_TTL_SEC)

    second = _join(
        lease_env,
        clock=clock,
        session_generation="genB",
        client_instance_id="tab-b",
        game_timestamp=200,
        event_cursor=20,
    )

    assert second["epoch"] == first["epoch"] + 1
    assert second["state"] == STATE_PRESENT
    assert second["session_generation"] == "genB"
    assert [p["client_instance_id"] for p in second["participants"]] == ["tab-b"]
    with lease_env.factory() as session:
        old = session.query(CharacterPresenceParticipant).filter_by(
            character_id=lease_env.character_id, client_instance_id="tab-a",
        ).one()
        assert old.left_at == clock.utc
        active = session.query(CharacterPresenceParticipant).filter_by(
            character_id=lease_env.character_id,
        ).filter(CharacterPresenceParticipant.left_at.is_(None)).all()
        assert [(p.client_instance_id, p.session_generation) for p in active] == [
            ("tab-b", "genB"),
        ]
    assert _events(lease_env.factory, lease_env.character_id) == [
        (STATE_ABSENT, STATE_PRESENT, 1, 100, 10, "join", "runtime-1"),
        (STATE_PRESENT, STATE_PRESENT, 2, 200, 20,
         "session_generation_mismatch", "runtime-1"),
    ]


def test_wrong_owner_leave_is_stale_and_leaves_everything_unchanged(lease_env):
    clock = FakeClock()
    _join(lease_env, clock=clock)
    before = _snapshot(lease_env.factory, lease_env.character_id)
    with lease_env.factory() as session:
        with pytest.raises(PresenceError) as caught:
            with serialized(session):
                leave(
                    session, character_id=lease_env.character_id,
                    owner_id=lease_env.other_owner_id, session_generation="genA",
                    client_instance_id="tab-a", runtime_generation="runtime-1",
                    game_timestamp=700, event_cursor=70, clock=clock,
                )
        assert caught.value.code == PRESENCE_STALE
        assert not session.in_transaction()
    assert _snapshot(lease_env.factory, lease_env.character_id) == before
