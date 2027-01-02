"""M4 prompt context builder (SPEC §54): only bounded per-character fields,
never the whole database (constitution П1 + §54).
"""
import json
from typing import Dict, List, Optional

from sqlalchemy.orm import Session

from app.actions import arbiter
from app.ai.memory import select_memories
from app.ai.transports import character_identity
from app.db.models import (
    Character,
    CharacterNeeds,
    CharacterTask,
    CharacterTrait,
    Relationship,
)


def nearby_character_ids(session: Session, world_id: str, character_id: str,
                         limit: int = 5) -> List[str]:
    me = session.query(Character).filter_by(
        world_id=world_id, id=character_id).first()
    if me is None or not me.alive:
        return []
    rows = (
        session.query(Character)
        .filter(
            Character.world_id == world_id,
            Character.id != character_id,
            Character.location_id == me.location_id,
            Character.alive.is_(True),
        )
        .order_by(Character.id)
        .limit(limit)
        .all()
    )
    return [c.id for c in rows]


def important_relationships(session: Session, world_id: str,
                            character_id: str, limit: int = 3) -> List[Dict]:
    rows = (
        session.query(Relationship)
        .filter(
            Relationship.world_id == world_id,
            (Relationship.character_a == character_id)
            | (Relationship.character_b == character_id),
        )
        .all()
    )
    pairs = []
    for r in rows:
        other = (r.character_b if r.character_a == character_id
                 else r.character_a)
        pairs.append((abs(r.affection), other, r.affection))
    pairs.sort(key=lambda p: (-p[0], p[1]))
    return [{"character_id": other, "affection": aff}
            for _, other, aff in pairs[:limit]]


def _needs_line(session: Session, character_id: str) -> str:
    n = session.query(CharacterNeeds).filter_by(
        character_id=character_id).first()
    if n is None:
        return "needs: unknown"
    fields = {
        k: getattr(n, k)
        for k in ("hunger", "energy", "hygiene", "social", "fun")
        if hasattr(n, k)
    }
    lowest = sorted(fields.items(), key=lambda kv: kv[1])[:2]
    return "needs: " + ", ".join(f"{k}={v:.0f}" for k, v in lowest)


def _goal_line(session: Session, character_id: str,
               legacy_blocked: bool = False) -> str:
    """#399 PR4 A3b-2 (C5): current task line.

    Flag OFF keeps the legacy selection (newest ``STARTED``). Flag ON treats
    legacy ``STARTED``/``queued`` rows as non-actionable and reports the
    currently ``active`` task instead (or none) — it never selects a legacy
    row as the AI's current task.
    """
    query = session.query(CharacterTask).filter_by(character_id=character_id)
    if legacy_blocked:
        query = query.filter(CharacterTask.status == "active")
    else:
        query = query.filter(CharacterTask.status == "STARTED")
    task = query.order_by(CharacterTask.id.desc()).first()
    return f"current_task: {task.task_type}" if task else "current_task: none"


def _traits_line(session: Session, character_id: str) -> str:
    rows = session.query(CharacterTrait).filter_by(
        character_id=character_id).all()
    parts = [f"{r.trait_key}={r.value}" for r in rows]
    return "personality: " + (", ".join(parts) if parts else "unknown")


def roles_prompt_fragment(session: Session, character_id: str,
                          limit: int = 5) -> Optional[str]:
    """#61 v2: the character's own social roles as one prompt line.

    Roles are derived on read from authoritative rows only
    (app.social.roles.derive_roles — no LLM, no writes). Visibility: the
    derived set IS the public set — derive-on-read roles are public facts
    by construction (an unreported crime is a secret fact and never grants
    a role; roles.py has no visibility field), i.e. exactly what
    GET /characters/{cid}/roles returns (app.py mirrors derive_roles
    unfiltered). The decision prompt uses the character's own roles
    (self-view), bounded to `limit` titles. Returns None when the character
    derives no roles — callers then keep the prompt byte-identical.
    """
    from app.social.roles import derive_roles

    char = session.get(Character, character_id)
    if char is None:
        return None
    titles = [str(r.get("title", "")) for r in
              derive_roles(session, char.world_id, character_id)]
    titles = [t for t in titles if t][:limit]
    if not titles:
        return None
    return "roles: " + ", ".join(titles)


