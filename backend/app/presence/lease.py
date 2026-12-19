"""Dormant serialized presence/lease service (032 / #399 PR2).

Server-side authority, not a UX mode: the durable row in `character_presence`
is the single source of `(world, character, owner, session_generation,
runtime_generation, epoch)` plus the game boundary G and event cursor.
`character_presence_participants` models tabs/instances and is never a source
of authority. Every state transition appends one `character_presence_events`
row. `character_command_receipts` makes owner commands idempotent.

This module is NOT wired into app startup, API routes, the ticker, or the
engine. Callers must wrap mutating calls in `with serialized(session):` so
that `BEGIN IMMEDIATE` is taken before the first read and the outer caller
owns the single commit. Nothing here commits, runs migrations, or touches
game time: lease TTL is real UTC time and is independent of `time_scale` /
pause, and expiry never replays wall-clock downtime.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from contextlib import contextmanager
from typing import Any, Protocol

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.db.models import (
    Character,
    CharacterCommandReceipt,
    CharacterPresence,
    CharacterPresenceEvent,
    CharacterPresenceParticipant,
    WorldEvent,
)

# 032 §4.1 defaults: UI beats every 10 s, a lease lives 45 s from the last
# accepted heartbeat, and the expiry instant itself is expired.
HEARTBEAT_INTERVAL_SEC = 10.0
LEASE_TTL_SEC = 45.0

PRESENCE_STALE = "PRESENCE_STALE"
PRESENCE_EXPIRED = "PRESENCE_EXPIRED"
PRESENCE_UNAVAILABLE = "PRESENCE_UNAVAILABLE"
COMMAND_CONFLICT = "COMMAND_CONFLICT"
CLOCK_UNAVAILABLE = "CLOCK_UNAVAILABLE"
SESSION_NOT_FRESH = "SESSION_NOT_FRESH"

STATE_NPC = "NPC"
STATE_ABSENT = "ABSENT"
STATE_PRESENT = "PRESENT"
STATE_UNAVAILABLE = "UNAVAILABLE"

# Version marker for journal-derived presence event cursors. Legacy rows carry
# a game-time-derived value (unflagged, v1); new boundaries carry the
# world-scoped WorldEvent watermark under this high bit (v2). No migration and
# no legacy-row rewrite: decode_journal_cursor() tells the two apart.
JOURNAL_CURSOR_FLAG = 1 << 60

# session.info key carrying the ONE transaction-scoped UTC authority instant of
# a live tick (C2a, #441). Every presence decision inside that serialized
# transaction -- expiry sweep, pause check, simulation presence -- reads this
# value instead of sampling the wall clock again; outside a tick the key is
# absent and callers fall back to the real clock.
AUTHORITY_NOW_INFO = "presence_authority_now"

# session.info marker set by expire() whenever it actually mutated a presence
# row or participant (C2a, #441). The tick wrapper commits on this marker even
# when expire() returns no PRESENT row (orphan participants only), so a closed
# participant is never left unrecorded. Callers own the commit.
PRESENCE_MUTATED_INFO = "presence_mutated"

# Every reason this service writes when a PRESENT interval ends: expire,
# owner leave, system revocations (logout/disable/death) and runtime
# invalidation (restart or generation mismatch). The target is ABSENT except
# for death, which revokes to UNAVAILABLE because the character is already
# dead. A v2-flagged journal event with one of these reasons is verified
# evidence that a PRESENT interval ended at its game timestamp (C2b, #441).
# Legacy v1 rows prove nothing.
PRESENT_LOSS_REASONS = (
    "expire",
    "leave",
    "logout",
    "disable",
    "death",
    "runtime_invalidated",
    "runtime_generation_mismatch",
)


class PresenceError(Exception):
    """Domain error carrying a stable code and an HTTP-like status."""

    def __init__(self, code: str, status: int = 409, message: str | None = None):
        self.code = code
        self.status = status
        super().__init__(message or code)


class PresenceClock(Protocol):
    """Injectable time source. Tests pass deterministic fakes."""

    def now_utc(self) -> float: ...

    def monotonic_now(self) -> float: ...


class SystemClock:
    """Real clock: UTC seconds for leases, monotonic seconds for fail-closed.

    A backwards monotonic reading means the process clock is not trustworthy;
    callers fail closed with CLOCK_UNAVAILABLE instead of extending authority.
    """

    def __init__(self) -> None:
        self._last_monotonic: float | None = None

    def now_utc(self) -> float:
        return time.time()

    def monotonic_now(self) -> float:
        current = time.monotonic()
        if self._last_monotonic is not None and current < self._last_monotonic:
            raise PresenceError(
                CLOCK_UNAVAILABLE, 503, "monotonic clock moved backwards"
            )
        self._last_monotonic = current
        return current


_DEFAULT_CLOCK = SystemClock()


def _resolve_clock(clock: PresenceClock | None) -> PresenceClock:
    return clock if clock is not None else _DEFAULT_CLOCK


def _validated_utc(value: Any, message: str) -> float:
    """Reject non-numeric or non-finite UTC readings before they grant authority."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PresenceError(CLOCK_UNAVAILABLE, 503, message)
    result = float(value)
    if not math.isfinite(result):
        raise PresenceError(CLOCK_UNAVAILABLE, 503, message)
    return result


