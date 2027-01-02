"""#529 (society S1) -- resident initiative: from starting traits to own goals.

The planner sits behind the existing ``_advance_character`` gates in
``app.actions.lifecycle`` and only ever runs for eligible ordinary residents
(living, ownerless, ``type=npc``, AUTONOMOUS, not a scripted role) while the
presence authority flag is ON. With the flag OFF the legacy utility path is
byte-identical (D4). Owned characters never enter this path.

One decision commits ONE nearest step: a remote action enqueues a MOVE only
and the intended action is retained in the persisted plan, revalidated after
arrival. Plan transitions are logged as ``RESIDENT_PLAN`` events (public
codes only -- never private state, personality or prompts).

ResidentState fields (D1): ``skills`` is read by the planner (the seeded
``crafting`` skill gates CREATIVE_WORK; a missing skill is unknown, never
implicit expertise). ``aspiration`` is the persisted goal frame seeded from
the personality ambition axis -- the planner derives ``goal_key`` from the
chosen activity today, and the frame is the hand-off surface for #531/#533.
``habits``/``mood`` are seeded neutral. Since #533 (society S4) the
``shared_initiative`` habit is learned from repeated agreed-meal
experience (see ``app.characters.resident_experience``); ``mood`` stays
unread. No schema migration was needed. ``plan.reconsider_on`` IS read:
a waiting resident re-evaluates before ``retry_at_game`` when a listed
trigger matches current facts
(critical need, resource/access/skill change -- see ``_context_signature``).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.actions import arbiter
from app.db.models import (
    Character,
    CharacterPersonality,
    CharacterTask,
    Location,
    LocationLink,
    Organization,
    ResidentState,
    WorldEvent,
    WorldObject,
)
from app.events.events import EventType, log_event

RESIDENT_SCHEMA_VERSION = 1
BACKOFF_MINUTES = (15, 30, 60)
# After this many refusals for the same blocked fingerprint the planner
# stops re-committing that activity until the context signature changes
# (changed facts), instead of cycling forever at the capped backoff.
MAX_ATTEMPTS = 3
_RECONSIDER_DEFAULT = [
    "completion", "refusal", "critical_need", "resource_change",
    "access_change", "skill_change",
]

_BASE_CANDIDATES = frozenset(
    {"SLEEP", "EAT", "DRINK", "WORK", "BUY_ITEM", "CREATIVE_WORK"}
)
_GOAL_KEY = {
    "SLEEP": "rest",
    "EAT": "eat",
    "DRINK": "drink",
    "WORK": "work",
    "BUY_ITEM": "acquire_food",
    "CREATIVE_WORK": "craft",
    "SOCIALIZE": "socialize",
    "SHARED_MEAL": "shared_meal",
}
_PLAN_ACTIVE = ("moving", "running", "waiting")
_TASK_TERMINAL = ("completed", "failed", "cancelled")

# #531 (society S5): switchable local AI advice for autonomous decisions.
ADVICE_CONTRACT_VERSION = 1
_ADVICE_ACTIONS = frozenset({"WORK", "SOCIALIZE", "SHARED_MEAL"})


def advice_enabled(settings: Any) -> bool:
    """Explicit opt-in resident capability (default off; D6)."""
    llm = getattr(settings, "llm", None)
    return bool(
        llm is not None
        and getattr(llm, "enabled", False)
        and getattr(llm, "resident_advice_enabled", False)
    )


def _projection_hash(session: Session, world_id: str, character_id: str) -> str:
    from app.social.knowledge import projection_fingerprint

    fp = projection_fingerprint(session, world_id, character_id, character_id)
    return hashlib.sha256(repr(fp).encode("utf-8")).hexdigest()[:16]


def _eligible_evidence_ids(
    session: Session, world_id: str, character_id: str, now: int
) -> List[int]:
    from app.social.knowledge import project_knowledge

    try:
        facts = project_knowledge(
            session, world_id, character_id, character_id,
            purpose="planning", now=now, limit=5, include_event_ids=True)
    except Exception:
        return []
    out: List[int] = []
    for fact in facts:
        for eid in fact.get("event_ids") or []:
            if int(eid) not in out and len(out) < 5:
                out.append(int(eid))
    return out


# ---------- eligibility ----------

def is_scripted_role(session: Session, char: Character) -> bool:
    """Explicit scripted-role exclusion (D4/D6): anything that is not an
    ordinary AUTONOMOUS resident, plus the provisioned pier concierge
    (Anna) by her deterministic provisioning id -- never by name."""
    if getattr(char, "control_mode", None) != "AUTONOMOUS":
        return True
    try:
        from app.simulation.engine import offer_anna_character_id

        if char.id == offer_anna_character_id(char.world_id):
            return True
    except Exception:
        pass
    return False


def is_eligible_resident(
    session: Session, char: Character, settings: Any
) -> bool:
    if not arbiter.flag_enabled(settings):
        return False
    if not char.alive or char.user_id is not None or char.type != "npc":
        return False
    return not is_scripted_role(session, char)


# ---------- state ----------

def get_or_create_state(
    session: Session, char: Character, now: int
) -> ResidentState:
    """Load the resident state row, seeding deterministic dispositions.

    Skills are seeded only from supported deterministic capabilities
    (a craft interest grounds the crafting skill); a missing skill stays
    unknown and is never read as implicit expertise.
    """
    state = session.get(ResidentState, char.id)
    if state is not None:
        return state
    personality = session.get(CharacterPersonality, char.id)
    interests = []
    ambition = 50
    if personality is not None:
        interests = [str(i).strip().lower() for i in (personality.interests or [])]
        ambition = int(personality.ambition)
    skills: Dict[str, Any] = {}
    if any(
        key in text
        for text in interests
        for key in ("craft", "workshop", "wood", "handmade")
    ):
        skills["crafting"] = 1
    aspiration = {
        "key": "prosper" if ambition >= 60 else "sustain",
        "params": {},
        "status": "active",
        "reconsider_on": list(_RECONSIDER_DEFAULT),
    }
    state = ResidentState(
        character_id=char.id,
        schema_version=RESIDENT_SCHEMA_VERSION,
        revision=0,
        updated_game=int(now),
        skills=skills,
        habits={},
        mood={"valence": 50},
        aspiration=aspiration,
        plan=None,
    )
    session.add(state)
    session.flush()
    return state


def _save_plan(state: ResidentState, plan: Optional[Dict[str, Any]], ts: int) -> None:
    state.plan = dict(plan) if plan is not None else None
    state.updated_game = int(ts)


def task_params(task: CharacterTask) -> Dict[str, Any]:
    try:
        params = json.loads(task.parameters or "{}")
    except (TypeError, ValueError):
        return {}
    return params if isinstance(params, dict) else {}


def is_resident_task(task: CharacterTask) -> bool:
    return "resident_plan_id" in task_params(task)


# ---------- small fact helpers ----------

def _community_org(session: Session, world_id: str) -> Optional[Organization]:
    return (
        session.query(Organization)
        .filter_by(world_id=world_id, type="community")
        .first()
    )


def _has_active_task(session: Session, character_id: str) -> bool:
    return (
        session.query(CharacterTask)
        .filter_by(character_id=character_id, status="active")
        .first()
        is not None
    )


def _target_free(
    session: Session, target: Character,
    for_character_id: Optional[str] = None,
) -> bool:
    """A willing free partner: alive ordinary NPC without active work
    (an active IDLE rest does not make a resident busy).

    #532: a planned agreed-meal guest task is already a commitment,
    even before the guest's own advance activates it — unless the
    requester is that agreement's initiator (its own next-decision
    scan must not read its guest as a stranger's busy partner)."""
    if target is None or not target.alive:
        return False
    if target.type != "npc" or target.user_id is not None:
        return False
    if is_scripted_role(session, target):
        return False
    active = (
        session.query(CharacterTask)
        .filter_by(character_id=target.id, status="active")
        .first()
    )
    if active is not None and active.task_type != "IDLE":
        # The requester's own agreed-meal guest, already activated, is
        # likewise not a third-party busy signal for the initiator.
        if not (
            for_character_id is not None
            and active.task_type == "SHARED_MEAL"
            and _is_own_guest_task(session, active, for_character_id)
        ):
            return False
    planned = (
        session.query(CharacterTask)
        .filter_by(character_id=target.id, status="planned")
        .all()
    )
    for task in planned:
        if not _is_guest_task(session, task):
            continue
        if for_character_id is not None and _is_own_guest_task(
                session, task, for_character_id):
            continue
        return False
    return True


def _is_guest_task(session: Session, task: CharacterTask) -> bool:
    """Row-bound guest check (fix round CRITICAL): params never bind."""
    from app.social import resident_proposals as _props

    _bound, role = _props.proposal_role_for_task(session, task)
    return role == "guest"


