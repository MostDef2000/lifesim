"""#441 PR3: pure return-summary projector.

Projection only: builds the "while you were away" payload for the acquiring
ABSENT->PRESENT join from committed journal events. The caller runs it INSIDE
its serialized transaction (``app.presence.lease.serialized``) right after the
join event exists and owns the single commit; this module issues read-only
queries -- no presence/task/event/receipt row is written, nothing is flushed
or committed -- and at-most-once presentation is enforced by the caller on the
acquiring transition.

Trust model (032 §4.2, event cursor):

* the interval is ``(loss_cursor, join_cursor]`` of the CURRENT world; both
  cursors are decoded with ``lease.decode_journal_cursor`` and only v2-flagged
  values (world-scoped ``WorldEvent`` watermark) are trustworthy -- an
  unflagged legacy value is game time, not a journal position;
* the loss must bound the IMMEDIATELY preceding absence: it has to be the
  latest verified PRESENT-interval end with no intervening presence
  transition, and the join must be a real ABSENT->PRESENT acquisition (a
  PRESENT->PRESENT reconnect/session fence repeats nothing);
* restart evidence (``runtime_invalidated`` / ``runtime_generation_mismatch``,
  a changed runtime generation) means the journal boundary cannot be trusted
  -> ``incomplete``; an ABSENT->ABSENT row between a verified loss and the
  join is an intervening transition and also yields ``incomplete``;
* an untrustworthy boundary (legacy/null cursor, inverted interval, missing
  loss) is also ``incomplete``; a verified interval with zero qualifying
  events is ``empty``;
* ``first`` means no prior PRESENT acquisition/loss exists at all -- never an
  invented return; a foreign-world or mismatched-character direct call is not
  applicable and yields ``None`` (as does a non-acquiring join);
* the summary never claims the server was off: game time does not advance over
  downtime (026 §3 Catch-up) and only committed events are reported.

Relevance is the #441 allowlist over the journal COLUMNS only
(``actor_id``/``target_id``; event names live in ``app.events.events``) --
never inferred from location or payload. Texts come from
``app.events.texts.render_event_texts``; an event whose text falls back to the
raw event code (unknown type / template failure) is skipped.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.config.config import Settings
from app.db.models import (
    Character,
    CharacterPresenceEvent,
    CharacterTask,
    Location,
    WorldEvent,
)
from app.presence import lease

__all__ = [
    "acquiring_events",
    "build_return_summary",
    "latest_event_id",
    "relevance_filter",
    "render_qualifying_events",
]

# Output cap: the summary shows at most this many latest qualifying events.
RETURN_SUMMARY_LIMIT = 5

# Scan cap for the pre-render query. Events whose text falls back to the raw
# event code are skipped, so the fetch bound must sit well above the output
# cap or valid older events would be lost behind a run of unrenderable ones;
# the hard cap keeps the read bounded.
RETURN_SUMMARY_SCAN_LIMIT = 500

# Relevance allowlist (#441). Unilateral types are relevant when the owned
# character is the ACTOR; bilateral types when it is the actor OR the target.
# Names mirror app.events.events.EventType; policy is never taken from the
# renderer's target-resolution tables.
_ACTOR_RELEVANT = frozenset({
    "CHARACTER_MOVED",
    "ITEM_CONSUMED",
    "SALARY_PAID",
    "PURCHASE",
    "TASK_COMPLETED",
    "TASK_FAILED",
    "MARKET_SOLD",
    "CONSTRUCTED",
    "FINE_PAID",
    "ARRESTED",
    "RELEASED",
    "ROLE_ACQUIRED",
    "ROLE_REVOKED",
    "TRAVEL_EXTERNAL_DEPARTED",
    "TRAVEL_EXTERNAL_RETURNED",
})
_BILATERAL_RELEVANT = frozenset({
    "SOCIAL_INTERACTION",
    "RELATIONSHIP_CHANGED",
    "RELATIONSHIP_FORMED",
    "PARTNERSHIP_DECLARED",
    "CONFLICT",
    "RECONCILIATION",
})

# A PRESENT interval end with one of these reasons is a restart/discontinuity,
# not a clean absence boundary: the journal position cannot be trusted even
# when the recorded loss already carries the current runtime generation.
_DISCONTINUITY_REASONS = frozenset({
    "runtime_invalidated",
    "runtime_generation_mismatch",
})

# "Current deed" snapshot, same statuses the existing read models treat as
# live (GET /characters/{cid}/tasks active list, #301 HUD).
_ACTIVE_TASK_STATUSES = ("active", "queued", "STARTED")

STATE_FIRST = "first"
STATE_RETURNED = "returned"
STATE_EMPTY = "empty"
STATE_INCOMPLETE = "incomplete"

MESSAGE_FIRST = "Это ваш первый вход в мир."
MESSAGE_RETURNED = "Пока вас не было, произошли события."
MESSAGE_EMPTY = "Пока вас не было, ничего значимого не произошло."
# Exact contract wording for an untrustworthy interval.
MESSAGE_INCOMPLETE = "Часть истории отсутствует"


def _summary(
    state: str,
    message: str,
    events: list[dict[str, Any]],
    location: dict[str, Any] | None,
    task: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "state": state,
        "message": message,
        "events": events,
        "location": location,
        "task": task,
    }


def _incomplete(
    location: dict[str, Any] | None, task: dict[str, Any] | None
) -> dict[str, Any]:
    return _summary(STATE_INCOMPLETE, MESSAGE_INCOMPLETE, [], location, task)


def _location_snapshot(
    session: Session, character: Character
) -> dict[str, Any] | None:
    """Current location from the character row -- read-only, no inference."""
    if character.location_id is None:
        return None
    row = session.get(Location, character.location_id)
    if row is None:
        return None
    return {"id": row.id, "name": row.name}


def _task_snapshot(session: Session, character_id: str) -> dict[str, Any] | None:
    """Current deed: a live task first, else the oldest planned one."""
    base = session.query(CharacterTask).filter(
        CharacterTask.character_id == character_id
    )
    row = (
        base.filter(CharacterTask.status.in_(_ACTIVE_TASK_STATUSES))
        .order_by(CharacterTask.created_at.asc(), CharacterTask.id.asc())
        .first()
    )
    if row is None:
        row = (
            base.filter(CharacterTask.status == "planned")
            .order_by(CharacterTask.created_at.asc(), CharacterTask.id.asc())
            .first()
        )
    if row is None:
        return None
    return {
        "id": row.id,
        "task_type": row.task_type,
        "status": row.status,
        "ends_at": row.ends_at,
    }


def _latest_acquisition(
    session: Session, character_id: str, join_id: int
) -> CharacterPresenceEvent | None:
    """Most recent PRESENT acquisition recorded before the join event."""
    return (
        session.query(CharacterPresenceEvent)
        .filter(
            CharacterPresenceEvent.character_id == character_id,
            CharacterPresenceEvent.id < join_id,
            CharacterPresenceEvent.to_state == lease.STATE_PRESENT,
        )
        .order_by(CharacterPresenceEvent.id.desc())
        .first()
    )


def _latest_loss(
    session: Session, character_id: str, join_id: int
) -> CharacterPresenceEvent | None:
    """Most recent verified PRESENT interval end before the join event."""
    return (
        session.query(CharacterPresenceEvent)
        .filter(
            CharacterPresenceEvent.character_id == character_id,
            CharacterPresenceEvent.id < join_id,
            CharacterPresenceEvent.from_state == lease.STATE_PRESENT,
            CharacterPresenceEvent.to_state.in_(
                (lease.STATE_ABSENT, lease.STATE_UNAVAILABLE)
            ),
            CharacterPresenceEvent.reason.in_(lease.PRESENT_LOSS_REASONS),
        )
        .order_by(CharacterPresenceEvent.id.desc())
        .first()
    )


def _has_intervening_transition(
    session: Session, character_id: str, loss_id: int, join_id: int
) -> bool:
    """Any presence row between the loss and the join means the loss is not the
    immediately preceding boundary (a new loss/acquisition, a restart
    invalidation, or ABSENT->ABSENT noise are all evidence of a gap)."""
    return (
        session.query(CharacterPresenceEvent.id)
        .filter(
            CharacterPresenceEvent.character_id == character_id,
            CharacterPresenceEvent.id > loss_id,
            CharacterPresenceEvent.id < join_id,
        )
        .first()
        is not None
    )


def relevance_filter(character_id: str):
    """Column-only relevance: never location, never payload.

    Shared #441 allowlist (also used by the reconnect/reconciliation read
    route without relaxing the projector's rules).
    """
    return or_(
        and_(
            WorldEvent.event_type.in_(sorted(_ACTOR_RELEVANT)),
            WorldEvent.actor_id == character_id,
        ),
        and_(
            WorldEvent.event_type.in_(sorted(_BILATERAL_RELEVANT)),
            or_(
                WorldEvent.actor_id == character_id,
                WorldEvent.target_id == character_id,
            ),
        ),
    )


def render_qualifying_events(
    session: Session, rows: list[WorldEvent]
) -> list[dict[str, Any]]:
    """Render rows in input order, skipping unrenderable/raw-code events.

    Shared #441 rule: an event whose text falls back to the raw event code
    (unknown type / template failure) is skipped, and only the four public
    fields leave the projector.
    """
    if not rows:
        return []
    from app.events.texts import render_event_texts

    texts = render_event_texts(session, rows)
    picked: list[dict[str, Any]] = []
    for row in rows:
        text = texts.get(row.id)
        if not text or text == row.event_type:
            continue  # unknown type / template failure -> raw code: skip
        picked.append({
            "id": row.id,
            "event_type": row.event_type,
            "game_timestamp": row.game_timestamp,
            "text": text,
        })
    return picked


def _relevance(character_id: str):
    return relevance_filter(character_id)


def _project_events(
    session: Session,
    *,
    character_id: str,
    world_id: str,
    loss_watermark: int,
    join_watermark: int,
    game_timestamp: int,
) -> list[dict[str, Any]]:
    """At most RETURN_SUMMARY_LIMIT latest qualifying events, chronological."""
    rows = (
        session.query(WorldEvent)
        .filter(
            WorldEvent.world_id == world_id,
            WorldEvent.id > loss_watermark,
            WorldEvent.id <= join_watermark,
            WorldEvent.game_timestamp <= int(game_timestamp),
            relevance_filter(character_id),
        )
        .order_by(WorldEvent.id.desc())
        .limit(RETURN_SUMMARY_SCAN_LIMIT)
        .all()
    )
    picked = render_qualifying_events(session, rows)[:RETURN_SUMMARY_LIMIT]
    picked.reverse()
    return picked


def latest_event_id(session: Session, character_id: str) -> int:
    """Highest presence-event id for the character (0 when none).

    Read-only watermark a caller takes BEFORE ``lease.join`` so that
    ``acquiring_events`` can tell rows appended by that call from older ones.
    """
    watermark = (
        session.query(func.max(CharacterPresenceEvent.id))
        .filter(CharacterPresenceEvent.character_id == character_id)
        .scalar()
    )
    return int(watermark) if watermark is not None else 0


def acquiring_events(
    session: Session,
    *,
    character_id: str,
    after_event_id: int,
    epoch: int,
) -> tuple[CharacterPresenceEvent | None, CharacterPresenceEvent | None]:
    """``(join_event, preceding_loss)`` for the join just recorded, or Nones.

    ``after_event_id`` is the ``latest_event_id`` watermark taken before
    ``lease.join`` ran in the caller's serialized transaction, so only rows
    appended by that call qualify: a PRESENT->PRESENT reconnect or session
    fence records no ``reason="join"`` event and resolves to ``(None, None)``
    (at-most-once presentation). The loss is the projector's verified
    immediately-preceding PRESENT interval end for that join event.
    """
    join_event = (
        session.query(CharacterPresenceEvent)
        .filter(
            CharacterPresenceEvent.character_id == character_id,
            CharacterPresenceEvent.id > after_event_id,
            CharacterPresenceEvent.reason == "join",
            CharacterPresenceEvent.to_state == lease.STATE_PRESENT,
            CharacterPresenceEvent.epoch == int(epoch),
        )
        .order_by(CharacterPresenceEvent.id.desc())
        .first()
    )
    if join_event is None:
        return None, None
    return join_event, _latest_loss(session, character_id, join_event.id)


def build_return_summary(
    session: Session,
    *,
    character: Character,
    world_id: str,
    loss_event: CharacterPresenceEvent | None,
    join_event: CharacterPresenceEvent | None,
    game_timestamp: int,
    settings: Settings,
) -> dict[str, Any] | None:
    """Return the summary payload for this acquiring join, or None.

    ``loss_event`` is the immediately preceding verified PRESENT-interval end
    (if any) and ``join_event`` the ABSENT->PRESENT acquisition just recorded
    by ``lease.join``. Read-only: the caller owns the surrounding serialized
    transaction and its single commit. ``None`` means "nothing to present"
    (no acquiring transition, reconnect/session fence, or a foreign world).
    """
    # Only the current world's journal is comparable; the route always passes
    # the running world, a mismatch is a caller mixing worlds.
    if world_id != settings.world.world_id:
        return None
    if character.world_id != world_id:
        return None
    if join_event is None or join_event.character_id != character.id:
        return None
    if join_event.to_state != lease.STATE_PRESENT:
        return None
    if join_event.from_state == lease.STATE_PRESENT:
        # Reconnect / session fence: the lease never went away, no repeat.
        return None
    if join_event.from_state != lease.STATE_ABSENT:
        return None

    with session.no_autoflush:  # projection must never flush pending writes
        location = _location_snapshot(session, character)
        task = _task_snapshot(session, character.id)
        prior_acquisition = _latest_acquisition(
            session, character.id, join_event.id
        )
        prior_loss = _latest_loss(session, character.id, join_event.id)

        if loss_event is None:
            if prior_acquisition is None and prior_loss is None:
                # No earlier presence at all: nothing to summarize, no
                # invented return.
                return _summary(
                    STATE_FIRST, MESSAGE_FIRST, [], location, task
                )
            return _incomplete(location, task)

        # The supplied loss must be a real PRESENT interval end ...
        if loss_event.character_id != character.id:
            return _incomplete(location, task)
        if loss_event.from_state != lease.STATE_PRESENT:
            return _incomplete(location, task)
        if loss_event.to_state not in (
            lease.STATE_ABSENT, lease.STATE_UNAVAILABLE
        ):
            return _incomplete(location, task)
        if loss_event.reason not in lease.PRESENT_LOSS_REASONS:
            return _incomplete(location, task)
        if prior_acquisition is None:
            return _incomplete(location, task)
        # ... the LATEST one, and ... the immediately preceding transition.
        if prior_loss is None or loss_event.id is None:
            return _incomplete(location, task)
        if prior_loss.id != loss_event.id:
            return _incomplete(location, task)
        if _has_intervening_transition(
            session, character.id, loss_event.id, join_event.id
        ):
            return _incomplete(location, task)

        # Restart evidence: never claim "the server was off" without proof and
        # never trust a boundary across a process discontinuity, even when the
        # recorded loss already carries the current generation.
        if loss_event.reason in _DISCONTINUITY_REASONS:
            return _incomplete(location, task)
        if loss_event.runtime_generation != join_event.runtime_generation:
            return _incomplete(location, task)
        if int(join_event.epoch) <= int(loss_event.epoch):
            return _incomplete(location, task)

        # Versioned world-scoped cursors: legacy (v1), null, inverted or
        # foreign watermarks prove nothing.
        if loss_event.event_cursor is None or join_event.event_cursor is None:
            return _incomplete(location, task)
        loss_v2, loss_watermark = lease.decode_journal_cursor(
            int(loss_event.event_cursor)
        )
        join_v2, join_watermark = lease.decode_journal_cursor(
            int(join_event.event_cursor)
        )
        if not loss_v2 or not join_v2:
            return _incomplete(location, task)
        if join_watermark < loss_watermark:
            return _incomplete(location, task)
        _, world_watermark = lease.decode_journal_cursor(
            lease.journal_cursor(session, world_id)
        )
        if loss_watermark > world_watermark or join_watermark > world_watermark:
            return _incomplete(location, task)
        if int(loss_event.game_timestamp) > int(join_event.game_timestamp):
            return _incomplete(location, task)

        events = _project_events(
            session,
            character_id=character.id,
            world_id=world_id,
            loss_watermark=loss_watermark,
            join_watermark=join_watermark,
            game_timestamp=game_timestamp,
        )

    if not events:
        return _summary(STATE_EMPTY, MESSAGE_EMPTY, [], location, task)
    return _summary(STATE_RETURNED, MESSAGE_RETURNED, events, location, task)