def _now(clock: PresenceClock | None) -> float:
    """Both clock readings are taken so a regressed monotonic clock fails closed."""
    source = _resolve_clock(clock)
    source.monotonic_now()
    return _validated_utc(source.now_utc(), "UTC clock is unusable")


class FixedClock:
    """``PresenceClock`` pinned to one already-sampled UTC instant (C2a, #441)."""

    def __init__(self, now_utc: float) -> None:
        self._now_utc = float(now_utc)

    def now_utc(self) -> float:
        return self._now_utc

    def monotonic_now(self) -> float:
        # Constant, never decreasing: no ordering exists between readings of
        # one instant, so the backwards-clock guard has nothing to compare.
        return 0.0


def _session_clock(
    session: Session, clock: PresenceClock | None
) -> PresenceClock | None:
    """Pin the tick's authority instant when the caller supplied no clock.

    Inside a live tick the driver samples UTC exactly once and stores it on
    ``session.info``; a presence write reached from another phase (death
    revocation from the health phase) must reuse that instant instead of
    sampling the wall clock again. Outside a tick the key is absent and the
    caller's clock -- or the default clock -- is unchanged.
    """
    if clock is not None:
        return clock
    authority_now = session.info.get(AUTHORITY_NOW_INFO)
    if authority_now is None:
        return None
    return FixedClock(
        _validated_utc(authority_now, "authority instant is unusable")
    )


@contextmanager
def serialized(session: Session):
    """Take SQLite's write lock before the first read; never commit inside.

    Requires a fresh session with no active transaction (so a prior read
    cannot have started an implicit transaction). Nested use raises
    SESSION_NOT_FRESH instead of silently re-entering. On error the
    transaction is rolled back to release the lock; on success it is left
    open for the outer caller to commit exactly once.
    """
    if session.in_transaction():
        raise PresenceError(
            SESSION_NOT_FRESH, 409, "serialized() requires a fresh session"
        )
    session.execute(text("BEGIN IMMEDIATE"))
    try:
        yield session
    except BaseException:
        session.rollback()
        raise


def journal_cursor(session: Session, world_id: str) -> int:
    """Versioned world-scoped journal watermark at the caller's boundary.

    Returns ``JOURNAL_CURSOR_FLAG | COALESCE(MAX(WorldEvent.id), 0)`` for
    ``world_id``. Must be called INSIDE the caller's serialized transaction:
    AUTOINCREMENT ids are never reused, so the max committed event id of this
    world is a stable upper bound for "already in the journal" and excludes
    events appended later by the same transaction. ``no_autoflush`` keeps
    pending caller writes out of the query.
    """
    with session.no_autoflush:
        watermark = (
            session.query(func.max(WorldEvent.id))
            .filter(WorldEvent.world_id == world_id)
            .scalar()
        )
    return JOURNAL_CURSOR_FLAG | (int(watermark) if watermark is not None else 0)