def _is_own_guest_task(
    session: Session, task: CharacterTask, initiator_id: str
) -> bool:
    """True when this guest task belongs to an agreement initiated by
    ``initiator_id`` (the requester's own guest), bound by live rows."""
    from app.social import resident_proposals as _props

    bound, role = _props.proposal_role_for_task(session, task)
    return (
        role == "guest" and bound is not None
        and bound.initiator_id == initiator_id
    )


def partner_refuses(
    session: Session, world_id: str, char_id: str, target_id: str,
    settings: Any,
) -> bool:
    """#531 D7: completion-time consent recheck for bound actions. The
    partner refuses when directed affection is at/below the configured
    refusal threshold (missing row = initial affection)."""
    if not target_id:
        return False
    from app.db.models import Relationship

    a, b = sorted([char_id, target_id])
    rel = (
        session.query(Relationship)
        .filter_by(world_id=world_id, character_a=a, character_b=b)
        .first()
    )
    # fail_task settlement carries no settings; fall back to the config
    # defaults (SocialConfig) so the reason stays comparable.
    if settings is None:
        from app.config.config import SocialConfig

        _defaults = SocialConfig()
        initial, threshold = (
            _defaults.initial_affection, _defaults.refusal_threshold)
    else:
        initial = settings.social.initial_affection
        threshold = settings.social.refusal_threshold
    affection = rel.affection if rel is not None else initial
    return float(affection) <= float(threshold)


def target_busy_during(
    session: Session, target_id: str, start: int, end: int,
    exclude_task_id: Optional[int] = None,
) -> bool:
    """True when the target held a non-IDLE task overlapping [start, end).

    Window-based (not current-state) so bulk catch-up evaluates busyness
    at the task's own interval, not at the tick's final clock.
    #532 D4: ``exclude_task_id`` removes ONLY the one validated matching
    guest task of an agreed meal — never all meal tasks.
    """
    if not target_id or end <= start:
        return False
    from sqlalchemy import or_

    query = session.query(CharacterTask).filter(
        CharacterTask.character_id == target_id,
        CharacterTask.task_type != "IDLE",
        CharacterTask.status.in_(["active", "completed"]),
        CharacterTask.started_at.isnot(None),
        CharacterTask.started_at < end,
        or_(
            CharacterTask.ends_at.is_(None),
            CharacterTask.ends_at > start,
        ),
    )
    if exclude_task_id is not None:
        query = query.filter(CharacterTask.id != int(exclude_task_id))
    rows = query.limit(1).all()
    return bool(rows)


def proposal_partner_task_id(
    session: Session, task: CharacterTask
) -> Optional[int]:
    """#532 D4: the OTHER task of the validated agreement this task
    belongs to (host <-> guest), else None. Row-bound only (fix round
    CRITICAL): forged params bind nothing."""
    from app.social import resident_proposals as _props

    bound, role = _props.proposal_role_for_task(session, task)
    if bound is None:
        return None
    if role == "guest":
        return bound.host_task_id
    if role == "host":
        return bound.guest_task_id
    return None


def _reason_code_from_validator(reason: Optional[str]) -> str:
    text = str(reason or "")
    if "No food" in text or "food" in text.lower() and "available" in text:
        return "no_food"
    if "water" in text.lower():
        return "no_water"
    if "Insufficient funds" in text:
        return "insufficient_funds"
    if "no food stock" in text.lower():
        return "stock_unavailable"
    if "social" in text.lower() or "target" in text.lower():
        return "partner_unavailable"
    if "wood_pile" in text or "materials" in text.lower():
        return "no_materials"
    return "task_failed"


def _backoff(attempts: int) -> int:
    return BACKOFF_MINUTES[min(max(int(attempts), 0), len(BACKOFF_MINUTES) - 1)]


def _blocked_fingerprint(activity: Optional[str], reason_code: Optional[str]) -> str:
    """The ONE blocked-fingerprint format (activity:reason_code), written
    by every wait/refusal path and compared by every re-decision."""
    return f"{activity or 'none'}:{reason_code or 'no_feasible_action'}"


