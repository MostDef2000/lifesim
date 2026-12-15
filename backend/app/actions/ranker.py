"""#401 W2-C -- one pure Tier-0 candidate ranker.

The ranker is the single decision core shared by the offline tick (through
``utility.choose_action``) and online proposals/warnings (``lifecycle`` while
the owner is PRESENT). It is a pure function of persisted facts:

* no network, LLM, RNG, wall clock or ``uuid4``;
* no writes and no commits -- it only reads through the given session;
* the output is explicitly ordered (score desc, then registry order), so
  identical facts and weights always produce an identical list, whatever
  order the database returned rows in.

Scoring order (spec 033 R7):

1. hard feasibility from the existing registry validators (MOVE is never a
   candidate -- it stays a precondition of the action that needs it);
2. critical needs: a candidate that answers a need below its configured
   ``needs.critical_thresholds`` value receives the survival bonus, so it
   outranks every non-critical candidate even when that one has a higher raw
   need score (M04);
3. bounded need term ``utility.weights[need] * (100 - need)``;
4. personality/interest affinity -- a small, clamped nudge that can only
   flip close calls, never survival;
5. the action's base utility weight.

Every candidate records the verifiable facts behind it (``reason``), the
weights version and a semantic ``dedup_key``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.config.config import Settings
from app.db.models import Character, CharacterNeeds, CharacterPersonality

# Version of the scoring weights; recorded on every candidate.
RANKER_WEIGHTS_VERSION = 1

# Survival-first bonus for a critical need. Bounded need terms cannot reach
# it: need values live in [0, 100] and each action scores at most one need
# term, so the bonus always dominates.
CRITICAL_BONUS = 1000.0

# Personality/interest affinities are deliberately small: they shape close
# calls only (the pinned SLEEP/SOCIALIZE baseline gap is 0.2 points).
SOCIABILITY_AFFINITY = 1.0  # * (sociability - 50) / 100, so within [-0.5, 0.5]
INTEREST_AFFINITY = 0.25
MAX_AFFINITY = 0.75

# Which need each action answers (need term + criticality).
_ACTION_NEED: Dict[str, str] = {
    "SLEEP": "energy",
    "EAT": "hunger",
    "DRINK": "thirst",
    "BUY_ITEM": "hunger",
    "SOCIALIZE": "social",
}

# Free-form personality interests that nudge an action, matched as
# substrings of the lower-cased interest.
_INTEREST_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "SLEEP": ("rest", "sleep", "home", "comfort"),
    "EAT": ("food", "cooking"),
    "DRINK": ("water", "health"),
    "WORK": ("work", "career", "money"),
    "SOCIALIZE": ("communication", "social", "people", "friends"),
}


@dataclass(frozen=True)
class RankedCandidate:
    """One feasible action with its deterministic, explained score."""

    action_type: str
    params: Dict[str, Any]
    score: float
    reason: str
    needs_move_location_id: Optional[int]
    critical: bool
    dedup_key: str
    weights_version: int


def _need_facts(
    settings: Settings, action_type: str, needs: CharacterNeeds
) -> Tuple[Optional[str], Optional[float], Optional[float], bool]:
    """(need key, value, critical threshold, below it?) for one action."""
    need_key = _ACTION_NEED.get(action_type)
    if need_key is None:
        return None, None, None, False
    need_value = float(getattr(needs, need_key))
    threshold = settings.needs.critical_thresholds.get(need_key)
    threshold_value = float(threshold) if threshold is not None else None
    critical = threshold_value is not None and need_value < threshold_value
    return need_key, need_value, threshold_value, critical


def _base_weight(settings: Settings, action_type: str) -> float:
    action = getattr(settings.actions, action_type, None)
    return float(action.base_utility_weight) if action is not None else 0.0


def _affinity(
    action_type: str, personality: Optional[CharacterPersonality]
) -> float:
    """Bounded personality/interest nudge; never survival-sized."""
    if personality is None:
        return 0.0
    total = 0.0
    if action_type == "SOCIALIZE":
        total += (
            (float(personality.sociability) - 50.0) / 100.0
        ) * SOCIABILITY_AFFINITY
    keywords = _INTEREST_KEYWORDS.get(action_type, ())
    for interest in personality.interests or ():
        text = str(interest).strip().lower()
        if any(keyword in text for keyword in keywords):
            total += INTEREST_AFFINITY
    return max(-MAX_AFFINITY, min(MAX_AFFINITY, total))


def _score(
    settings: Settings,
    action_type: str,
    needs: CharacterNeeds,
    personality: Optional[CharacterPersonality],
    need_key: Optional[str],
    need_value: Optional[float],
    critical: bool,
) -> float:
    score = _base_weight(settings, action_type)
    if need_key is not None and need_value is not None:
        weight = float(getattr(settings.utility.weights, need_key, 0.0))
        score += weight * (100.0 - need_value)
    score += _affinity(action_type, personality)
    if critical:
        score += CRITICAL_BONUS
    return score


def _reason(
    action_type: str,
    feasibility: Optional[str],
    need_key: Optional[str],
    need_value: Optional[float],
    threshold: Optional[float],
    critical: bool,
    score: float,
) -> str:
    """Verifiable facts only: feasibility note, need values and the score."""
    parts = [f"{action_type} feasible"]
    if feasibility:
        parts.append(str(feasibility))
    if need_key is not None and need_value is not None:
        parts.append(f"{need_key}={need_value:.3f}")
        if threshold is not None:
            relation = "below" if critical else "at/above"
            parts.append(f"{relation} critical threshold {threshold:.3f}")
    parts.append(f"score={score:.6f}")
    return "; ".join(parts)


def _dedup_key(
    action_type: str, params: Dict[str, Any], needs_move: Optional[int]
) -> str:
    """Semantic identity: same action, target and move precondition."""
    payload = json.dumps(
        params or {}, sort_keys=True, separators=(",", ":"), default=str
    )
    move = "-" if needs_move is None else str(int(needs_move))
    return f"{action_type}@{move}:{payload}"


def rank_candidates(
    session: Session,
    world_id: str,
    character: Character,
    timestamp: int,
    settings: Settings,
) -> List[RankedCandidate]:
    """Rank the feasible candidates of one character, deterministically.

    Pure Tier-0: reads persisted facts through ``session`` only. Never
    writes, commits, calls the LLM or touches RNG/clock/network.
    """
    from app.actions.registry import ACTION_REGISTRY
    from app.actions.validators import validate

    needs = session.query(CharacterNeeds).filter_by(
        character_id=character.id
    ).one()
    personality = session.get(CharacterPersonality, character.id)
    ctx: Dict[str, Any] = {}
    ordered: List[Tuple[int, RankedCandidate]] = []

    for order, action_def in enumerate(ACTION_REGISTRY):
        action_type = action_def.name
        # MOVE is only a precondition, never a candidate.
        if action_type == "MOVE":
            continue
        ok, feasibility, needs_move, params = validate(
            session, world_id, character, action_type, timestamp, settings,
            needs=needs, ctx=ctx,
        )
        if not ok:
            continue
        params = dict(params or {})
        need_key, need_value, threshold, critical = _need_facts(
            settings, action_type, needs
        )
        score = _score(
            settings, action_type, needs, personality,
            need_key, need_value, critical,
        )
        ordered.append((
            order,
            RankedCandidate(
                action_type=action_type,
                params=params,
                score=score,
                reason=_reason(
                    action_type, feasibility, need_key, need_value,
                    threshold, critical, score,
                ),
                needs_move_location_id=needs_move,
                critical=critical,
                dedup_key=_dedup_key(action_type, params, needs_move),
                weights_version=RANKER_WEIGHTS_VERSION,
            ),
        ))

    # Explicit order: score desc, then registry order. Never the implicit
    # row order of any query used above.
    ordered.sort(key=lambda pair: (-pair[1].score, pair[0]))
    return [candidate for _order, candidate in ordered]