def decode_journal_cursor(value: int) -> tuple[bool, int]:
    """Split a stored cursor into ``(is_v2, watermark_id)``.

    Unflagged legacy values are game-time-derived (v1) and decode as
    ``(False, value)``; the later projection treats them as incomplete.
    """
    raw = int(value)
    if raw & JOURNAL_CURSOR_FLAG:
        return True, raw & ~JOURNAL_CURSOR_FLAG
    return False, raw


def _presence(session: Session, character_id: str) -> CharacterPresence | None:
    return session.get(CharacterPresence, character_id)


def _character(session: Session, character_id: str) -> Character | None:
    return session.get(Character, character_id)


def _active_participants(
    session: Session, character_id: str, now: float
) -> list[CharacterPresenceParticipant]:
    return (
        session.query(CharacterPresenceParticipant)
        .filter(
            CharacterPresenceParticipant.character_id == character_id,
            CharacterPresenceParticipant.left_at.is_(None),
            CharacterPresenceParticipant.expires_at > now,
        )
        .all()
    )


def _mark_expired_participants_left(
    session: Session, character_id: str, now: float
) -> int:
    expired = (
        session.query(CharacterPresenceParticipant)
        .filter(
            CharacterPresenceParticipant.character_id == character_id,
            CharacterPresenceParticipant.left_at.is_(None),
            CharacterPresenceParticipant.expires_at <= now,
        )
        .all()
    )
    for participant in expired:
        participant.left_at = now
    return len(expired)


def _clear_lease(row: CharacterPresence) -> None:
    row.session_generation = None
    row.joined_game_timestamp = None
    row.event_cursor = None
    row.last_heartbeat_at = None
    row.expires_at = None


def _record_event(
    session: Session,
    *,
    row: CharacterPresence,
    from_state: str,
    to_state: str,
    reason: str,
    game_timestamp: int,
    event_cursor: int | None,
    clock: PresenceClock | None,
) -> None:
    session.add(
        CharacterPresenceEvent(
            character_id=row.character_id,
            from_state=from_state,
            to_state=to_state,
            epoch=row.epoch,
            runtime_generation=row.runtime_generation,
            game_timestamp=game_timestamp,
            event_cursor=event_cursor,
            reason=reason,
            created_at=_now(_session_clock(session, clock)),
        )
    )


def _participant_dict(participant: CharacterPresenceParticipant) -> dict[str, Any]:
    return {
        "client_instance_id": participant.client_instance_id,
        "session_generation": participant.session_generation,
        "joined_at": participant.joined_at,
        "last_heartbeat_at": participant.last_heartbeat_at,
        "expires_at": participant.expires_at,
        "left_at": participant.left_at,
    }


def _presence_dict(session: Session, row: CharacterPresence) -> dict[str, Any]:
    participants = (
        session.query(CharacterPresenceParticipant)
        .filter(
            CharacterPresenceParticipant.character_id == row.character_id,
            CharacterPresenceParticipant.left_at.is_(None),
        )
        .order_by(CharacterPresenceParticipant.id)
        .all()
    )
    return {
        "character_id": row.character_id,
        "world_id": row.world_id,
        "owner_id": row.owner_id,
        "state": row.state,
        "epoch": row.epoch,
        "runtime_generation": row.runtime_generation,
        "session_generation": row.session_generation,
        "joined_game_timestamp": row.joined_game_timestamp,
        "event_cursor": row.event_cursor,
        "last_heartbeat_at": row.last_heartbeat_at,
        "expires_at": row.expires_at,
        "updated_at": row.updated_at,
        "participants": [_participant_dict(p) for p in participants],
    }


def _missing_presence_dict(
    character_id: str, state: str, world_id: str | None = None,
    owner_id: int | None = None,
) -> dict[str, Any]:
    return {
        "character_id": character_id,
        "world_id": world_id,
        "owner_id": owner_id,
        "state": state,
        "epoch": 0,
        "runtime_generation": None,
        "session_generation": None,
        "joined_game_timestamp": None,
        "event_cursor": None,
        "last_heartbeat_at": None,
        "expires_at": None,
        "updated_at": None,
        "participants": [],
    }