def _context_signature(
    session: Session, world_id: str, char: Character, settings: Any,
    state: Optional[ResidentState] = None,
    target_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Coarse fact signature of a waiting resident's world.

    Needs are bucketed (25-point bands) so ordinary decay does not look
    like a fact change; resource availability, criticality, location,
    skills and partner freedom are exact. Stored in the plan when a wait
    begins; a later mismatch on a ``reconsider_on`` trigger re-evaluates
    the resident before ``retry_at_game``.
    """
    from app.db.models import CharacterNeeds, ResourceBalance

    needs = session.get(CharacterNeeds, char.id)
    thresholds: Dict[str, Any] = {}
    if settings is not None:
        thresholds = getattr(settings.needs, "critical_thresholds", {}) or {}
    else:
        # fail_task carries no settings; use the config-default thresholds
        # so stored and recomputed signatures stay comparable.
        thresholds = {"hunger": 20.0, "thirst": 20.0, "energy": 10.0}
    buckets: Dict[str, Any] = {}
    critical: Dict[str, Any] = {}
    for key in ("hunger", "thirst", "energy", "social"):
        value = getattr(needs, key, None) if needs is not None else None
        buckets[key] = int(float(value) // 25) if value is not None else None
        threshold = thresholds.get(key)
        critical[key] = bool(
            value is not None and threshold is not None
            and float(value) < float(threshold)
        )

    community = _community_org(session, world_id)
    kitchen = (
        session.query(Location)
        .filter_by(world_id=world_id, type="kitchen")
        .order_by(Location.id)
        .first()
    )
    food_locations = {char.location_id}
    if kitchen is not None:
        food_locations.add(kitchen.id)
    food_query = session.query(WorldObject).filter(
        WorldObject.world_id == world_id,
        WorldObject.location_id.in_(sorted(food_locations)),
        WorldObject.object_type.like("food%"),
        WorldObject.quantity >= 1,
    )
    if community is not None:
        from sqlalchemy import or_

        food_query = food_query.filter(or_(
            WorldObject.owner_character_id == char.id,
            WorldObject.owner_organization_id == community.id,
        ))
    else:
        food_query = food_query.filter(
            WorldObject.owner_character_id == char.id
        )
    food_ok = food_query.first() is not None

    water_ok = False
    if community is not None:
        per_drink = 0.5
        if settings is not None:
            per_drink = settings.economy.water_per_drink
        balance = (
            session.query(ResourceBalance)
            .filter_by(
                world_id=world_id, resource_key="water",
                owner_type="organization", owner_id=str(community.id),
            )
            .first()
        )
        water_ok = balance is not None and balance.quantity >= per_drink

    business = (
        session.query(Organization)
        .filter_by(world_id=world_id, type="business")
        .first()
    )
    shop_ok = False
    if business is not None:
        shop = (
            session.query(Location)
            .filter_by(world_id=world_id, type="shop")
            .order_by(Location.id)
            .first()
        )
        if shop is not None:
            shop_ok = (
                session.query(WorldObject)
                .filter(
                    WorldObject.world_id == world_id,
                    WorldObject.location_id == shop.id,
                    WorldObject.owner_organization_id == business.id,
                    WorldObject.object_type.like("food%"),
                    WorldObject.quantity >= 1,
                )
                .first()
                is not None
            )

    wood_rows = session.query(WorldObject).filter_by(
        world_id=world_id, owner_character_id=char.id,
        object_type="wood_pile",
    ).all()
    wood_ok = sum(row.quantity for row in wood_rows) >= 1

    partner_free: Optional[bool] = None
    if target_id:
        target = session.get(Character, target_id)
        partner_free = bool(
            target is not None
            and _target_free(session, target, for_character_id=char.id)
        )

    skills = state.skills if state is not None else {}
    return {
        "location_id": char.location_id,
        "buckets": buckets,
        "critical": critical,
        "food": food_ok,
        "water": water_ok,
        "shop": shop_ok,
        "wood": wood_ok,
        "skills": [[k, v] for k, v in sorted((skills or {}).items())],
        "partner_free": partner_free,
    }


def _reconsider_triggered(
    plan: Dict[str, Any], stored: Any, current: Dict[str, Any]
) -> bool:
    """True when a ``reconsider_on`` trigger matches the fact change
    between the stored wait signature and the current one."""
    if not isinstance(stored, dict):
        return False
    triggers = plan.get("reconsider_on") or _RECONSIDER_DEFAULT
    if "critical_need" in triggers:
        stored_crit = stored.get("critical") or {}
        for key, is_critical in (current.get("critical") or {}).items():
            if is_critical and not stored_crit.get(key):
                return True
    if "resource_change" in triggers:
        for key in ("food", "water", "shop", "wood", "partner_free"):
            if stored.get(key) != current.get(key):
                return True
    if "access_change" in triggers:
        if stored.get("location_id") != current.get("location_id"):
            return True
    if "skill_change" in triggers:
        if stored.get("skills") != current.get("skills"):
            return True
    return False


def _plan_event(
    session: Session,
    world_id: str,
    char: Character,
    ts: int,
    kind: str,
    plan: Dict[str, Any],
    *,
    task_id: Optional[int] = None,
    reason_code: Optional[str] = None,
    cause_event_id: Optional[int] = None,
    outcome_event_id: Optional[int] = None,
    retry_at_game: Optional[int] = None,
) -> int:
    payload: Dict[str, Any] = {
        "v": 1,
        "kind": kind,
        "plan_id": plan.get("id"),
        "revision": plan.get("revision"),
        "activity": plan.get("activity"),
        "reason_code": reason_code or plan.get("reason_code"),
    }
    if task_id is not None:
        payload["task_id"] = task_id
    if cause_event_id is not None:
        payload["cause_event_id"] = cause_event_id
    if outcome_event_id is not None:
        payload["outcome_event_id"] = outcome_event_id
    if retry_at_game is not None:
        payload["retry_at_game"] = retry_at_game
    return log_event(
        session, world_id, int(ts), EventType.RESIDENT_PLAN,
        actor_id=char.id, location_id=char.location_id, payload=payload,
    )


def _find_task_event_id(
    session: Session, world_id: str, character_id: str, task_id: int
) -> Optional[int]:
    rows = (
        session.query(WorldEvent)
        .filter(
            WorldEvent.world_id == world_id,
            WorldEvent.actor_id == character_id,
            WorldEvent.event_type.in_(
                [EventType.TASK_COMPLETED.value, EventType.TASK_FAILED.value]
            ),
        )
        .order_by(WorldEvent.id.desc())
        .limit(20)
        .all()
    )
    for row in rows:
        try:
            payload = json.loads(row.payload or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("task_id") == task_id:
            return row.id
    return None


# ---------- MOVE route validation (D6) ----------

def validate_move_params(
    session: Session, world_id: str, char: Character, params: Dict[str, Any]
) -> bool:
    """Re-prove a resident MOVE at activation AND at arrival: origin,
    directed edges, summed duration and destination access. An invalid
    arrival is refused without any location change (no teleport)."""
    path = params.get("path")
    if not isinstance(path, list) or len(path) < 2:
        return False
    if path[0] != params.get("from") or path[0] != char.location_id:
        return False
    total = 0
    for a, b in zip(path, path[1:]):
        link = (
            session.query(LocationLink)
            .filter_by(world_id=world_id, from_location_id=a, to_location_id=b)
            .first()
        )
        if link is None:
            return False
        total += int(link.travel_minutes)
    expected = params.get("total_minutes")
    if expected is not None and int(expected) != total:
        return False
    dest = session.get(Location, path[-1])
    if dest is None or dest.world_id != world_id:
        return False
    access = dest.access_level
    if access not in (None, "public") and dest.id != char.home_location_id:
        return False
    return True


# ---------- prerequisite revalidation before gradual restore (D6) ----------

def prerequisite_invalidated(
    session: Session, char: Character, task: CharacterTask, settings: Any
) -> Optional[str]:
    """Reason code when a resident task's facts no longer hold, else None.

    Checked BEFORE any gradual restore interval is applied, so a resident
    never banks recovery for work whose prerequisites have collapsed.
    """
    if not is_resident_task(task):
        return None
    params = task_params(task)
    world_id = char.world_id
    tt = task.task_type
    if tt == "EAT":
        obj = session.get(WorldObject, params.get("object_id"))
        if obj is None or obj.quantity < 1 or obj.location_id != char.location_id:
            return "no_food"
        community = _community_org(session, world_id)
        if obj.owner_character_id == char.id:
            return None
        if community is not None and obj.owner_organization_id == community.id:
            return None
        return "no_food"
    if tt == "DRINK":
        from app.db.models import ResourceBalance

        community = _community_org(session, world_id)
        if community is None:
            return "no_water"
        balance = (
            session.query(ResourceBalance)
            .filter_by(
                world_id=world_id, resource_key="water",
                owner_type="organization", owner_id=str(community.id),
            )
            .first()
        )
        per_drink = 0.5
        if settings is not None:
            per_drink = settings.economy.water_per_drink
        if balance is None or balance.quantity < per_drink:
            return "no_water"
        return None
    if tt == "BUY_ITEM":
        obj = session.get(WorldObject, params.get("object_id"))
        if obj is None or obj.quantity < 1:
            return "stock_unavailable"
        from app.economy import get_balance, open_account

        acc = open_account(session, world_id, "character", char.id)
        if get_balance(session, acc.id) < int(params.get("price", 0)):
            return "insufficient_funds"
        return None
    if tt == "CREATIVE_WORK":
        rows = session.query(WorldObject).filter_by(
            world_id=world_id, owner_character_id=char.id,
            object_type="wood_pile",
        ).all()
        if sum(row.quantity for row in rows) < 1:
            return "no_materials"
        return None
    if tt in ("SOCIALIZE", "SHARED_MEAL"):
        # #532 D3/D4: an agreed-meal GUEST task is occupation only — no
        # prerequisites, no gradual recovery, no effects. The host task
        # owns settlement; proposal failure releases this task.
        if tt == "SHARED_MEAL" and _is_guest_task(session, task):
            return None
        target = session.get(Character, params.get("target_id"))
        if target is None or not target.alive:
            return "partner_unavailable"
        if target.location_id != char.location_id:
            return "partner_unavailable"
        if target_busy_during(
            session, target.id, task.started_at or 0, task.ends_at or 0,
            exclude_task_id=proposal_partner_task_id(session, task),
        ):
            return "partner_busy"
        if partner_refuses(session, world_id, char.id, target.id, settings):
            return "partner_refused"
        if tt == "SHARED_MEAL":
            bindings = params.get("food_bindings")
            if bindings:
                community = _community_org(session, world_id)
                for binding in bindings:
                    row = session.get(WorldObject, binding.get("object_id"))
                    if (
                        row is None
                        or row.quantity < int(binding.get("quantity", 0))
                        or community is None
                        or row.owner_organization_id != community.id
                    ):
                        return "no_food"
            else:
                community = _community_org(session, world_id)
                if community is None:
                    return "no_food"
                rows = session.query(WorldObject).filter(
                    WorldObject.world_id == world_id,
                    WorldObject.location_id == char.location_id,
                    WorldObject.owner_organization_id == community.id,
                    WorldObject.object_type.like("food%"),
                ).all()
                if sum(row.quantity for row in rows) < 2:
                    return "no_food"
        return None
    return None


def _shared_meal_bindings(
    session: Session, world_id: str, kitchen_id: int,
    exclude_character_id: Optional[str] = None,
) -> Optional[list]:
    """Bind exactly 2 community-owned kitchen food units (never player
    stock), in deterministic object-id order.

    #532: units already bound by another resident's planned/active meal
    are unavailable here, so a competing host sees no_food at decision
    time instead of double-binding the same units."""
    community = _community_org(session, world_id)
    if community is None:
        return None
    bound: Dict[int, int] = {}
    live_tasks = (
        session.query(CharacterTask)
        .filter(
            CharacterTask.task_type == "SHARED_MEAL",
            CharacterTask.status.in_(["planned", "active"]),
        )
        .all()
    )
    for live in live_tasks:
        if exclude_character_id is not None \
                and live.character_id == exclude_character_id:
            continue
        for binding in task_params(live).get("food_bindings") or []:
            oid = binding.get("object_id")
            if oid is not None:
                bound[int(oid)] = bound.get(int(oid), 0) + int(
                    binding.get("quantity", 0))
    rows = (
        session.query(WorldObject)
        .filter(
            WorldObject.world_id == world_id,
            WorldObject.location_id == kitchen_id,
            WorldObject.owner_organization_id == community.id,
            WorldObject.object_type.like("food%"),
            WorldObject.quantity >= 1,
        )
        .order_by(WorldObject.id)
        .all()
    )
    bindings = []
    left = 2
    for row in rows:
        if left <= 0:
            break
        available = int(row.quantity) - bound.get(row.id, 0)
        if available <= 0:
            continue
        take = min(available, left)
        bindings.append({"object_id": row.id, "quantity": take})
        left -= take
    return bindings if left == 0 else None


# ---------- #531 feasibility scan (one planner, D1) ----------

def _scan_feasible(
    session: Session, world_id: str, char: Character, ts: int,
    settings: Any, state: ResidentState,
) -> Tuple[List[Tuple[Any, Dict[str, Any]]], Optional[str]]:
    """The S1 feasibility scan extracted as a reusable helper (D1).

    Collects every resident-feasible candidate in rank order with its
    fully bound params; the deterministic winner (incl. shared-meal
    preference) is derived by ``_deterministic_winner`` exactly as the
    inline scan did before. No writes."""
    from app.actions.ranker import rank_candidates

    allowed = set(_BASE_CANDIDATES)
    if getattr(settings.social, "enabled", False):
        allowed |= {"SOCIALIZE", "SHARED_MEAL"}

    feasible: List[Tuple[Any, Dict[str, Any]]] = []
    skip_reason: Optional[str] = None
    meal_no_food = False
    for candidate in rank_candidates(session, world_id, char, ts, settings):
        if candidate.action_type not in allowed:
            continue
        params = dict(candidate.params or {})
        if candidate.needs_move_location_id is not None:
            dest = session.get(Location, candidate.needs_move_location_id)
            if (
                dest is not None
                and dest.access_level not in (None, "public")
                and dest.id != char.home_location_id
            ):
                skip_reason = "route_unavailable"
                continue
        if candidate.action_type == "CREATIVE_WORK":
            skills = state.skills if isinstance(state.skills, dict) else {}
            if not (isinstance(skills.get("crafting"), int) and skills["crafting"] >= 1):
                skip_reason = "no_materials"
                continue
            workshop_id = params.get("workshop_id")
            workshop = session.get(Location, workshop_id) if workshop_id else None
            if workshop is not None and workshop.capacity:
                busy = 0
                for other in session.query(Character).filter_by(
                    world_id=world_id, alive=True, location_id=workshop.id
                ).all():
                    active = (
                        session.query(CharacterTask)
                        .filter_by(
                            character_id=other.id, status="active",
                            task_type="CREATIVE_WORK",
                        )
                        .first()
                    )
                    if active is not None:
                        busy += 1
                if busy >= int(workshop.capacity):
                    skip_reason = "occupied"
                    continue
        elif candidate.action_type == "SOCIALIZE":
            if candidate.needs_move_location_id is not None:
                skip_reason = "partner_unavailable"
                continue
            target = session.get(Character, params.get("target_id"))
            if target is None or target.location_id != char.location_id:
                skip_reason = "partner_unavailable"
                continue
            if not _target_free(session, target, for_character_id=char.id):
                skip_reason = "partner_busy"
                continue
            # #532: the candidate window itself must be free — a
            # historical decision must not overlap the target's agreed
            # meal (completed guest tasks count here, by window).
            _soc_dur = int(settings.actions.SOCIALIZE.duration_minutes)
            if target_busy_during(
                    session, target.id, int(ts), int(ts) + _soc_dur):
                skip_reason = "partner_busy"
                continue
        elif candidate.action_type == "SHARED_MEAL":
            # #532: food availability first (units bound by a competing
            # agreed meal read as no_food, preserving S1 semantics),
            # then the pair/motive cooldown, then partner freedom.
            kitchen_id = candidate.needs_move_location_id or char.location_id
            bindings = _shared_meal_bindings(
                session, world_id, kitchen_id,
                exclude_character_id=char.id)
            if bindings is None:
                skip_reason = "no_food"
                meal_no_food = True
                continue
            target = session.get(Character, params.get("target_id"))
            if target is not None:
                from app.social import resident_proposals as _props532

                if _props532.pair_cooldown_active(
                        session, world_id, char.id, target.id,
                        _props532.KIND_SHARED_MEAL, ts):
                    skip_reason = "partner_refused"
                    continue
            if target is None:
                skip_reason = "partner_busy"
                continue
            if not _target_free(session, target, for_character_id=char.id):
                # #532 D2: a reachable but busy invitee still reaches
                # evaluation (reasoned postpone), so keep the candidate
                # flagged instead of silently filtering it out. The
                # interception in decide() evaluates and falls back.
                params["_target_busy"] = True
                params["food_bindings"] = bindings
                feasible.append((candidate, params))
                continue
            _meal_dur = int(settings.actions.SHARED_MEAL.duration_minutes)
            if target_busy_during(
                    session, target.id, int(ts), int(ts) + _meal_dur):
                skip_reason = "partner_busy"
                continue
            params["food_bindings"] = bindings
        elif candidate.action_type == "EAT":
            obj = session.get(WorldObject, params.get("object_id"))
            community = _community_org(session, world_id)
            if obj is None or not (
                obj.owner_character_id == char.id
                or (community is not None and obj.owner_organization_id == community.id)
            ):
                skip_reason = "no_food"
                continue
        feasible.append((candidate, params))
    # #532: when nothing is feasible and the meal was food-blocked
    # (including food bound by a competing agreed meal), no_food is the
    # honest blocker even if a later candidate reported partner_busy.
    # The meal candidate may not even reach the scan (the validator
    # filters it when kitchen food is gone), so recheck availability
    # directly in that case.
    if not feasible and meal_no_food:
        skip_reason = "no_food"
    elif not feasible and skip_reason == "partner_busy":
        kitchen_loc = (
            session.query(Location)
            .filter_by(world_id=world_id, type="kitchen")
            .order_by(Location.id)
            .first()
        )
        if kitchen_loc is not None and _shared_meal_bindings(
                session, world_id, kitchen_loc.id,
                exclude_character_id=char.id) is None:
            skip_reason = "no_food"
    return feasible, skip_reason


def _deterministic_winner(
    feasible: List[Tuple[Any, Dict[str, Any]]]
) -> Optional[Tuple[Any, Dict[str, Any]]]:
    """S1 precedence preserved: rank winner, except a feasible shared
    meal dominates plain SOCIALIZE (same partner, plus food)."""
    if not feasible:
        return None
    chosen = feasible[0]
    if chosen[0].action_type == "SOCIALIZE" and not chosen[0].critical:
        for entry in feasible:
            if entry[0].action_type == "SHARED_MEAL":
                return entry
    return chosen


def _descriptor_for(candidate: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    target_id = params.get("target_id")
    object_ids: List[int] = []
    if candidate.action_type == "SHARED_MEAL":
        object_ids = [
            int(b["object_id"]) for b in (params.get("food_bindings") or [])
        ]
    return {
        "candidate_id": f"{candidate.action_type}:{target_id or '-'}",
        "intent": candidate.action_type,
        "addressee_id": target_id,
        "goal": _GOAL_KEY.get(candidate.action_type, "sustain"),
        "object_ids": object_ids,
    }


def competing_alternatives(
    feasible: List[Tuple[Any, Dict[str, Any]]]
) -> List[Tuple[Any, Dict[str, Any], Dict[str, Any]]]:
    """#531 D1: genuinely competing noncritical co-located alternatives
    with fully bound prerequisites (WORK / SOCIALIZE / SHARED_MEAL)."""
    out: List[Tuple[Any, Dict[str, Any], Dict[str, Any]]] = []
    seen = set()
    for candidate, params in feasible:
        if candidate.critical or candidate.action_type not in _ADVICE_ACTIONS:
            continue
        if candidate.needs_move_location_id is not None:
            continue
        if candidate.action_type in ("SOCIALIZE", "SHARED_MEAL") \
                and not params.get("target_id"):
            continue
        if candidate.action_type == "SHARED_MEAL" \
                and not params.get("food_bindings"):
            continue
        # #532: a busy-target meal is evaluation-only, never an advice
        # competing candidate.
        if params.get("_target_busy"):
            continue
        descriptor = _descriptor_for(candidate, params)
        key = (descriptor["intent"], descriptor["addressee_id"])
        if key in seen:
            continue
        seen.add(key)
        out.append((candidate, params, descriptor))
        if len(out) >= 3:
            break
    return out


def maybe_prefetch_advice(
    session: Session, world_id: str, char: Character, task: CharacterTask,
    now: int, settings: Any,
) -> Optional[int]:
    """#531 D2: during the final bounded window of a healthy resident
    task, prefetch advice for the NEXT decision. Never waits, never
    replaces active work, never backdates into catch-up."""
    if not advice_enabled(settings):
        return None
    if not is_eligible_resident(session, char, settings):
        return None
    if not is_resident_task(task) or task.status != "active":
        return None
    if task.task_type == "MOVE" or task.ends_at is None:
        return None
    window = int(getattr(settings.llm, "resident_advice_window_minutes", 60))
    remaining = int(task.ends_at) - int(now)
    if remaining <= 0 or remaining > window:
        return None
    if prerequisite_invalidated(session, char, task, settings) is not None:
        return None
    state = session.get(ResidentState, char.id)
    if state is None:
        return None
    feasible, _skip = _scan_feasible(
        session, world_id, char, int(task.ends_at), settings, state)
    competing = competing_alternatives(feasible)
    if len(competing) < 2:
        return None
    from app.ai import gateway as ai_gateway
    from app.ai.transports import llm_config_fingerprint

    candidates = []
    for _cand, params, descriptor in competing:
        entry = dict(descriptor)
        entry["params"] = dict(params)
        candidates.append(entry)
    eligible = _eligible_evidence_ids(session, world_id, char.id, int(now))
    proj_hash = _projection_hash(session, world_id, char.id)
    token_raw = json.dumps({
        "char": char.id, "pred": task.id, "rev": int(state.revision or 0),
        "completion": int(task.ends_at),
        "candidates": [c["candidate_id"] for c in candidates],
        "proj": proj_hash,
    }, sort_keys=True)
    token = hashlib.sha256(token_raw.encode("utf-8")).hexdigest()[:16]
    # Fix round MINOR-5: semantic world revision bound into the contract
    # (latest world event id at prefetch time).
    from sqlalchemy import func as _func

    _max_ev = (
        session.query(_func.max(WorldEvent.id))
        .filter_by(world_id=world_id)
        .scalar()
    )
    semantic_revision = int(_max_ev or 0)
    return ai_gateway.enqueue_resident_advice(
        session, world_id, settings, char.id, int(now),
        predecessor_task_id=int(task.id),
        expected_completion=int(task.ends_at),
        resident_revision=int(state.revision or 0),
        candidates=candidates,
        eligible_evidence_ids=eligible,
        snapshot_token=token,
        projection_hash=proj_hash,
        config_id=llm_config_fingerprint(settings.llm),
        contract_version=ADVICE_CONTRACT_VERSION,
        semantic_world_revision=semantic_revision,
    )


def _expire_advice(session: Session, row: Any, reason: str) -> None:
    """Conditional done->expired transition (exactly-once fence)."""
    result = dict(row.result or {})
    result["advice_state"] = "expired"
    result["skip_reason"] = reason
    session.execute(
        update(type(row))
        .where(type(row).id == row.id, type(row).status == "done")
        .values(status="expired", result=result)
    )
    session.flush()


def _consume_advice(
    session: Session, world_id: str, char: Character, state: ResidentState,
    settings: Any, ts: int,
    feasible: List[Tuple[Any, Dict[str, Any]]],
    predecessor_task: Optional[CharacterTask],
    now: Optional[int] = None,
    winner_critical: bool = False,
) -> Optional[Tuple[Tuple[Any, Dict[str, Any]], int]]:
    """#531 D5: consume matching ready advice exactly once, after full
    revalidation. Returns ((candidate, params), request_id) or None
    (advice expired/cancelled, deterministic replanning follows)."""
    if predecessor_task is None or not advice_enabled(settings):
        return None
    from app.ai.transports import llm_config_fingerprint
    from app.db.models import AiRequest

    rows = (
        session.query(AiRequest)
        .filter_by(
            world_id=world_id, character_id=char.id, task="decide",
            status="done",
        )
        .order_by(AiRequest.id)
        .all()
    )
    row = None
    for cand_row in rows:
        adv = (cand_row.context or {}).get("resident_advice") or {}
        if adv.get("predecessor_task_id") == predecessor_task.id:
            row = cand_row
            break
    if row is None:
        return None
    result = row.result if isinstance(row.result, dict) else {}
    adv = (row.context or {}).get("resident_advice") or {}

    def _fail(reason: str) -> None:
        _expire_advice(session, row, reason)
        return None

    if result.get("advice_state") != "ready":
        return _fail("not_ready")
    # Fix round MAJOR-1: a critical deterministic winner (survival) always
    # outranks advised noncritical candidates.
    if winner_critical:
        return _fail("critical_override")
    # Fix round MAJOR-2: freshness is judged on the fresh clock `now`, and
    # historical/catch-up decisions (ts < now) never consume advice.
    fresh_now = int(now) if now is not None else int(ts)
    if int(ts) < fresh_now:
        return _fail("historical_decision")
    if int(result.get("contract_version") or 0) != ADVICE_CONTRACT_VERSION:
        return _fail("contract_version")
    if result.get("config_id") != llm_config_fingerprint(settings.llm):
        return _fail("profile_switch")
    if int(result.get("resident_revision", -1)) != int(state.revision or 0):
        return _fail("revision_mismatch")
    if fresh_now > int(result.get("deadline", 0)):
        return _fail("expired")
    if predecessor_task.status != "completed":
        return _fail("predecessor_not_completed")
    try:
        current_hash = _projection_hash(session, world_id, char.id)
    except Exception:
        return _fail("projection_error")
    if current_hash != result.get("projection_hash"):
        return _fail("stale_evidence")
    eligible_now = {
        int(x) for x in _eligible_evidence_ids(session, world_id, char.id, ts)
    }
    if any(int(x) not in eligible_now
           for x in (result.get("ground_event_ids") or [])):
        return _fail("stale_evidence")
    # Exact tuple must match a currently feasible competing descriptor;
    # params come from the server scan, never from the reply.
    match = None
    for candidate, params, descriptor in competing_alternatives(feasible):
        if descriptor["candidate_id"] != result.get("candidate_id"):
            continue
        if (
            descriptor["intent"] == result.get("intent")
            and descriptor["addressee_id"] == result.get("addressee_id")
            and descriptor["goal"] == result.get("goal")
            and descriptor["object_ids"] == list(result.get("object_ids") or [])
        ):
            match = (candidate, params)
        break
    if match is None:
        return _fail("candidate_no_longer_feasible")
    # Exactly-once: conditional done->consumed transition in this txn.
    consumed_result = {**result, "advice_state": "consumed"}
    done = session.execute(
        update(AiRequest)
        .where(AiRequest.id == row.id, AiRequest.status == "done")
        .values(status="consumed", result=consumed_result)
    )
    if int(done.rowcount or 0) != 1:
        return None
    session.flush()
    return match, int(row.id)


# ---------- decision ----------

def _new_plan(
    state: ResidentState, char: Character, activity: Optional[str],
    grounded: Dict[str, Any], carry_attempts: int = 0,
) -> Dict[str, Any]:
    state.revision = int(state.revision or 0) + 1
    return {
        "id": f"{char.id}:plan:{state.revision}",
        "revision": state.revision,
        "goal_key": _GOAL_KEY.get(activity or "", "sustain"),
        "activity": activity,
        "grounded_params": dict(grounded or {}),
        "next_step": None,
        "task_id": None,
        "status": "waiting",
        "reason_code": None,
        "trigger": "need",
        "context_revision": state.revision,
        "reconsider_on": list(_RECONSIDER_DEFAULT),
        "attempts": int(carry_attempts),
        "retry_at_game": None,
        "blocked_fingerprint": None,
        "blocked_context": None,
        "decision_event_id": None,
        "outcome_event_id": None,
    }


def _try_agreed_meal(
    session: Session, world_id: str, char: Character,
    state: ResidentState, ts: int, now: int, settings: Any,
    candidate: Any, params: Dict[str, Any],
    habit_reason: Optional[str] = None,
) -> bool:
    """#532 fix round: iterate reachable meal candidates in order.

    The validator's highest-affection target is tried first (even when
    busy, for a reasoned postpone); after a decline/postpone the NEXT
    free ordinary candidate is tried instead of abandoning the meal.
    Scripted roles (Anna) and non-ordinary residents are excluded.
    Historical decisions (ts < now) never create proposals, and one
    outgoing attempt per game hour is enforced at entry."""
    from app.db.models import Relationship as _Rel532
    from app.social import resident_proposals as proposals532

    if int(ts) < int(now):
        return False
    if proposals532.recent_outgoing_attempt(session, world_id, char.id, ts):
        return False
    kitchen = session.get(Location, char.location_id)
    if kitchen is None or kitchen.type != "kitchen":
        return False
    if not params.get("food_bindings"):
        return False
    initial = float(settings.social.initial_affection)

    def _aff(other_id):
        a, b = sorted([char.id, other_id])
        rel = session.query(_Rel532).filter_by(
            world_id=world_id, character_a=a, character_b=b).first()
        return float(rel.affection) if rel is not None else initial

    ordered_ids: List[str] = []
    first_id = params.get("target_id")
    if first_id:
        ordered_ids.append(first_id)
    others = (
        session.query(Character)
        .filter(
            Character.world_id == world_id,
            Character.alive.is_(True),
            Character.location_id == kitchen.id,
            Character.id != char.id,
        )
        .all()
    )
    others.sort(key=lambda c: (-_aff(c.id), c.id))
    ordered_ids.extend(c.id for c in others)
    seen = set()
    for index, guest_id in enumerate(ordered_ids):
        if guest_id in seen:
            continue
        seen.add(guest_id)
        guest = session.get(Character, guest_id)
        if guest is None or guest.id == char.id:
            continue
        if not is_eligible_resident(session, guest, settings):
            continue
        if index > 0 and not _target_free(
                session, guest, for_character_id=char.id):
            continue
        if proposals532.pair_day_proposal_exists(
                session, world_id, char.id, guest.id,
                proposals532.KIND_SHARED_MEAL, ts):
            continue
        if proposals532.pair_cooldown_active(
                session, world_id, char.id, guest.id,
                proposals532.KIND_SHARED_MEAL, ts):
            continue
        if _try_agreed_meal_with(
                session, world_id, char, state, ts, settings,
                candidate, params, guest, habit_reason=habit_reason):
            return True
    return False


def _try_agreed_meal_with(
    session: Session, world_id: str, char: Character,
    state: ResidentState, ts: int, settings: Any,
    candidate: Any, params: Dict[str, Any], guest: Character,
    habit_reason: Optional[str] = None,
) -> bool:
    """#532 D2/D3 pilot: propose a shared meal to one guest and, on
    acceptance, commit both role-tagged SHARED_MEAL tasks (host owns
    consumption/restoration/affection; guest is occupation only) on a
    SHARED interval recorded in the proposal params.

    Returns True only when both tasks were created and both plans saved.
    Any refusal/suppression returns False and ordinary planning resumes.
    """
    from app.actions.lifecycle import _cancel_planned_task, enqueue_task, fail_task
    from app.social import resident_proposals as proposals532

    if guest is None or guest.id == char.id:
        return False
    if not is_eligible_resident(session, guest, settings):
        return False
    if guest.location_id != char.location_id:
        return False
    kitchen = session.get(Location, char.location_id)
    if kitchen is None or kitchen.type != "kitchen":
        return False
    bindings = params.get("food_bindings")
    if not bindings:
        return False
    duration = int(settings.actions.SHARED_MEAL.duration_minutes)
    day_end = (int(ts) // 1440 + 1) * 1440
    if int(ts) + duration > day_end:
        return False
    if proposals532.outstanding_proposal(
            session, world_id, char.id, guest.id,
            proposals532.KIND_SHARED_MEAL, ts) is not None:
        return False
    if proposals532.pair_day_proposal_exists(
            session, world_id, char.id, guest.id,
            proposals532.KIND_SHARED_MEAL, ts):
        return False
    proposal, created = proposals532.create_proposal(
        session, world_id, char.id, guest.id,
        proposals532.KIND_SHARED_MEAL, proposals532.MOTIVE_SHARED_MEAL,
        {"kitchen_id": kitchen.id, "duration_minutes": duration,
         "start_at": int(ts), "ends_at": int(ts) + duration},
        ts, int(ts) + duration + proposals532.ACCEPTED_GRACE_MINUTES)
    if not created:
        return False
    decision, reason_code = proposals532.evaluate_invitee(
        session, world_id, char, guest, ts, settings)
    proposal.decision = decision
    proposal.reason_code = reason_code
    if decision != "accepted":
        proposal.state = decision
        proposal.updated_at = int(ts)
        session.add(proposal)
        session.flush()
        return False

    # Guest first: an active IDLE rest yields to the agreement.
    guest_state = get_or_create_state(session, guest, ts)
    active_guest = (
        session.query(CharacterTask)
        .filter_by(character_id=guest.id, status="active")
        .first()
    )
    if active_guest is not None and active_guest.task_type == "IDLE":
        fail_task(session, world_id, guest, active_guest, ts, "прервано")
    guest_plan = _new_plan(
        guest_state, guest, "SHARED_MEAL",
        {"target_id": char.id, "kitchen_id": kitchen.id})
    guest_params = {
        "target_id": char.id,
        "kitchen_id": kitchen.id,
        "resident_plan_id": guest_plan["id"],
        "resident_revision": guest_plan["revision"],
        "resident_proposal_id": proposal.id,
        "proposal_role": "guest",
    }
    guest_task = enqueue_task(
        session, world_id, guest, "SHARED_MEAL", "need", guest_params,
        ts, settings)
    if guest_task is None:
        guest_state.revision = int(guest_plan["revision"]) - 1
        proposal.state = "failed"
        proposal.reason_code = "task_creation_failed"
        proposal.updated_at = int(ts)
        session.add(proposal)
        session.flush()
        return False

    host_plan = _new_plan(state, char, "SHARED_MEAL", dict(params))
    host_params = dict(params)
    host_params.pop("_target_busy", None)
    host_params["target_id"] = guest.id
    host_params["resident_plan_id"] = host_plan["id"]
    host_params["resident_revision"] = host_plan["revision"]
    host_params["resident_proposal_id"] = proposal.id
    host_params["proposal_role"] = "host"
    host_task = enqueue_task(
        session, world_id, char, "SHARED_MEAL", "need", host_params,
        ts, settings)
    if host_task is None:
        # Both or neither: release the guest task and undo revisions.
        _cancel_planned_task(guest_task, "proposal_failed", ts)
        settle_task_outcome(
            session, world_id, guest, guest_task, "cancelled", ts, settings)
        guest_state.revision = int(guest_plan["revision"]) - 1
        state.revision = int(host_plan["revision"]) - 1
        proposal.state = "failed"
        proposal.reason_code = "task_creation_failed"
        proposal.updated_at = int(ts)
        session.add(proposal)
        session.flush()
        return False

    proposal.state = "accepted"
    proposal.host_task_id = host_task.id
    proposal.guest_task_id = guest_task.id
    proposal.updated_at = int(ts)
    session.add(proposal)
    session.flush()

    guest_plan["status"] = "running"
    guest_plan["next_step"] = "SHARED_MEAL"
    guest_plan["task_id"] = guest_task.id
    guest_plan["decision_event_id"] = _plan_event(
        session, world_id, guest, ts, "decision", guest_plan,
        task_id=guest_task.id)
    _save_plan(guest_state, guest_plan, ts)

    host_plan["status"] = "running"
    host_plan["next_step"] = "SHARED_MEAL"
    host_plan["task_id"] = host_task.id
    host_plan["decision_event_id"] = _plan_event(
        session, world_id, char, ts, "decision", host_plan,
        task_id=host_task.id, reason_code=habit_reason)
    _save_plan(state, host_plan, ts)
    return True


def decide(
    session: Session, world_id: str, char: Character, now: int,
    settings: Any, start_at: int,
) -> Dict[str, bool]:
    """One resident decision. Returns {"handled", "enqueued"}; handled
    False means the caller must keep the legacy path."""
    if not is_eligible_resident(session, char, settings):
        return {"handled": False, "enqueued": False}
    from app.actions.lifecycle import enqueue_task
    from app.world.seed_world import find_path

    state = get_or_create_state(session, char, now)
    # D6: never backdate a new ordinary decision to genesis after late
    # provisioning -- floor at the creation/decision boundary.
    ts = max(int(start_at), min(int(char.created_at or 0), int(now)))
    plan = dict(state.plan) if isinstance(state.plan, dict) else None

    # Reconcile an in-flight plan (restart safety net; terminal hooks
    # normally settle first).
    if plan is not None and plan.get("task_id") is not None:
        task = session.get(CharacterTask, plan["task_id"])
        if task is None:
            plan = None
            _save_plan(state, None, ts)
        elif task.status in _TASK_TERMINAL:
            settle_task_outcome(session, world_id, char, task, task.status, ts, settings)
            plan = dict(state.plan) if isinstance(state.plan, dict) else None
        else:
            return {"handled": True, "enqueued": True}

    # Reconsider triggers (round 2): a waiting resident re-evaluates
    # before retry_at_game when reality changed on a listed trigger
    # (critical need, resource/access/skill change vs the wait signature).
    current_sig = _context_signature(
        session, world_id, char, settings, state,
        target_id=(
            (plan.get("grounded_params") or {}).get("target_id")
            if plan else None
        ),
    )
    if (
        plan is not None
        and plan.get("status") == "waiting"
        and plan.get("retry_at_game") is not None
        and ts < int(plan["retry_at_game"])
        and int(now) < int(plan["retry_at_game"])
        and not _reconsider_triggered(
            plan, plan.get("blocked_context"), current_sig
        )
    ):
        return {"handled": True, "enqueued": False}

    # #532 D6: bounded private invitation to a co-located PRESENT
    # player this resident personally witnessed helping (fail closed).
    # The live-present set comes from the lifecycle runtime seam (the
    # tick's pinned UTC instant); this module never reads presence.
    from app.actions.lifecycle import live_present_player_ids
    from app.social import resident_proposals as _props532

    _props532.maybe_send_player_invitation(
        session, world_id, char, ts, settings,
        present_player_ids=live_present_player_ids(
            session, world_id, char.location_id),
        now=int(now))

    # #533 S4: learn from repeated shared-meal experience before the
    # feasibility scan (never on reads). Habit-local writes only; the
    # state revision is untouched so prefetched advice stays valid.
    from app.characters import resident_experience as _exp533

    _exp533.process_shared_initiative(session, world_id, char, state, ts)
    _habit_level = _exp533.habit_level(state)

    # #531 D1/D2: one feasibility scan; deterministic winner first, then
    # a matching ready advice (fully revalidated) may override it.
    feasible, skip_reason = _scan_feasible(
        session, world_id, char, ts, settings, state
    )
    winner = _deterministic_winner(feasible)

    # #532 D2/D3: pilot agreement — a co-located shared-meal winner goes
    # through a private proposal first. Acceptance commits BOTH role-
    # tagged tasks or neither; refusal returns control to ordinary
    # planning over the remaining feasible candidates.
    # When a ready advice row owns THIS decision (its predecessor is the
    # just-completed plan task), the advice path decides first and the
    # deterministic fallback keeps the ordinary S1 meal semantics.
    _advice_owns_decision = False
    if advice_enabled(settings) and plan is not None \
            and plan.get("task_id") is not None:
        from app.db.models import AiRequest as _AiReq532

        for _arow in session.query(_AiReq532).filter_by(
                world_id=world_id, character_id=char.id, task="decide",
                status="done").all():
            _adv532 = (_arow.context or {}).get("resident_advice") or {}
            if _adv532.get("predecessor_task_id") == plan.get("task_id"):
                _advice_owns_decision = True
                break
    # #533 S4 D4: learned preference over already-feasible noncritical
    # co-located candidates. Advice precedence is preserved: when a
    # ready advice owns this decision the habit does not adjust.
    _habit_reason: Optional[str] = None
    if not _advice_owns_decision and _habit_level != 0:
        winner, _habit_reason = _exp533.adjust_winner(
            feasible, winner, _habit_level)
    _meal_pilot = (
        winner is not None
        and winner[0].action_type == "SHARED_MEAL"
        and candidate_needs_move(winner[0]) is None
        and not _advice_owns_decision
    )
    if (
        _meal_pilot
        and _try_agreed_meal(
            session, world_id, char, state, ts, int(now), settings,
            winner[0], dict(winner[1]), habit_reason=_habit_reason)
    ):
        return {"handled": True, "enqueued": True}
    if _meal_pilot:
        # Unsuccessful invitation -> ordinary planning; the habit did
        # not change the committed choice, so no explanation is emitted.
        _habit_reason = None
        feasible = [
            entry for entry in feasible
            if entry[0].action_type != "SHARED_MEAL"
        ]
        winner = _deterministic_winner(feasible)
    chosen = winner[0] if winner else None
    chosen_params: Dict[str, Any] = dict(winner[1]) if winner else {}
    advice_request_id: Optional[int] = None
    advice_candidate_id: Optional[str] = None
    predecessor_task = None
    if plan is not None and plan.get("task_id") is not None:
        predecessor_task = session.get(CharacterTask, plan["task_id"])
    consumed = _consume_advice(
        session, world_id, char, state, settings, ts, feasible,
        predecessor_task, now=int(now),
        winner_critical=bool(winner is not None and winner[0].critical),
    )
    if consumed is not None:
        (chosen, chosen_params), advice_request_id = consumed
        chosen_params = dict(chosen_params)
        advice_candidate_id = _descriptor_for(chosen, chosen_params)["candidate_id"]
        # Advice owns the committed choice; no habit explanation.
        _habit_reason = None


    # Attempts carry across plans for the same blocked activity so the
    # backoff escalates 15/30/60 instead of resetting every cycle; after
    # MAX_ATTEMPTS the same activity is not re-committed until the
    # context signature changes (changed facts).
    prev_attempts = int(plan.get("attempts") or 0) if plan else 0
    prev_fingerprint = plan.get("blocked_fingerprint") if plan else None
    sig_changed = bool(
        plan is not None
        and plan.get("blocked_context") is not None
        and plan.get("blocked_context") != current_sig
    )
    if chosen is not None and plan is not None and plan.get("status") == "waiting":
        blocked_activity = (prev_fingerprint or "").split(":", 1)[0]
        if (
            blocked_activity == chosen.action_type
            and prev_attempts >= MAX_ATTEMPTS
            and not sig_changed
        ):
            plan["attempts"] = prev_attempts + 1
            plan["retry_at_game"] = max(ts, int(now)) + _backoff(plan["attempts"])
            _save_plan(state, plan, ts)
            return {"handled": True, "enqueued": False}
    carry_attempts = 0
    if plan is not None and not sig_changed:
        blocked_activity = (prev_fingerprint or "").split(":", 1)[0]
        wanted = chosen.action_type if chosen else (plan.get("activity") or "none")
        if blocked_activity == wanted:
            carry_attempts = prev_attempts

    # No specific skip reason means the ranked list was simply empty;
    # keep the previous blocker's reason so the unchanged-facts check
    # below recognizes the same blocker instead of re-emitting events.
    prev_reason = plan.get("reason_code") if plan else None
    fingerprint = _blocked_fingerprint(
        plan.get("activity") if plan else None,
        skip_reason or prev_reason or "no_feasible_action",
    )

    # Unchanged facts after a wait: extend the backoff silently -- an
    # identical blocker must not emit endless decisions (D5/D6).
    if (
        chosen is None
        and plan is not None
        and plan.get("status") == "waiting"
        and prev_fingerprint == fingerprint
    ):
        plan["attempts"] = prev_attempts + 1
        plan["retry_at_game"] = max(ts, int(now)) + _backoff(plan["attempts"])
        _save_plan(state, plan, ts)
        return {"handled": True, "enqueued": False}

    if chosen is None:
        if plan is None:
            plan = _new_plan(state, char, None, {}, carry_attempts=carry_attempts)
        plan["status"] = "waiting"
        plan["reason_code"] = skip_reason or "no_feasible_action"
        plan["blocked_fingerprint"] = fingerprint
        plan["blocked_context"] = current_sig
        plan["attempts"] = int(plan.get("attempts") or 0) + 1
        plan["retry_at_game"] = ts + _backoff(plan["attempts"])
        plan["next_step"] = None
        plan["task_id"] = None
        event_id = _plan_event(
            session, world_id, char, ts, "postponed", plan,
            reason_code=plan["reason_code"],
            retry_at_game=plan["retry_at_game"],
        )
        plan["decision_event_id"] = event_id
        _save_plan(state, plan, ts)
        return {"handled": True, "enqueued": False}

    activity = chosen.action_type
    if candidate_needs_move(chosen) is not None:
        dest = candidate_needs_move(chosen)
        path, total_min = find_path(session, world_id, char.location_id, dest)
        if not path:
            if plan is None:
                plan = _new_plan(
                    state, char, activity, chosen_params,
                    carry_attempts=carry_attempts,
                )
            plan["status"] = "waiting"
            plan["activity"] = activity
            plan["grounded_params"] = dict(chosen_params)
            plan["reason_code"] = "route_unavailable"
            plan["blocked_fingerprint"] = _blocked_fingerprint(
                activity, "route_unavailable"
            )
            plan["blocked_context"] = current_sig
            plan["attempts"] = int(plan.get("attempts") or 0) + 1
            plan["retry_at_game"] = ts + _backoff(plan["attempts"])
            plan["next_step"] = None
            plan["task_id"] = None
            _plan_event(
                session, world_id, char, ts, "refusal", plan,
                reason_code="route_unavailable",
                retry_at_game=plan["retry_at_game"],
            )
            _save_plan(state, plan, ts)
            return {"handled": True, "enqueued": False}
        plan = _new_plan(
            state, char, activity, chosen_params,
            carry_attempts=carry_attempts,
        )
        move_params = {
            "path": path,
            "total_minutes": total_min,
            "from": char.location_id,
            "resident_plan_id": plan["id"],
            "resident_revision": plan["revision"],
            "intended_activity": activity,
            "intended_params": dict(chosen_params),
        }
        task = enqueue_task(
            session, world_id, char, "MOVE", "need", move_params, ts, settings
        )
        if task is None:
            return {"handled": True, "enqueued": False}
        plan["status"] = "moving"
        plan["next_step"] = "MOVE"
        plan["task_id"] = task.id
        plan["decision_event_id"] = _plan_event(
            session, world_id, char, ts, "decision", plan, task_id=task.id,
            reason_code=_habit_reason,
        )
        _save_plan(state, plan, ts)
        return {"handled": True, "enqueued": True}

    plan = _new_plan(
        state, char, activity, chosen_params,
        carry_attempts=carry_attempts,
    )
    task_params = dict(chosen_params)
    task_params["resident_plan_id"] = plan["id"]
    task_params["resident_revision"] = plan["revision"]
    if advice_request_id is not None:
        # #531 D5: task/plan linkage recorded together with consumption.
        task_params["resident_advice_request_id"] = advice_request_id
        task_params["resident_advice_candidate_id"] = advice_candidate_id
        plan["advice_request_id"] = advice_request_id
        plan["advice_candidate_id"] = advice_candidate_id
    task = enqueue_task(
        session, world_id, char, activity, "need", task_params, ts, settings
    )
    if task is None:
        if advice_request_id is not None:
            # Fix round MINOR-4: no task, no consumption — revert the
            # advice to ready (retry/expire later) and undo the plan
            # revision bump (_new_plan already incremented it).
            from app.db.models import AiRequest

            _adv_row = session.get(AiRequest, advice_request_id)
            if _adv_row is not None and _adv_row.status == "consumed":
                _reverted = dict(_adv_row.result or {})
                _reverted.pop("task_id", None)
                _reverted.pop("plan_id", None)
                _reverted["advice_state"] = "ready"
                session.execute(
                    update(AiRequest)
                    .where(
                        AiRequest.id == advice_request_id,
                        AiRequest.status == "consumed",
                    )
                    .values(status="done", result=_reverted)
                )
                session.flush()
            state.revision = int(plan["revision"]) - 1
        return {"handled": True, "enqueued": False}
    if advice_request_id is not None:
        from app.db.models import AiRequest

        _adv_row = session.get(AiRequest, advice_request_id)
        if _adv_row is not None and isinstance(_adv_row.result, dict):
            _adv_row.result = {
                **_adv_row.result,
                "task_id": task.id,
                "plan_id": plan["id"],
            }
            session.flush()
    plan["status"] = "running"
    plan["next_step"] = activity
    plan["task_id"] = task.id
    plan["decision_event_id"] = _plan_event(
        session, world_id, char, ts, "decision", plan, task_id=task.id,
        reason_code=_habit_reason,
    )
    _save_plan(state, plan, ts)
    return {"handled": True, "enqueued": True}


def candidate_needs_move(candidate: Any) -> Optional[int]:
    return candidate.needs_move_location_id


# ---------- settlement ----------

def _wait_after_refusal(
    session: Session, world_id: str, char: Character, state: ResidentState,
    plan: Dict[str, Any], ts: int, reason_code: str,
    cause_event_id: Optional[int], settings: Any = None,
) -> None:
    plan["status"] = "waiting"
    plan["reason_code"] = reason_code
    plan["blocked_fingerprint"] = _blocked_fingerprint(
        plan.get("activity"), reason_code
    )
    plan["blocked_context"] = _context_signature(
        session, world_id, char, settings, state,
        target_id=(plan.get("grounded_params") or {}).get("target_id"),
    )
    plan["attempts"] = int(plan.get("attempts") or 0) + 1
    plan["retry_at_game"] = int(ts) + _backoff(plan["attempts"])
    plan["next_step"] = None
    _plan_event(
        session, world_id, char, ts, "refusal", plan,
        task_id=plan.get("task_id"), reason_code=reason_code,
        cause_event_id=cause_event_id,
        retry_at_game=plan["retry_at_game"],
    )
    _save_plan(state, plan, ts)


def settle_task_outcome(
    session: Session, world_id: str, char: Character, task: CharacterTask,
    outcome: str, ts: int, settings: Any,
) -> None:
    """Settle the resident plan linked to a terminal task, exactly once.

    A completed MOVE revalidates the intended action at the arrival
    location before the next step is committed; anything else settles the
    plan as completed or waiting-with-backoff. Never re-enqueues a
    terminal task.
    """
    params = task_params(task)
    plan_id = params.get("resident_plan_id")
    if not plan_id:
        return
    state = session.get(ResidentState, char.id)
    if state is None or not isinstance(state.plan, dict):
        return
    plan = dict(state.plan)
    if plan.get("id") != plan_id or plan.get("task_id") != task.id:
        return
    if plan.get("outcome_event_id") is not None and plan.get("status") in (
        "completed", "refused",
    ):
        return
    # Already settled as a refusal wait for this exact task (the terminal
    # hook ran; a later reconcile must not settle it a second time).
    if plan.get("status") == "waiting" and plan.get("task_id") == task.id:
        return
    cause_id = _find_task_event_id(session, world_id, char.id, task.id)

    if task.task_type == "MOVE" and outcome == "completed":
        from app.actions.lifecycle import enqueue_task
        from app.actions.validators import validate

        intended = params.get("intended_activity")
        intended_params = params.get("intended_params") or {}
        ok, reason, needs_move, validated = validate(
            session, world_id, char, intended, int(ts), settings,
            params=dict(intended_params),
        )
        if ok and needs_move is None and intended:
            new_params = dict(intended_params)
            new_params.update(validated or {})
            if intended == "SHARED_MEAL":
                # #532 D4: the pair/motive cooldown is revalidated at
                # MOVE arrival, not only in the feasibility scan.
                _meal_target = session.get(
                    Character, intended_params.get("target_id"))
                if _meal_target is not None:
                    from app.social import resident_proposals as _props532b

                    if _props532b.pair_cooldown_active(
                            session, world_id, char.id, _meal_target.id,
                            _props532b.KIND_SHARED_MEAL, int(ts)):
                        _wait_after_refusal(
                            session, world_id, char, state, plan, ts,
                            "partner_refused", cause_id, settings,
                        )
                        return
                bindings = _shared_meal_bindings(
                    session, world_id, char.location_id,
                    exclude_character_id=char.id,
                )
                if bindings is None:
                    _wait_after_refusal(
                        session, world_id, char, state, plan, ts,
                        "no_food", cause_id, settings,
                    )
                    return
                new_params["food_bindings"] = bindings
            if intended == "SOCIALIZE":
                target = session.get(Character, new_params.get("target_id"))
                if target is None or target.location_id != char.location_id:
                    _wait_after_refusal(
                        session, world_id, char, state, plan, ts,
                        "partner_unavailable", cause_id, settings,
                    )
                    return
                if not _target_free(
                        session, target, for_character_id=char.id):
                    _wait_after_refusal(
                        session, world_id, char, state, plan, ts,
                        "partner_busy", cause_id, settings,
                    )
                    return
            new_params["resident_plan_id"] = plan_id
            new_params["resident_revision"] = plan.get("revision")
            new_task = enqueue_task(
                session, world_id, char, intended, "need", new_params,
                int(ts), settings,
            )
            if new_task is not None:
                plan["status"] = "running"
                plan["next_step"] = intended
                plan["task_id"] = new_task.id
                plan["grounded_params"] = dict(new_params)
                plan["reason_code"] = None
                _plan_event(
                    session, world_id, char, ts, "step_result", plan,
                    task_id=task.id, cause_event_id=cause_id,
                    outcome_event_id=cause_id,
                )
                _save_plan(state, plan, ts)
                return
        _wait_after_refusal(
            session, world_id, char, state, plan, ts,
            _reason_code_from_validator(reason), cause_id, settings,
        )
        return

    if outcome == "completed":
        plan["status"] = "completed"
        plan["outcome_event_id"] = cause_id
        plan["next_step"] = None
        plan["retry_at_game"] = None
        _plan_event(
            session, world_id, char, ts, "step_result", plan,
            task_id=task.id, cause_event_id=cause_id,
            outcome_event_id=cause_id,
        )
        _save_plan(state, plan, ts)
        return

    if task.task_type == "MOVE":
        reason_code = "route_unavailable"
    else:
        reason_code = (
            prerequisite_invalidated(session, char, task, settings)
            or "task_failed"
        )
    _wait_after_refusal(
        session, world_id, char, state, plan, ts, reason_code, cause_id,
        settings,
    )


def settle_dead_plans(
    session: Session, world_id: str, ts: int, settings: Any
) -> None:
    """Death settles resident plans (D5): no plan outlives its resident."""
    rows = (
        session.query(ResidentState)
        .join(Character, ResidentState.character_id == Character.id)
        .filter(Character.world_id == world_id, Character.alive.is_(False))
        .all()
    )
    for state in rows:
        plan = state.plan
        if not isinstance(plan, dict) or plan.get("status") not in _PLAN_ACTIVE:
            continue
        char = session.get(Character, state.character_id)
        if char is None:
            continue
        plan = dict(plan)
        plan["status"] = "refused"
        plan["reason_code"] = "dead"
        plan["next_step"] = None
        _plan_event(
            session, world_id, char, ts, "refusal", plan,
            task_id=plan.get("task_id"), reason_code="dead",
        )
        _save_plan(state, plan, ts)


# ---------- public projection (D7) ----------

def project_activities(
    session: Session, world_id: str, location_id: int
) -> list:
    """Read-only visible-resident activity projection for one location.

    Restricted to planner-managed residents (a ResidentState row exists)
    and to the exact D7 shape -- no extra keys.
    """
    chars = (
        session.query(Character)
        .filter_by(
            world_id=world_id, location_id=location_id, alive=True, type="npc",
        )
        .order_by(Character.id)
        .all()
    )
    entries = []
    for char in chars:
        state = session.get(ResidentState, char.id)
        if state is None:
            continue
        plan = state.plan if isinstance(state.plan, dict) else None
        task = (
            session.query(CharacterTask)
            .filter_by(character_id=char.id, status="active")
            .first()
        )
        if task is None:
            task = (
                session.query(CharacterTask)
                .filter_by(character_id=char.id, status="planned")
                .order_by(CharacterTask.id)
                .first()
            )
        plan_active = plan is not None and plan.get("status") in _PLAN_ACTIVE
        if task is None and not plan_active:
            continue
        if task is not None:
            activity = task.task_type
            if task.status == "active":
                phase = "moving" if activity == "MOVE" else "running"
            else:
                phase = "planned"
        else:
            activity = plan.get("activity")
            phase = "waiting"
        entry: Dict[str, Any] = {
            "character_id": char.id,
            "location_id": char.location_id,
            "activity": activity,
            "phase": phase,
        }
        if phase == "waiting" and plan is not None and plan.get("reason_code"):
            entry["public_reason_code"] = plan["reason_code"]
        if task is not None and task.ends_at is not None:
            entry["until_game"] = task.ends_at
        elif plan is not None and plan.get("retry_at_game") is not None:
            entry["until_game"] = plan["retry_at_game"]
        if plan is not None and plan.get("status") in ("completed", "refused"):
            entry["last_result"] = plan["status"]
        entries.append(entry)
    return entries
