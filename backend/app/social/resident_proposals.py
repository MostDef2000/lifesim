"""#532 (society S3): private resident proposals and agreements.

One bounded invitation and one response per proposal; no recursive
negotiation. Proposal contents are strictly private (never a world-event
payload). NPC pilot: a shared meal at the public kitchen between two
ordinary autonomous residents. Player pilot: a nonbinding invitation to
discuss, delivered through the existing inbox projection only.
"""

from __future__ import annotations

import json

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import Character, CharacterTask, ResidentProposal

KIND_SHARED_MEAL = "shared_meal"
KIND_PLAYER_CONTACT = "player_contact"
MOTIVE_SHARED_MEAL = "shared_meal"
MOTIVE_WITNESSED_UNLOAD = "witnessed_unload"

PLAYER_INVITE_TTL_MINUTES = 120
# Accepted agreements get the meal window plus a grace tail; expiry only
# ever applies to unstarted work (see expire_and_settle).
ACCEPTED_GRACE_MINUTES = 120

_LIVE_STATES = ("offered", "accepted", "running")


def game_day(ts: int) -> int:
    return int(ts) // 1440


def _pair_filter(query, a_id, b_id):
    from sqlalchemy import or_

    return query.filter(or_(
        (ResidentProposal.initiator_id == a_id)
        & (ResidentProposal.recipient_id == b_id),
        (ResidentProposal.initiator_id == b_id)
        & (ResidentProposal.recipient_id == a_id),
    ))


def pair_cooldown_active(session: Session, world_id, a_id, b_id, kind,
                         ts) -> bool:
    """A declined/postponed proposal for this pair+kind today cools the
    pair/motive down for the rest of the game day (either direction)."""
    if not a_id or not b_id or a_id == b_id:
        return False
    q = _pair_filter(
        session.query(ResidentProposal.id).filter_by(
            world_id=world_id, kind=kind, game_day=game_day(ts)),
        a_id, b_id)
    return q.filter(ResidentProposal.state.in_(
        ("declined", "postponed"))).first() is not None


def pair_day_proposal_exists(session: Session, world_id, a_id, b_id, kind,
                             ts) -> bool:
    """#532 fix: ANY proposal for this pair+kind on this game day, in
    EITHER direction and ANY state (including completed/failed), blocks
    a reversed or repeat attempt the same day."""
    if not a_id or not b_id or a_id == b_id:
        return False
    q = _pair_filter(
        session.query(ResidentProposal.id).filter_by(
            world_id=world_id, kind=kind, game_day=game_day(ts)),
        a_id, b_id)
    return q.first() is not None


def recent_outgoing_attempt(session: Session, world_id, initiator_id, ts,
                            within_minutes=60) -> bool:
    """One outgoing resident attempt per game hour (any recipient)."""
    return (
        session.query(ResidentProposal.id)
        .filter_by(world_id=world_id, initiator_id=initiator_id)
        .filter(ResidentProposal.created_at > int(ts) - int(within_minutes))
        .first()
    ) is not None


def outstanding_proposal(session: Session, world_id, a_id, b_id, kind,
                         ts):
    """A live (offered/accepted/running, unexpired) proposal for the
    pair+kind in either direction, else None."""
    if not a_id or not b_id or a_id == b_id:
        return None
    q = _pair_filter(
        session.query(ResidentProposal).filter_by(
            world_id=world_id, kind=kind),
        a_id, b_id)
    rows = q.filter(ResidentProposal.state.in_(_LIVE_STATES)).order_by(
        ResidentProposal.id).all()
    for row in rows:
        if row.state in ("accepted", "running") or int(row.deadline_at) >= int(ts):
            return row
    return None