def _invalidate_character_runtime(
    session: Session,
    row: CharacterPresence,
    *,
    new_generation: str,
    now: float,
    game_timestamp: int,
    event_cursor: int | None,
    reason: str,
    clock: PresenceClock | None,
) -> None:
    for participant in (
        session.query(CharacterPresenceParticipant)
        .filter(
            CharacterPresenceParticipant.character_id == row.character_id,
            CharacterPresenceParticipant.left_at.is_(None),
        )
        .all()
    ):
        participant.left_at = now
    from_state = row.state
    row.state = STATE_ABSENT
    row.epoch = int(row.epoch) + 1
    row.runtime_generation = new_generation
    _clear_lease(row)
    row.updated_at = now
    _record_event(
        session,
        row=row,
        from_state=from_state,
        to_state=STATE_ABSENT,
        reason=reason,
        game_timestamp=game_timestamp,
        event_cursor=event_cursor,
        clock=clock,
    )


def join(
    session: Session,
    *,
    world_id: str,
    character_id: str,
    owner_id: int | None,
    session_generation: str,
    client_instance_id: str,
    runtime_generation: str,
    game_timestamp: int,
    event_cursor: int | None,
    clock: PresenceClock | None = None,
) -> dict[str, Any]:
    """Acquire or extend the owner's lease (ABSENT→PRESENT or PRESENT→PRESENT)."""
    now = _now(clock)
    character = _character(session, character_id)
    if character is None or character.world_id != world_id:
        raise PresenceError(PRESENCE_UNAVAILABLE, 409, "character not available")
    if owner_id is None or character.user_id != owner_id:
        raise PresenceError(PRESENCE_UNAVAILABLE, 409, "character not owned by caller")
    if not bool(character.alive):
        raise PresenceError(PRESENCE_UNAVAILABLE, 409, "character is dead")

    row = _presence(session, character_id)
    if row is None:
        row = CharacterPresence(
            character_id=character_id,
            world_id=world_id,
            owner_id=owner_id,
            state=STATE_ABSENT,
            epoch=0,
            runtime_generation=runtime_generation,
            updated_at=now,
        )
        session.add(row)
        session.flush()
    if row.world_id != world_id:
        raise PresenceError(PRESENCE_UNAVAILABLE, 409, "presence world mismatch")
    if row.owner_id is not None and row.owner_id != owner_id:
        raise PresenceError(PRESENCE_UNAVAILABLE, 409, "presence owner mismatch")
    if row.state == STATE_UNAVAILABLE:
        raise PresenceError(PRESENCE_UNAVAILABLE, 409, "character is unavailable")
    if row.last_heartbeat_at is not None and now < row.last_heartbeat_at:
        raise PresenceError(CLOCK_UNAVAILABLE, 503, "UTC clock moved backwards")
    row.owner_id = owner_id

    if (
        row.runtime_generation is not None
        and row.runtime_generation != runtime_generation
    ):
        _invalidate_character_runtime(
            session,
            row,
            new_generation=runtime_generation,
            now=now,
            game_timestamp=game_timestamp,
            event_cursor=event_cursor,
            reason="runtime_generation_mismatch",
            clock=clock,
        )
    else:
        row.runtime_generation = runtime_generation

    _mark_expired_participants_left(session, character_id, now)
    active = _active_participants(session, character_id, now)
    previous = row.state
    session_fenced = (
        previous == STATE_PRESENT
        and row.session_generation != session_generation
    )
    if session_fenced:
        # A different account session generation revokes the old authority: every
        # live participant of the old generation is detached, the epoch is bumped
        # so downstream fencing tokens fail closed, and the transition is
        # journalled at the caller's boundary G before the new generation joins.
        for participant in active:
            participant.left_at = now
        row.epoch = int(row.epoch) + 1
        _record_event(
            session,
            row=row,
            from_state=STATE_PRESENT,
            to_state=STATE_PRESENT,
            reason="session_generation_mismatch",
            game_timestamp=game_timestamp,
            event_cursor=event_cursor,
            clock=clock,
        )
        row.state = STATE_PRESENT
        row.session_generation = session_generation
        row.joined_game_timestamp = game_timestamp
        row.event_cursor = event_cursor
    elif not (previous == STATE_PRESENT and active):
        row.state = STATE_PRESENT
        row.epoch = int(row.epoch) + 1
        row.session_generation = session_generation
        row.joined_game_timestamp = game_timestamp
        row.event_cursor = event_cursor
        _record_event(
            session,
            row=row,
            from_state=previous,
            to_state=STATE_PRESENT,
            reason="join",
            game_timestamp=game_timestamp,
            event_cursor=event_cursor,
            clock=clock,
        )

    participant = (
        session.query(CharacterPresenceParticipant)
        .filter_by(character_id=character_id, client_instance_id=client_instance_id)
        .one_or_none()
    )
    if participant is None:
        session.add(
            CharacterPresenceParticipant(
                character_id=character_id,
                client_instance_id=client_instance_id,
                session_generation=session_generation,
                joined_at=now,
                last_heartbeat_at=now,
                expires_at=now + LEASE_TTL_SEC,
            )
        )
    else:
        if participant.left_at is not None or participant.expires_at <= now:
            participant.joined_at = now  # revived instance is a fresh join
            participant.left_at = None
        participant.session_generation = session_generation
        participant.last_heartbeat_at = now
        participant.expires_at = now + LEASE_TTL_SEC

    row.session_generation = session_generation
    row.last_heartbeat_at = now
    row.expires_at = now + LEASE_TTL_SEC
    row.updated_at = now
    session.flush()
    return _presence_dict(session, row)


