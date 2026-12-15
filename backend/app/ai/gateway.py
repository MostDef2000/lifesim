"""M4 AI Gateway (SPEC §49-51): enqueue-only facade; the worker drains.

The gateway never talks to a transport — it only records requests into
`ai_requests` (constitution П1: auditable server state).

#401 W2-D: with ``world.presence_authority_enabled`` ON, ``enqueue_decide``
records a PLANNING request (``task`` stays ``"decide"``, the persisted
``context["planning"]`` marker routes it to ``worker.run_planning_phase``
only). Both caps are admitted atomically in the caller's transaction:
one per game day AND one per rolling 360 game minutes per character,
counting every status (in-flight claims share the budget; a failed request
still consumes its window). Committing a session that inserted a planning
request only signals ``worker.PLANNING_WAKE``; rollback never signals.
Flag OFF keeps the legacy ingress byte-for-byte.
"""
from typing import Any, Dict, Optional

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.db.models import AiRequest

PRIORITY_RANK = {"critical": 0, "interactive": 1, "background": 2}

# #401 W2-D caps: one planning request per game day AND one per rolling
# 360 game minutes, both measured from the request's own game timestamp.
DAY_MINUTES = 1440
PLANNING_WINDOW_MINUTES = 360

# session.info key armed by a planning enqueue and consumed by the
# post-commit hook below (rollback clears it without signalling).
_PLANNING_PENDING_INFO = "ai.planning.pending"


@event.listens_for(Session, "after_commit")
def _signal_planning_wake(session: Session) -> None:
    """Post-commit hook: only signal, never consume. The row stays pending
    until the off-loop consumer runs (a lost signal loses nothing: the
    consumer also scans committed pending rows on startup)."""
    if session.info.pop(_PLANNING_PENDING_INFO, False):
        from app.ai import worker

        worker.PLANNING_WAKE.set()


@event.listens_for(Session, "after_rollback")
def _cancel_planning_wake(session: Session) -> None:
    session.info.pop(_PLANNING_PENDING_INFO, None)


def enqueue(
    session: Session,
    world_id: str,
    character_id: Optional[str],
    task: str,
    context: Dict[str, Any],
    priority: str,
    game_timestamp: int,
) -> int:
    if priority not in PRIORITY_RANK:
        raise ValueError(f"unknown priority: {priority}")
    row = AiRequest(
        world_id=world_id,
        character_id=character_id,
        task=task,
        context=context,
        priority=priority,
        status="pending",
        created_at=game_timestamp,
        game_timestamp=game_timestamp,
    )
    session.add(row)
    session.flush()
    return row.id


def _decisions_today(session: Session, world_id: str, character_id: str,
                     game_timestamp: int, task: str) -> int:
    day_start = (game_timestamp // 1440) * 1440
    return (
        session.query(AiRequest)
        .filter(
            AiRequest.world_id == world_id,
            AiRequest.character_id == character_id,
            AiRequest.task == task,
            AiRequest.created_at >= day_start,
            AiRequest.created_at < day_start + 1440,
        )
        .count()
    )


def _planning_capped(session: Session, world_id: str, character_id: str,
                     game_timestamp: int) -> bool:
    """#401 W2-D: both caps on the planning budget, atomically read in the
    caller's transaction (the row is inserted in the same transaction as
    the triggering event). Every status counts: in-flight claims share the
    budget and a failed request still consumes its window. The window is
    measured from each request's own game timestamp, never from when it
    was processed; exactly 360 minutes later is allowed."""
    day_start = (game_timestamp // DAY_MINUTES) * DAY_MINUTES
    base = session.query(AiRequest).filter(
        AiRequest.world_id == world_id,
        AiRequest.character_id == character_id,
        AiRequest.task == "decide",
    )
    if base.filter(
        AiRequest.game_timestamp >= day_start,
        AiRequest.game_timestamp < day_start + DAY_MINUTES,
    ).count() >= 1:
        return True
    return base.filter(
        AiRequest.game_timestamp <= game_timestamp,
        AiRequest.game_timestamp > game_timestamp - PLANNING_WINDOW_MINUTES,
    ).count() >= 1


def _planning_marker() -> Dict[str, Any]:
    """Persisted planning marker: routes the row to run_planning_phase only.
    The authority snapshot is taken by the consumer at claim time (the
    worker is the sanctioned runtime seam), not by the ingress."""
    return {"origin": "enqueue_decide"}


def enqueue_decide(
    session: Session,
    world_id: str,
    settings,
    character_id: str,
    event_id: int,
    event_type: str,
    game_timestamp: int,
) -> Optional[int]:
    """Conflict-triggered decision request (spec R7): at most one per
    character per game day. Gate R1 is the first line.

    #401 W2-D: flag ON records a planning request (marker + both caps);
    flag OFF keeps the legacy row byte-for-byte."""
    if not settings.llm.enabled:
        return None
    if settings.world.presence_authority_enabled:
        if _planning_capped(session, world_id, character_id, game_timestamp):
            return None
        request_id = enqueue(
            session, world_id, character_id, "decide",
            {
                "event_id": event_id,
                "event_type": event_type,
                "planning": _planning_marker(),
            },
            "interactive", game_timestamp,
        )
        session.info[_PLANNING_PENDING_INFO] = True
        return request_id
    if _decisions_today(session, world_id, character_id,
                        game_timestamp, "decide") >= 1:
        return None
    return enqueue(
        session, world_id, character_id, "decide",
        {"event_id": event_id, "event_type": event_type},
        "interactive", game_timestamp,
    )


def enqueue_classify(session, world_id, settings, character_id, event_id,
                     event_type, game_timestamp) -> Optional[int]:
    if not settings.llm.enabled:
        return None
    return enqueue(
        session, world_id, character_id, "classify",
        {"event_id": event_id, "event_type": event_type},
        "background", game_timestamp,
    )


def enqueue_summarize(session, world_id, settings, character_id, context,
                      game_timestamp) -> Optional[int]:
    if not settings.llm.enabled:
        return None
    return enqueue(
        session, world_id, character_id, "summarize", context,
        "background", game_timestamp,
    )


def enqueue_memory_select(session, world_id, settings, character_id,
                          game_timestamp) -> Optional[int]:
    if not settings.llm.enabled:
        return None
    return enqueue(
        session, world_id, character_id, "memory_select", {},
        "background", game_timestamp,
    )


def enqueue_dialogue(session, world_id, settings, character_id, messages,
                     game_timestamp, session_id: str) -> Optional[int]:
    if not settings.llm.enabled:
        return None
    return enqueue(
        session, world_id, character_id, "dialogue",
        {"messages": messages, "session_id": session_id},
        "interactive", game_timestamp,
    )