def build_decision_prompt(session: Session, world_id: str, character_id: str,
                          settings, event_type: str,
                          now: int = 0) -> Dict:
    """Returns {prompt, available_actions, nearby}. Available actions follow
    the M4 catalog: `socialize_with` requires at least one nearby alive
    character (spec R7)."""
    me = session.query(Character).filter_by(
        world_id=world_id, id=character_id).first()
    nearby = nearby_character_ids(session, world_id, character_id)
    recent = select_memories(session, world_id, character_id,
                             settings.llm.memory.top_k, now)

    available_actions: List[str] = ["socialize_with"] if nearby else []
    identity = character_identity(session, character_id)
    location = me.location_id if me else None

    lines = [f"identity: {identity}"]
    # #61 v2: social roles as world-perceived context, directly after the
    # identity line. Omitted when the character derives no roles — the
    # prompt stays byte-identical to the pre-roles builder output then.
    roles_line = roles_prompt_fragment(session, character_id)
    if roles_line is not None:
        lines.append(roles_line)
    lines += [
        _traits_line(session, character_id),
        _needs_line(session, character_id),
        _goal_line(
            session, character_id, legacy_blocked=arbiter.flag_enabled(settings)
        ),
        f"current_location: {location}",
        f"nearby_characters: {json.dumps(nearby)}",
        "important_relationships: "
        + json.dumps(important_relationships(session, world_id, character_id)),
        "recent_memories: "
        + json.dumps([m.summary for m in recent]),
        f"current_event: {event_type}",
        f"available_actions: {json.dumps(available_actions)}",
        "",
        "Decide the next action. The \"reason\" must be written in Russian. "
        "Reply with strict JSON: "
        '{"decision": str, "target_character_id": str|null, '
        '"confidence": float, "reason": str}',
    ]
    return {
        "prompt": "\n".join(lines),
        "available_actions": available_actions,
        "nearby": nearby,
    }


def build_resident_advice_prompt(session: Session, world_id: str,
                                 character_id: str, settings,
                                 advice: Dict, now: int = 0) -> Dict:
    """#531 D3: resident-specific bounded advice builder (NOT the legacy
    free-form decision prompt). Input is the versioned contract stored in
    the request context: <=3 grounded descriptors, <=5 permitted knowledge
    facts + eligible evidence IDs. Quantities/costs/params come only from
    the server descriptors; the reply carries no reasoning prose."""
    from app.social.knowledge import project_knowledge

    candidates = list(advice.get("candidates") or [])[:3]
    descriptors = [{
        "candidate_id": c.get("candidate_id"),
        "intent": c.get("intent"),
        "addressee_id": c.get("addressee_id"),
        "goal": c.get("goal"),
        "object_ids": list(c.get("object_ids") or []),
    } for c in candidates]
    try:
        facts = project_knowledge(
            session, world_id, character_id, character_id,
            purpose="planning", now=now, limit=5, include_event_ids=True)
    except Exception:
        facts = []
    eligible: List[int] = []
    for fact in facts[:5]:
        for eid in fact.get("event_ids") or []:
            if int(eid) not in eligible and len(eligible) < 5:
                eligible.append(int(eid))
    # Stored eligible IDs (bound at enqueue) win when present; the fresh
    # projection above only narrows them (fail closed on stale evidence).
    stored = advice.get("eligible_evidence_ids")
    if stored is not None:
        eligible = [e for e in eligible if int(e) in {int(x) for x in stored}]
    # Fix round MINOR-5: semantic world revision + own aspiration/goal
    # codes are part of the bounded contract input.
    from app.db.models import ResidentState

    _state = session.get(ResidentState, character_id)
    _aspiration = (
        _state.aspiration if _state is not None
        and isinstance(_state.aspiration, dict) else {}
    )
    _goal_codes = sorted({
        str(c.get("goal")) for c in descriptors if c.get("goal")
    } | ({str(_aspiration.get("key"))} if _aspiration.get("key") else set()))
    request = {
        "contract_version": advice.get("contract_version", 1),
        "snapshot_token": advice.get("snapshot_token"),
        "semantic_world_revision": advice.get("semantic_world_revision", 0),
        "game_timestamp": int(now),
        "aspiration_key": _aspiration.get("key"),
        "goal_codes": _goal_codes,
        "candidates": descriptors,
        "knowledge_facts": [f.get("summary") for f in facts[:5]],
        "eligible_evidence_ids": eligible,
    }
    prompt = (
        "resident_advice_request: " + json.dumps(request, sort_keys=True)
        + "\nChoose exactly one candidate by candidate_id. Reply with "
        "strict JSON: {\"candidate_id\": str, \"intent\": str, "
        "\"addressee_id\": str|null, \"goal\": str, "
        "\"object_ids\": [int], \"ground_event_ids\": [int], "
        "\"confidence\": float}"
    )
    return {
        "prompt": prompt,
        "resident_candidates": descriptors,
        "eligible_evidence_ids": eligible,
        "contract_version": request["contract_version"],
        "semantic_world_revision": request["semantic_world_revision"],
        "aspiration_key": request["aspiration_key"],
        "goal_codes": request["goal_codes"],
    }


def build_dialogue_prompt(session: Session, world_id: str, character_id: str,
                          messages: List[Dict]) -> str:
    identity = character_identity(session, character_id)
    history = "\n".join(
        f"{m.get('role', 'user')}: {m.get('content', '')}" for m in messages
    )
    return (
        f"identity: {identity}\n"
        f"conversation:\n{history}\n\n"
        "Reply as this character with strict JSON: "
        '{"reply": str, "intent": str|null, "confidence": float}'
    )


def build_summarize_prompt(summaries: List[str]) -> str:
    return (
        "recent_memories:\n"
        + "\n".join(f"- {s}" for s in summaries)
        + "\n\nSummarize into one line. Reply with strict JSON: "
        '{"summary": str}'
    )