def heartbeat(
    session: Session,
    *,
    character_id: str,
    owner_id: int | None,
    session_generation: str,
    client_instance_id: str,
    runtime_generation: str,
    clock: PresenceClock | None = None,
) -> dict[str, Any]:
    """Renew a live participant/lease; never revive an expired or stale one."""
    now = _now(clock)
    row = _presence(session, character_id)
    if row is None:
        raise PresenceError(PRESENCE_STALE, 409, "no presence row")
    if row.state == STATE_UNAVAILABLE:
        raise PresenceError(PRESENCE_UNAVAILABLE, 409, "character is unavailable")
    if row.owner_id != owner_id:
        raise PresenceError(PRESENCE_STALE, 409, "owner mismatch")
    if row.runtime_generation != runtime_generation:
        raise PresenceError(PRESENCE_STALE, 409, "runtime generation mismatch")

    participant = (
        session.query(CharacterPresenceParticipant)
        .filter_by(character_id=character_id, client_instance_id=client_instance_id)
        .one_or_none()
    )

    # An expiry-first sweep may have already detached the participant and
    # cleared the lease. That is an expiry condition, not stale authority, so
    # it must fail closed as PRESENCE_EXPIRED before the session check.
    lease_expired = (
        row.state != STATE_PRESENT
        or row.expires_at is None
        or row.expires_at <= now
    )
    participant_expired = participant is not None and (
        participant.left_at is not None or participant.expires_at <= now
    )
    if lease_expired or participant_expired:
        raise PresenceError(PRESENCE_EXPIRED, 409, "lease expired")

    if row.session_generation != session_generation:
        raise PresenceError(PRESENCE_STALE, 409, "lease session mismatch")
    if participant is None:
        raise PresenceError(PRESENCE_STALE, 409, "participant is not active")
    if participant.session_generation != session_generation:
        raise PresenceError(PRESENCE_STALE, 409, "participant session mismatch")
    if row.last_heartbeat_at is not None and now < row.last_heartbeat_at:
        raise PresenceError(CLOCK_UNAVAILABLE, 503, "UTC clock moved backwards")

    participant.last_heartbeat_at = now
    participant.expires_at = now + LEASE_TTL_SEC
    row.last_heartbeat_at = now
    row.expires_at = now + LEASE_TTL_SEC
    row.updated_at = now
    session.flush()
    return _presence_dict(session, row)