def create_proposal(session: Session, world_id, initiator_id, recipient_id,
                    kind, motive_code, params, ts, deadline_at,
                    state="offered"):
    """Insert one proposal; the (world, initiator, recipient, kind,
    game_day) unique identity makes a second same-day attempt return the
    existing row with created=False."""
    existing = (
        session.query(ResidentProposal)
        .filter_by(world_id=world_id, initiator_id=initiator_id,
                   recipient_id=recipient_id, kind=kind,
                   game_day=game_day(ts))
        .first()
    )
    if existing is not None:
        return existing, False
    row = ResidentProposal(
        world_id=world_id, initiator_id=initiator_id,
        recipient_id=recipient_id, kind=kind, motive_code=motive_code,
        params=dict(params or {}), decision=None, reason_code=None,
        state=state, game_day=game_day(ts), created_at=int(ts),
        deadline_at=int(deadline_at), updated_at=int(ts),
        host_task_id=None, guest_task_id=None, outcome_event_id=None,
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:
        existing = (
            session.query(ResidentProposal)
            .filter_by(world_id=world_id, initiator_id=initiator_id,
                       recipient_id=recipient_id, kind=kind,
                       game_day=game_day(ts))
            .first()
        )
        if existing is None:
            raise
        return existing, False
    return row, True


def evaluate_invitee(session: Session, world_id, host, guest, ts,
                     settings):
    """#532 D2: the invitee independently evaluates the invitation.

    Returns (decision, reason_code): busy/critical -> postponed;
    affection veto or insufficient directed trust -> declined; else
    accepted. Never replaces a critical activity/commitment."""
    from app.characters import resident as resident_planner
    from app.db.models import CharacterNeeds
    from app.social.knowledge import directed_attitude

    if guest is None or not guest.alive:
        return "declined", "partner_unavailable"
    needs = session.get(CharacterNeeds, guest.id)
    thresholds = {}
    if settings is not None:
        thresholds = getattr(settings.needs, "critical_thresholds", {}) or {}
    if needs is not None:
        for key in ("hunger", "thirst", "energy"):
            threshold = thresholds.get(key)
            if threshold is not None and float(getattr(needs, key)) < float(threshold):
                return "postponed", "critical_need"
    active = (
        session.query(CharacterTask)
        .filter_by(character_id=guest.id, status="active")
        .first()
    )
    if active is not None and active.task_type != "IDLE":
        return "postponed", "busy"
    # Planned non-IDLE work is already a commitment (fix round).
    planned = (
        session.query(CharacterTask)
        .filter_by(character_id=guest.id, status="planned")
        .all()
    )
    if any(t.task_type != "IDLE" for t in planned):
        return "postponed", "busy"
    # Affection veto (symmetric relationship, same rule as S1 refusal).
    if resident_planner.partner_refuses(
            session, world_id, guest.id, host.id, settings):
        return "declined", "distrust"
    # Directed trust: a known negative attitude declines; unknown stays
    # unknown and does not block.
    attitude = directed_attitude(session, world_id, guest.id, host.id)
    if attitude is not None and float(attitude.trust) < 0:
        return "declined", "distrust"
    # Meal interest (fix round): evaluated explicitly. A satiated
    # guest declines only when the host does not need the meal either
    # (host hunger/social both at/above the validator gates); a needy
    # host's invitation is the pilot's interest signal (S1 semantics).
    host_needs = session.get(CharacterNeeds, host.id) if host else None
    guest_satiated = needs is not None and float(needs.hunger) >= 90.0 \
        and float(needs.social) >= 90.0
    host_needy = host_needs is not None and (
        float(host_needs.social) < 40.0 or float(host_needs.hunger) < 20.0)
    if guest_satiated and not host_needy:
        return "declined", "not_interested"
    return "accepted", "agreed"


def proposal_for_task(session: Session, task):
    """Row-bound lookup ONLY (fix round CRITICAL): task parameters are
    never trusted for proposal identity. Returns (proposal, role) via
    ``proposal_role_for_task``; this helper returns the proposal row
    whose host/guest task link matches this task in this world."""
    bound, _role = proposal_role_for_task(session, task)
    return bound


def proposal_role_for_task(session: Session, task):
    """(proposal, role) bound by the LIVE host/guest task links.

    A forged ``resident_proposal_id``/``proposal_role`` in task params
    binds nothing: the row must link this exact task id, in this world,
    to this exact character in the matching initiator/recipient role.
    """
    if task is None or task.id is None:
        return None, None
    row = (
        session.query(ResidentProposal)
        .filter((ResidentProposal.host_task_id == task.id)
                | (ResidentProposal.guest_task_id == task.id))
        .first()
    )
    if row is None:
        return None, None
    owner = session.get(Character, task.character_id)
    if owner is None or row.world_id != owner.world_id:
        return None, None
    if row.host_task_id == task.id:
        if row.initiator_id != task.character_id:
            return None, None
        return row, "host"
    if row.recipient_id != task.character_id:
        return None, None
    return row, "guest"


def proposal_for_outcome(session: Session, world_id, outcome_event_id):
    """#533 S4 accessor: the shared-meal proposal whose recorded outcome
    root is this event (row-bound evidence validation), else None."""
    if outcome_event_id is None:
        return None
    return (
        session.query(ResidentProposal)
        .filter_by(world_id=world_id, kind=KIND_SHARED_MEAL,
                   outcome_event_id=int(outcome_event_id))
        .order_by(ResidentProposal.id.asc())
        .first()
    )


def claim_proposal_state(session: Session, proposal_id, from_states,
                         to_state, ts, reason_code=None,
                         outcome_event_id=None) -> bool:
    """Conditional exactly-once state claim. True when this caller won."""
    values = {"state": to_state, "updated_at": int(ts)}
    if reason_code is not None:
        values["reason_code"] = reason_code
    if outcome_event_id is not None:
        values["outcome_event_id"] = int(outcome_event_id)
    result = session.execute(
        update(ResidentProposal)
        .where(ResidentProposal.id == proposal_id,
               ResidentProposal.state.in_(tuple(from_states)))
        .values(**values)
    )
    session.flush()
    return int(result.rowcount or 0) == 1


def _release_task(session: Session, task, ts, settings, reason):
    """Release one linked task through the existing lifecycle writers."""
    if task is None or task.status in ("completed", "failed", "cancelled"):
        return
    from app.actions import lifecycle
    from app.characters import resident as resident_planner

    char = session.get(Character, task.character_id)
    if task.status == "planned":
        lifecycle._cancel_planned_task(task, reason, int(ts))
        if char is not None:
            resident_planner.settle_task_outcome(
                session, char.world_id, char, task, "cancelled",
                int(ts), settings)
    elif task.status == "active":
        if char is not None:
            lifecycle.fail_task(
                session, char.world_id, char, task, int(ts),
                "цель недоступна")


def _latest_event_id(session: Session, world_id, actor_id, event_type,
                     task_id=None):
    from app.db.models import WorldEvent

    rows = (
        session.query(WorldEvent)
        .filter_by(world_id=world_id, actor_id=actor_id,
                   event_type=event_type)
        .order_by(WorldEvent.id.desc())
        .limit(20)
        .all()
    )
    for row in rows:
        if task_id is None:
            return row.id
        try:
            payload = json.loads(row.payload or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("task_id") == task_id:
            return row.id
    return None


def settle_proposal_for_task(session: Session, task, to_state, ts,
                             failure_event_id=None, settings=None,
                             reason_code=None) -> object:
    """Terminal settlement for a failed/cancelled linked task: claim the
    proposal exactly once, release the partner task, and (for shared
    meals) admit private failure participation records."""
    proposal = proposal_for_task(session, task)
    if proposal is None or proposal.state not in _LIVE_STATES:
        return proposal
    if proposal.kind != KIND_SHARED_MEAL:
        # Player invitations have no tasks; nothing to release.
        claim_proposal_state(
            session, proposal.id, _LIVE_STATES, to_state, ts,
            reason_code=reason_code or "task_failed",
            outcome_event_id=failure_event_id)
        return proposal
    won = claim_proposal_state(
        session, proposal.id, _LIVE_STATES, to_state, ts,
        reason_code=reason_code or "task_failed",
        outcome_event_id=failure_event_id)
    if not won:
        return proposal
    session.refresh(proposal)
    partner_id = (
        proposal.guest_task_id
        if task.id == proposal.host_task_id
        else proposal.host_task_id
    )
    if partner_id is not None:
        _release_task(session, session.get(CharacterTask, partner_id),
                      ts, settings, "proposal_failed")
    if to_state == "failed" and failure_event_id is not None:
        try:
            from app.social.knowledge import capture_shared_meal_failure

            capture_shared_meal_failure(
                session, proposal.world_id, proposal.initiator_id,
                proposal.recipient_id, int(failure_event_id), int(ts))
        except Exception:
            pass
    return proposal


def expire_and_settle(session: Session, world_id, ts, settings=None) -> int:
    """Sweep live proposals: dead party or terminal-bad linked task ->
    failed; unstarted past deadline -> expired. Running meals are never
    expired (they settle at their own boundary)."""
    rows = (
        session.query(ResidentProposal)
        .filter_by(world_id=world_id)
        .filter(ResidentProposal.state.in_(_LIVE_STATES))
        .order_by(ResidentProposal.id)
        .all()
    )
    settled = 0
    for row in rows:
        initiator = session.get(Character, row.initiator_id)
        recipient = session.get(Character, row.recipient_id)
        host_task = (
            session.get(CharacterTask, row.host_task_id)
            if row.host_task_id is not None else None)
        guest_task = (
            session.get(CharacterTask, row.guest_task_id)
            if row.guest_task_id is not None else None)
        dead_id = None
        if initiator is None or not initiator.alive:
            dead_id = row.initiator_id
        elif recipient is None or not recipient.alive:
            dead_id = row.recipient_id
        bad_task = None
        for linked in (host_task, guest_task):
            if linked is not None and linked.status in ("failed", "cancelled"):
                bad_task = linked
                break
        if dead_id is not None or bad_task is not None:
            root_id = None
            if bad_task is not None:
                root_id = _latest_event_id(
                    session, world_id, bad_task.character_id,
                    "TASK_FAILED", task_id=bad_task.id)
            if root_id is None and dead_id is not None:
                root_id = _latest_event_id(
                    session, world_id, dead_id, "CHARACTER_DIED")
            won = claim_proposal_state(
                session, row.id, _LIVE_STATES, "failed", ts,
                reason_code="partner_unavailable" if dead_id else "task_failed",
                outcome_event_id=root_id)
            if won:
                settled += 1
                session.refresh(row)
                for linked in (host_task, guest_task):
                    _release_task(session, linked, ts, settings,
                                  "proposal_failed")
                if (row.kind == KIND_SHARED_MEAL and root_id is not None):
                    try:
                        from app.social.knowledge import (
                            capture_shared_meal_failure,
                        )

                        capture_shared_meal_failure(
                            session, world_id, row.initiator_id,
                            row.recipient_id, int(root_id), int(ts))
                    except Exception:
                        pass
            continue
        # Fix round: expiry only when NEITHER linked task has started.
        unstarted = (
            (host_task is None or host_task.started_at is None)
            and (guest_task is None or guest_task.started_at is None)
        )
        if unstarted and int(ts) >= int(row.deadline_at):
            won = claim_proposal_state(
                session, row.id, _LIVE_STATES, "expired", ts,
                reason_code="expired")
            if won:
                settled += 1
                session.refresh(row)
                for linked in (host_task, guest_task):
                    _release_task(session, linked, ts, settings, "expired")
    return settled


def maybe_send_player_invitation(session: Session, world_id, resident,
                                 ts, settings=None,
                                 present_player_ids=None, now=None):
    """#532 D6: an ordinary resident who personally witnessed a player's
    verified unloading may send one bounded private invitation when
    co-located with the live PRESENT player and the player's explicit
    resident-contact preference is granted. Fail closed otherwise.

    ``present_player_ids`` is computed by the runtime seam in
    lifecycle (the single pinned-instant presence read); absent/empty
    means nobody is present and nothing is sent. Fix round 3: a
    historical decision (ts < now) never sends, like the meal pilot."""
    if now is not None and int(ts) < int(now):
        return None
    from app.characters import resident as resident_planner
    from app.social.consent import resident_contact_granted
    from app.social.knowledge import aggregate_knowledge

    if resident is None or not resident.alive:
        return None
    if settings is not None and not resident_planner.is_eligible_resident(
            session, resident, settings):
        return None
    # One outgoing attempt per resident per game hour.
    recent = (
        session.query(ResidentProposal.id)
        .filter_by(world_id=world_id, initiator_id=resident.id)
        .filter(ResidentProposal.created_at > int(ts) - 60)
        .first()
    )
    if recent is not None:
        return None
    candidates = (
        session.query(Character)
        .filter(
            Character.world_id == world_id,
            Character.alive.is_(True),
            Character.user_id.isnot(None),
            Character.location_id == resident.location_id,
            Character.id != resident.id,
        )
        .order_by(Character.id)
        .all()
    )
    present_ids = set(present_player_ids or ())
    for player in candidates:
        if player.id not in present_ids:
            continue
        if not resident_contact_granted(
                session, world_id, resident.id, player.id):
            continue
        agg = aggregate_knowledge(
            session, world_id, resident.id, player.id)
        if agg["distinct_verified_count"] < 1:
            continue
        if outstanding_proposal(
                session, world_id, resident.id, player.id,
                KIND_PLAYER_CONTACT, ts) is not None:
            continue
        row, _created = create_proposal(
            session, world_id, resident.id, player.id,
            KIND_PLAYER_CONTACT, MOTIVE_WITNESSED_UNLOAD,
            {"location_id": resident.location_id}, ts,
            int(ts) + PLAYER_INVITE_TTL_MINUTES)
        return row
    return None


def decline_player_proposal(session: Session, world_id, player_id,
                            proposal_id, ts):
    """Explicit player decline of an offered invitation (owner-scoped)."""
    row = session.get(ResidentProposal, proposal_id)
    if (row is None or row.world_id != world_id
            or row.recipient_id != player_id):
        return None
    if row.state == "declined":
        return row
    if row.state != "offered":
        return None
    won = claim_proposal_state(
        session, row.id, ("offered",), "declined", ts,
        reason_code="declined")
    if not won:
        session.refresh(row)
        return row if row.state == "declined" else None
    session.refresh(row)
    return row


def project_player_proposals(session: Session, world_id, player_id, ts):
    """Owner-only inbox projection: live offered invitations addressed
    to this player. No decision/reason fields exist yet to leak."""
    rows = (
        session.query(ResidentProposal)
        .filter_by(world_id=world_id, recipient_id=player_id,
                   state="offered")
        .filter(ResidentProposal.deadline_at > int(ts))
        .order_by(ResidentProposal.id)
        .all()
    )
    out = []
    for row in rows:
        params = row.params if isinstance(row.params, dict) else {}
        out.append({
            "id": row.id,
            "kind": row.kind,
            "motive_code": row.motive_code,
            "initiator_id": row.initiator_id,
            "state": row.state,
            "created_at": row.created_at,
            "deadline_at": row.deadline_at,
            "location_id": params.get("location_id"),
        })
    return out
