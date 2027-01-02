"""#533 (society S4): repeated experience -> habit change.

Pure rule + DB adapter. The learned axis is "willingness to initiate an
agreed shared activity", stored habit-locally in
``ResidentState.habits["shared_initiative"]`` (no schema migration, no
``ResidentState.revision`` bump -- prefetched #531 advice stays valid).
Only genuine S3 participation evidence counts: a confirmed completed
agreed meal with actual participation (+1) or a confirmed failed
agreement after BOTH tasks started, ordinary failure only (-1).
Observation/rumor/insult/refusal/postponement/expiry/cancellation/death
evidence weighs 0. Validation is row-bound (proposal <-> tasks <->
outcome root event); task parameters are never trusted alone.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

HABIT_KEY = "shared_initiative"
RULE_VERSION = 1
STREAK_EPISODES = 3
WINDOW_DAYS = 7
MIN_PARTNERS = 2
# Receipts are bounded to the most recent MAX_RECEIPTS change records
# so the habit JSON cannot grow without limit over a long life. The
# dedupe horizon is exactly this bounded state (pending episodes +
# retained receipts); the knowledge-id cursor is the primary guard
# against reprocessing, since episodes only ever arrive once, in id
# order, through the cursor.
MAX_RECEIPTS = 20
# Bounded score margin for the positive preference (ranker points):
# a feasible co-located meal is promoted over a noncritical solitary
# winner only when it is narrowly competing. 80.0 measured against the
# real fixture: the meal validator gate (social < 40 or hunger < 20)
# forces any solitary winner that outranks SOCIALIZE to a score gap
# above 30 (EAT at hunger 25 scores 76 vs meal 0), so a smaller margin
# could never promote a genuine candidate.
HABIT_SCORE_MARGIN = 80.0

REASON_UP = "learned_shared_initiative"
REASON_DOWN = "learned_shared_initiative_avoid"

_EXCLUDED_FAILURE_REASONS = ("admin_cancelled", "partner_unavailable")


def _neutral() -> Dict[str, Any]:
    return {
        "rule_version": RULE_VERSION,
        "level": 0,
        "last_processed_knowledge_id": 0,
        "last_episode_day": None,
        "pending": None,
        "receipts": [],
    }


def _normalize(raw: Dict[str, Any]) -> Dict[str, Any]:
    habit = _neutral()
    habit.update(copy.deepcopy(raw))
    habit["rule_version"] = RULE_VERSION
    level = habit.get("level")
    habit["level"] = max(-1, min(1, int(level))) if isinstance(level, int) else 0
    if not isinstance(habit.get("receipts"), list):
        habit["receipts"] = []
    habit["receipts"] = habit["receipts"][-MAX_RECEIPTS:]
    return habit


def habit_level(state: Any) -> int:
    """Current learned level; missing/unknown-version habit is neutral."""
    habits = getattr(state, "habits", None)
    if not isinstance(habits, dict):
        return 0
    raw = habits.get(HABIT_KEY)
    if not isinstance(raw, dict) or raw.get("rule_version") != RULE_VERSION:
        return 0
    level = raw.get("level")
    return max(-1, min(1, int(level))) if isinstance(level, int) else 0


def reduce_episodes(
    habit: Dict[str, Any], episodes: List[Dict[str, Any]], ts: int
) -> Dict[str, Any]:
    """Pure rule v1 over validated episodes (knowledge-id order).

    Max one counted episode per game day; 3 consecutive same-sign
    episodes within 7 game days across >=2 distinct partners step the
    level by one (clamped to [-1, 1]); opposite evidence breaks the
    pending streak and starts its own; expired (>7d) episodes drop from
    the window; the level never decays with time; a qualifying window
    is consumed after a step, including at the cap. Receipts are
    bounded to the last MAX_RECEIPTS; seen-proposal dedupe derives
    from that bounded state plus the pending window (the knowledge
    cursor prevents redelivery of older episodes in the DB path).
    """
    h = _normalize(habit)
    seen_proposals = set()
    pending = h.get("pending")
    if isinstance(pending, dict):
        for ep in pending.get("episodes") or []:
            if isinstance(ep, dict) and ep.get("proposal_id") is not None:
                seen_proposals.add(ep["proposal_id"])
    for receipt in h["receipts"]:
        if isinstance(receipt, dict):
            for pid in receipt.get("proposal_ids") or []:
                seen_proposals.add(pid)

    for ep in episodes:
        proposal_id = ep.get("proposal_id")
        if proposal_id is not None and proposal_id in seen_proposals:
            continue
        if proposal_id is not None:
            seen_proposals.add(proposal_id)
        day = int(ep["day"])
        last_day = h.get("last_episode_day")
        if last_day is not None and day <= int(last_day):
            continue
        pending = h.get("pending")
        if isinstance(pending, dict):
            kept = [
                e for e in (pending.get("episodes") or [])
                if day - int(e["day"]) <= WINDOW_DAYS
            ]
            if not kept or pending.get("sign") != ep["sign"]:
                pending = None
            else:
                pending = {"sign": pending["sign"], "episodes": kept}
        if pending is None:
            pending = {"sign": ep["sign"], "episodes": []}
        pending["episodes"].append(dict(ep))
        h["pending"] = pending
        h["last_episode_day"] = day
        eps = pending["episodes"]
        if (
            len(eps) >= STREAK_EPISODES
            and len({e["counterpart_id"] for e in eps}) >= MIN_PARTNERS
            and int(eps[-1]["day"]) - int(eps[0]["day"]) <= WINDOW_DAYS
        ):
            sign = int(pending["sign"])
            previous = int(h["level"])
            new_level = max(-1, min(1, previous + sign))
            if new_level != previous:
                h["receipts"].append({
                    "previous_level": previous,
                    "new_level": new_level,
                    "game_ts": int(ts),
                    "rule_version": RULE_VERSION,
                    "reason": (
                        "shared_initiative_up" if sign > 0
                        else "shared_initiative_down"
                    ),
                    "episode_ids": [e["knowledge_id"] for e in eps],
                    "proposal_ids": [e["proposal_id"] for e in eps],
                    "root_event_ids": [e["root_event_id"] for e in eps],
                })
                h["receipts"] = h["receipts"][-MAX_RECEIPTS:]
                h["level"] = new_level
            h["pending"] = None
    return h


def _event_payload(event: Any) -> Dict[str, Any]:
    raw = getattr(event, "payload", None)
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _validate_episode(
    session: Session, world_id: str, char_id: str, row: Any
) -> Optional[Dict[str, Any]]:
    """Row-bound validation of one participation evidence row.

    Returns a validated episode dict, or None for weight-0 evidence
    (consumed by the cursor, never counted).
    """
    from app.db.models import CharacterTask, WorldEvent
    from app.social import resident_proposals as proposals

    if row.subject_id == char_id or row.source_actor_id != row.subject_id:
        return None
    proposal = proposals.proposal_for_outcome(
        session, world_id, row.root_event_id)
    if proposal is None or proposal.kind != proposals.KIND_SHARED_MEAL:
        return None
    if proposal.decision != "accepted":
        return None
    if {proposal.initiator_id, proposal.recipient_id} != {
            char_id, row.subject_id}:
        return None
    if proposal.host_task_id is None or proposal.guest_task_id is None:
        return None
    host_task = session.get(CharacterTask, proposal.host_task_id)
    guest_task = session.get(CharacterTask, proposal.guest_task_id)
    if host_task is None or guest_task is None:
        return None
    if host_task.character_id != proposal.initiator_id:
        return None
    if guest_task.character_id != proposal.recipient_id:
        return None
    root = session.get(WorldEvent, row.root_event_id)
    if root is None or root.world_id != world_id:
        return None
    if proposal.outcome_event_id != row.root_event_id:
        return None

    if row.predicate == "shared_meal":
        if proposal.state != "completed":
            return None
        if root.event_type != "SOCIAL_INTERACTION":
            return None
        if _event_payload(root).get("activity") != "shared_meal":
            return None
        if guest_task.started_at is None:
            return None
        sign = 1
    elif row.predicate == "shared_meal_failed":
        if proposal.state != "failed":
            return None
        if root.event_type != "TASK_FAILED":
            return None
        if proposal.reason_code in _EXCLUDED_FAILURE_REASONS:
            return None
        if host_task.started_at is None or guest_task.started_at is None:
            return None
        sign = -1
    else:
        return None
    return {
        "knowledge_id": int(row.id),
        "proposal_id": int(proposal.id),
        "root_event_id": int(row.root_event_id),
        "day": int(row.occurred_game) // 1440,
        "counterpart_id": row.subject_id,
        "sign": sign,
    }


def process_shared_initiative(
    session: Session, world_id: str, char: Any, state: Any, ts: int
) -> Dict[str, Any]:
    """Process unaccounted participation evidence for one resident.

    Runs inside the caller's decision transaction; the habit write
    (outer JSON dict replaced, unrelated keys preserved) commits with
    it. Future-dated evidence is retained (cursor stops before it).
    Unknown habit versions fail closed without any overwrite.
    """
    from app.social.knowledge import list_meal_participation_evidence

    habits = state.habits if isinstance(state.habits, dict) else {}
    raw = habits.get(HABIT_KEY)
    if raw is not None and (
        not isinstance(raw, dict) or raw.get("rule_version") != RULE_VERSION
    ):
        return {"level": 0, "previous_level": 0, "changed": False,
                "processed": 0, "fail_closed": True}
    habit = _normalize(raw) if isinstance(raw, dict) else _neutral()
    previous_level = int(habit["level"])
    rows = list_meal_participation_evidence(
        session, world_id, char.id,
        int(habit.get("last_processed_knowledge_id") or 0))
    if not rows:
        return {"level": previous_level, "previous_level": previous_level,
                "changed": False, "processed": 0, "fail_closed": False}
    episodes: List[Dict[str, Any]] = []
    cursor = int(habit.get("last_processed_knowledge_id") or 0)
    processed = 0
    for row in rows:
        if int(row.occurred_game) > int(ts) or int(row.learned_game) > int(ts):
            break
        cursor = int(row.id)
        processed += 1
        episode = _validate_episode(session, world_id, char.id, row)
        if episode is not None:
            episodes.append(episode)
    new_habit = reduce_episodes(habit, episodes, int(ts))
    new_habit["last_processed_knowledge_id"] = cursor
    if new_habit != habit:
        state.habits = {**habits, HABIT_KEY: new_habit}
        session.flush()
    return {
        "level": int(new_habit["level"]),
        "previous_level": previous_level,
        "changed": int(new_habit["level"]) != previous_level,
        "processed": processed,
        "fail_closed": False,
    }


def adjust_winner(
    feasible: List[Tuple[Any, Dict[str, Any]]],
    winner: Optional[Tuple[Any, Dict[str, Any]]],
    level: int,
) -> Tuple[Optional[Tuple[Any, Dict[str, Any]]], Optional[str]]:
    """#533 D4: apply the learned preference to already-feasible,
    noncritical, co-located candidates. Never manufactures a candidate;
    critical priorities are preserved. Returns (winner, reason_code)
    where reason_code is set only when the habit changed the choice.
    """
    if winner is None or not feasible or level == 0:
        return winner, None
    candidate, _params = winner
    if candidate.critical:
        return winner, None
    if level > 0:
        if candidate.action_type == "SHARED_MEAL":
            return winner, None
        for entry in feasible:
            cand, params = entry
            if cand.action_type != "SHARED_MEAL" or cand.critical:
                continue
            if cand.needs_move_location_id is not None:
                continue
            if params.get("_target_busy"):
                continue
            if float(candidate.score) - float(cand.score) <= HABIT_SCORE_MARGIN:
                return entry, REASON_UP
        return winner, None
    # level < 0: prefer an available ordinary alternative over an
    # otherwise dominant noncritical co-located meal.
    if candidate.action_type != "SHARED_MEAL":
        return winner, None
    if candidate.needs_move_location_id is not None:
        return winner, None
    for entry in feasible:
        cand, _p = entry
        if cand.action_type == "SHARED_MEAL" or cand.critical:
            continue
        if cand.needs_move_location_id is not None:
            continue
        return entry, REASON_DOWN
    return winner, None