def leave(
    session: Session,
    *,
    character_id: str,
    owner_id: int | None,
    session_generation: str,
    client_instance_id: str,
    runtime_generation: str,
    game_timestamp: int,
    event_cursor: int | None,
    clock: PresenceClock | None = None,
) -> dict[str, Any]:
    """Detach one participant; the last detach drops PRESENT→ABSENT."""
    now = _now(clock)
    row = _presence(session, character_id)
    if row is None:
        return _missing_presence_dict(character_id, STATE_ABSENT)
    if row.state == STATE_UNAVAILABLE:
        raise PresenceError(PRESENCE_UNAVAILABLE, 409, "character is unavailable")
    if owner_id is None or row.owner_id != owner_id:
        raise PresenceError(PRESENCE_STALE, 409, "owner mismatch")
    if row.runtime_generation not in (None, runtime_generation):
        raise PresenceError(PRESENCE_STALE, 409, "runtime generation mismatch")
    if row.session_generation is not None and row.session_generation != session_generation:
        raise PresenceError(PRESENCE_STALE, 409, "lease session mismatch")

    participant = (
        session.query(CharacterPresenceParticipant)
        .filter_by(character_id=character_id, client_instance_id=client_instance_id)
        .one_or_none()
    )
    if participant is not None and participant.session_generation != session_generation:
        raise PresenceError(PRESENCE_STALE, 409, "participant session mismatch")
    if participant is not None and participant.left_at is None:
        participant.left_at = now

    if row.state == STATE_PRESENT and not _active_participants(session, character_id, now):
        row.state = STATE_ABSENT
        row.epoch = int(row.epoch) + 1
        _clear_lease(row)
        _record_event(
            session,
            row=row,
            from_state=STATE_PRESENT,
            to_state=STATE_ABSENT,
            reason="leave",
            game_timestamp=game_timestamp,
            event_cursor=event_cursor,
            clock=clock,
        )
    row.updated_at = now
    session.flush()
    return _presence_dict(session, row)


def expire(
    session: Session,
    *,
    runtime_generation: str,
    game_timestamp: int,
    event_cursor: int | None,
    clock: PresenceClock | None = None,
) -> list[dict[str, Any]]:
    """Sweep expired leases/participants in real time; independent of game pause."""
    now = _now(clock)
    rows = (
        session.query(CharacterPresence)
        .filter(
            CharacterPresence.state == STATE_PRESENT,
            CharacterPresence.expires_at.isnot(None),
            CharacterPresence.expires_at <= now,
        )
        .all()
    )
    expired: list[dict[str, Any]] = []
    mutated = False
    for row in rows:
        if _mark_expired_participants_left(session, row.character_id, now):
            mutated = True
        if _active_participants(session, row.character_id, now):
            continue  # a live participant still holds the lease
        row.state = STATE_ABSENT
        row.epoch = int(row.epoch) + 1
        row.runtime_generation = runtime_generation
        _clear_lease(row)
        row.updated_at = now
        _record_event(
            session,
            row=row,
            from_state=STATE_PRESENT,
            to_state=STATE_ABSENT,
            reason="expire",
            game_timestamp=game_timestamp,
            event_cursor=event_cursor,
            clock=clock,
        )
        expired.append(_presence_dict(session, row))
        mutated = True

    # Orphaned expired participants (no PRESENT row) still get closed out.
    orphans = (
        session.query(CharacterPresenceParticipant)
        .filter(
            CharacterPresenceParticipant.left_at.is_(None),
            CharacterPresenceParticipant.expires_at <= now,
        )
        .all()
    )
    for participant in orphans:
        participant.left_at = now
    if orphans:
        mutated = True
    if mutated:
        # Commit signal for the tick wrapper: participant-only mutations
        # return no PRESENT row but must still be recorded.
        session.info[PRESENCE_MUTATED_INFO] = True

    session.flush()
    return expired


