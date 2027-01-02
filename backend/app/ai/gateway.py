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


# #531 D6/D8: resident-advice admission + diagnostics. In-memory skip
# counters and queue high-water complement the durable AiRequest rows
# (metrics are computed from rows; skips that never became rows live here).
_ADVICE_SKIPS: Dict[str, int] = {}
_ADVICE_HIGH_WATER = {"value": 0}


def _record_advice_skip(reason: str) -> None:
    _ADVICE_SKIPS[reason] = _ADVICE_SKIPS.get(reason, 0) + 1


def reset_resident_advice_instrumentation() -> None:
    """Fix round MINOR-7: reset-safe in-process instrumentation (tests
    call this per fixture so counters/high-water are deterministic)."""
    _ADVICE_SKIPS.clear()
    _ADVICE_HIGH_WATER["value"] = 0


def _is_resident_advice_row(row) -> bool:
    return bool(((row.context or {}).get("resident_advice")))


def _advice_queue_depth(session: Session, world_id: str) -> int:
    rows = (
        session.query(AiRequest)
        .filter(
            AiRequest.world_id == world_id,
            AiRequest.task == "decide",
            AiRequest.status.in_(["pending", "claimed"]),
        )
        .all()
    )
    return sum(1 for r in rows if _is_resident_advice_row(r))


def enqueue_resident_advice(
    session: Session,
    world_id: str,
    settings,
    character_id: str,
    game_timestamp: int,
    *,
    predecessor_task_id: int,
    expected_completion: int,
    resident_revision: int,
    candidates: list,
    eligible_evidence_ids: list,
    snapshot_token: str,
    projection_hash: str,
    config_id: str,
    contract_version: int = 1,
    semantic_world_revision: int = 0,
) -> Optional[int]:
    """#531 D2/D4/D6: bounded admission for one prefetched advice request.

    Reuses the #401 planning caps (one per day + one per rolling 360 game
    minutes per character, every status counts) and the planning marker;
    adds a versioned resident discriminator, semantic dedupe on the
    predecessor task, and a bounded pending queue. Returns the request id
    or None (skip reason recorded for metrics)."""
    if not settings.llm.enabled or not getattr(
            settings.llm, "resident_advice_enabled", False):
        _record_advice_skip("disabled")
        return None
    # Fix round (flag mismatch): the planning consumer only drains when
    # presence authority is ON; refuse enqueue instead of stranding rows
    # that would never be drained or expired.
    from app.actions import arbiter

    if not arbiter.flag_enabled(settings):
        _record_advice_skip("planning_disabled")
        return None
    if _planning_capped(session, world_id, character_id, game_timestamp):
        _record_advice_skip("cap")
        return None
    # Semantic dedupe: one outstanding/ready advice per predecessor task.
    existing = (
        session.query(AiRequest)
        .filter(
            AiRequest.world_id == world_id,
            AiRequest.character_id == character_id,
            AiRequest.task == "decide",
            AiRequest.status.in_(["pending", "claimed", "done"]),
        )
        .all()
    )
    for row in existing:
        adv = (row.context or {}).get("resident_advice") or {}
        if adv.get("predecessor_task_id") == predecessor_task_id:
            _record_advice_skip("duplicate")
            return None
    max_pending = int(getattr(settings.llm, "resident_advice_max_pending", 16))
    if _advice_queue_depth(session, world_id) >= max_pending:
        _record_advice_skip("queue_full")
        return None
    grace = int(getattr(settings.llm, "resident_advice_grace_minutes", 120))
    request_id = enqueue(
        session, world_id, character_id, "decide",
        {
            "event_id": int(predecessor_task_id),
            "event_type": "RESIDENT_ADVICE",
            "planning": _planning_marker(),
            "resident_advice": {
                "contract_version": int(contract_version),
                "predecessor_task_id": int(predecessor_task_id),
                "expected_completion": int(expected_completion),
                "deadline": int(expected_completion) + grace,
                "resident_revision": int(resident_revision),
                "candidates": candidates,
                "eligible_evidence_ids": [int(x) for x in eligible_evidence_ids],
                "snapshot_token": snapshot_token,
                "projection_hash": projection_hash,
                "config_id": config_id,
                "semantic_world_revision": int(semantic_world_revision),
            },
        },
        "background", game_timestamp,
    )
    session.info[_PLANNING_PENDING_INFO] = True
    depth = _advice_queue_depth(session, world_id)
    if depth > _ADVICE_HIGH_WATER["value"]:
        _ADVICE_HIGH_WATER["value"] = depth
    return request_id


def resident_advice_metrics(session: Session, world_id: str) -> Dict[str, Any]:
    """#531 D8 diagnostics: queue depth/high-water, calls, skips by
    reason, expired/consumed counts and game-minute latency — computed
    from durable AiRequest rows (works with 0 or >0 players online)."""
    rows = (
        session.query(AiRequest)
        .filter(AiRequest.world_id == world_id, AiRequest.task == "decide")
        .all()
    )
    rows = [r for r in rows if _is_resident_advice_row(r)]
    by_status: Dict[str, int] = {}
    skips: Dict[str, int] = dict(_ADVICE_SKIPS)
    latencies = []
    for r in rows:
        by_status[r.status] = by_status.get(r.status, 0) + 1
        if r.processed_at is not None and r.created_at is not None:
            latencies.append(int(r.processed_at) - int(r.created_at))
        result = r.result if isinstance(r.result, dict) else {}
        reason = result.get("skip_reason") or r.error
        if r.status in ("failed", "expired") and reason:
            key = str(reason).split(":")[0].strip() or "failed"
            skips[key] = skips.get(key, 0) + 1
    depth = by_status.get("pending", 0) + by_status.get("claimed", 0)
    if depth > _ADVICE_HIGH_WATER["value"]:
        _ADVICE_HIGH_WATER["value"] = depth
    # Fix round MINOR-7: clock-expired pending/claimed rows are failed
    # with error "advice expired" by the worker sweep; count them as
    # expired alongside status="expired" rows.
    clock_expired = sum(
        1 for r in rows
        if r.status == "failed" and (r.error or "") == "advice expired"
    )
    return {
        "queue_depth": depth,
        "queue_high_water": _ADVICE_HIGH_WATER["value"],
        "calls": len(rows),
        "by_status": by_status,
        "consumed": by_status.get("consumed", 0),
        "expired": by_status.get("expired", 0) + clock_expired,
        "skips_by_reason": skips,
        "latency_game_minutes_avg": (
            (sum(latencies) / len(latencies)) if latencies else 0.0),
        "latency_game_minutes_max": max(latencies) if latencies else 0,
    }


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