def revoke(
    session: Session,
    *,
    character_id: str,
    owner_id: int | None,
    reason: str,
    runtime_generation: str,
    game_timestamp: int,
    event_cursor: int | None,
    clock: PresenceClock | None = None,
) -> dict[str, Any]:
    """System-side revocation (logout/disable/death): all participants leave."""
    # C2a (#441): inside a live tick reuse the transaction's single pinned UTC
    # instant (death revocation runs in the health phase) instead of sampling
    # the wall clock again; outside a tick the caller's clock is unchanged.
    clock = _session_clock(session, clock)
    now = _now(clock)
    character = _character(session, character_id)
    if character is None:
        raise PresenceError(PRESENCE_UNAVAILABLE, 409, "character not available")
    # Logout/disable callers pass no cursor: the event still records the
    # world-scoped journal watermark at this boundary (same value a caller
    # would compute itself). An explicitly supplied cursor is kept as-is.
    if event_cursor is None:
        event_cursor = journal_cursor(session, character.world_id)
    row = _presence(session, character_id)
    if row is None:
        row = CharacterPresence(
            character_id=character_id,
            world_id=character.world_id,
            owner_id=owner_id,
            state=STATE_ABSENT,
            epoch=0,
            runtime_generation=runtime_generation,
            updated_at=now,
        )
        session.add(row)
        session.flush()
    if (
        owner_id is not None
        and row.owner_id is not None
        and row.owner_id != owner_id
    ):
        raise PresenceError(PRESENCE_UNAVAILABLE, 409, "presence owner mismatch")

    for participant in (
        session.query(CharacterPresenceParticipant)
        .filter(
            CharacterPresenceParticipant.character_id == character_id,
            CharacterPresenceParticipant.left_at.is_(None),
        )
        .all()
    ):
        participant.left_at = now

    target = STATE_ABSENT if bool(character.alive) else STATE_UNAVAILABLE
    from_state = row.state
    row.state = target
    row.epoch = int(row.epoch) + 1
    row.runtime_generation = runtime_generation
    row.owner_id = owner_id if owner_id is not None else row.owner_id
    _clear_lease(row)
    row.updated_at = now
    _record_event(
        session,
        row=row,
        from_state=from_state,
        to_state=target,
        reason=reason,
        game_timestamp=game_timestamp,
        event_cursor=event_cursor,
        clock=clock,
    )
    session.flush()
    return _presence_dict(session, row)


def invalidate_runtime(
    session: Session,
    *,
    old_generation: str,
    new_generation: str,
    game_timestamp: int,
    event_cursor: int | None,
    clock: PresenceClock | None = None,
) -> int:
    """Restart invalidation: every old-generation row drops to ABSENT; returns count.

    A journal cursor is world-scoped, so a caller that cannot supply one
    cursor valid for every affected row passes ``event_cursor=None``: each
    row's event then records the watermark of ITS OWN ``world_id``. An
    explicit cursor is still stamped as-is for a single-world caller. Every
    old-generation row is invalidated either way -- only the recorded cursor
    is world-scoped, never the fencing.
    """
    now = _now(clock)
    rows = (
        session.query(CharacterPresence)
        .filter(CharacterPresence.runtime_generation == old_generation)
        .all()
    )
    world_cursors: dict[str, int] = {}
    for row in rows:
        row_cursor = event_cursor
        if row_cursor is None:
            row_cursor = world_cursors.get(row.world_id)
            if row_cursor is None:
                row_cursor = journal_cursor(session, row.world_id)
                world_cursors[row.world_id] = row_cursor
        _invalidate_character_runtime(
            session,
            row,
            new_generation=new_generation,
            now=now,
            game_timestamp=game_timestamp,
            event_cursor=row_cursor,
            reason="runtime_invalidated",
            clock=clock,
        )
    session.flush()
    return len(rows)


def get_state(session: Session, character_id: str) -> dict[str, Any]:
    """Read-only presence view; never writes. Missing owner row reads ABSENT."""
    character = _character(session, character_id)
    if character is None:
        raise PresenceError(PRESENCE_UNAVAILABLE, 404, "character not found")
    row = _presence(session, character_id)
    if row is None:
        state = STATE_ABSENT if character.user_id is not None else STATE_NPC
        return _missing_presence_dict(
            character_id,
            state,
            world_id=character.world_id,
            owner_id=character.user_id,
        )
    return _presence_dict(session, row)


def _payload_hash(payload: Any) -> str:
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _receipt_dict(receipt: CharacterCommandReceipt, replayed: bool) -> dict[str, Any]:
    return {
        "receipt_id": receipt.id,
        "character_id": receipt.character_id,
        "owner_id": receipt.owner_id,
        "authority_epoch": receipt.authority_epoch,
        "idempotency_key": receipt.idempotency_key,
        "payload_hash": receipt.payload_hash,
        "outcome": json.loads(receipt.outcome_json),
        "replayed": replayed,
    }


def put_receipt(
    session: Session,
    *,
    character_id: str,
    owner_id: int,
    session_generation: str,
    authority_epoch: int,
    idempotency_key: str,
    payload: Any,
    outcome: Any,
    now_utc: float,
) -> dict[str, Any]:
    """Record an idempotent command outcome; same key+payload replays it."""
    now = _validated_utc(now_utc, "receipt time is unusable")
    # Validate current authority before touching any receipt: only a live
    # PRESENT lease with matching owner/session/epoch may create or replay.
    row = _presence(session, character_id)
    if row is None or row.state != STATE_PRESENT:
        raise PresenceError(PRESENCE_UNAVAILABLE, 409, "no present lease")
    if row.owner_id != owner_id:
        raise PresenceError(PRESENCE_STALE, 409, "owner mismatch")
    if row.session_generation != session_generation:
        raise PresenceError(PRESENCE_STALE, 409, "session generation mismatch")
    if int(row.epoch) != int(authority_epoch):
        raise PresenceError(PRESENCE_STALE, 409, "authority epoch mismatch")
    if row.last_heartbeat_at is not None and now < row.last_heartbeat_at:
        raise PresenceError(CLOCK_UNAVAILABLE, 503, "UTC clock moved backwards")
    if row.expires_at is None or row.expires_at <= now:
        raise PresenceError(PRESENCE_EXPIRED, 409, "lease expired")

    digest = _payload_hash(payload)
    existing = (
        session.query(CharacterCommandReceipt)
        .filter_by(character_id=character_id, idempotency_key=idempotency_key)
        .one_or_none()
    )
    if existing is not None:
        # A receipt minted under a different authority must not be replayed
        # under the caller's current authority.
        if (
            existing.owner_id != owner_id
            or existing.session_generation != session_generation
            or int(existing.authority_epoch) != int(authority_epoch)
        ):
            raise PresenceError(PRESENCE_STALE, 409, "receipt authority mismatch")
        if existing.payload_hash != digest:
            raise PresenceError(
                COMMAND_CONFLICT, 409, "idempotency key reused with different payload"
            )
        return _receipt_dict(existing, True)

    receipt = CharacterCommandReceipt(
        character_id=character_id,
        owner_id=owner_id,
        session_generation=session_generation,
        authority_epoch=authority_epoch,
        idempotency_key=idempotency_key,
        payload_hash=digest,
        outcome_json=json.dumps(outcome, sort_keys=True, ensure_ascii=False, default=str),
        created_at=now,
    )
    session.add(receipt)
    session.flush()
    return _receipt_dict(receipt, False)


def get_receipt(
    session: Session,
    *,
    character_id: str,
    owner_id: int,
    session_generation: str,
    authority_epoch: int,
    idempotency_key: str,
    now_utc: float,
) -> dict[str, Any] | None:
    """Read a stored receipt only under the caller's current live authority."""
    now = _validated_utc(now_utc, "receipt time is unusable")
    row = _presence(session, character_id)
    if row is None or row.state != STATE_PRESENT:
        raise PresenceError(PRESENCE_UNAVAILABLE, 409, "no present lease")
    if row.owner_id != owner_id:
        raise PresenceError(PRESENCE_STALE, 409, "owner mismatch")
    if row.session_generation != session_generation:
        raise PresenceError(PRESENCE_STALE, 409, "session generation mismatch")
    if int(row.epoch) != int(authority_epoch):
        raise PresenceError(PRESENCE_STALE, 409, "authority epoch mismatch")
    if row.last_heartbeat_at is not None and now < row.last_heartbeat_at:
        raise PresenceError(CLOCK_UNAVAILABLE, 503, "UTC clock moved backwards")
    if row.expires_at is None or row.expires_at <= now:
        raise PresenceError(PRESENCE_EXPIRED, 409, "lease expired")

    receipt = (
        session.query(CharacterCommandReceipt)
        .filter_by(character_id=character_id, idempotency_key=idempotency_key)
        .one_or_none()
    )
    if receipt is None:
        return None
    # A receipt minted under a different authority must not be disclosed to the
    # caller's current authority; fail closed before returning any outcome.
    if (
        receipt.owner_id != owner_id
        or receipt.session_generation != session_generation
        or int(receipt.authority_epoch) != int(authority_epoch)
    ):
        raise PresenceError(PRESENCE_STALE, 409, "receipt authority mismatch")
    return _receipt_dict(receipt, True)
