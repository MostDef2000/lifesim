"""#530 (society S2): personal knowledge, directed attitudes, rumors.

One resident's knowledge is DIRECTED (knower -> subject) and sourced:
participation, observation, telling, or assumption. Absence of a row
is "unknown", never a negation. Aggregation is deterministic on read
over admitted evidence; a telling and a direct observation of the
same root event never count twice (distinct verified roots).

Capture seam: ``admit_verified_work`` is the typed adapter the future
#494 work-evidence source will feed; today the only producer is a
confirmed HELP_UNLOAD completion (``capture_help_completion``), hooked
in lifecycle.py after the completion CAS + completed_event_id exist.
Belief never mutates ownership, skill, inventory or tasks.
"""

from __future__ import annotations

import logging

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    Character,
    CharacterTask,
    Relationship,
    ResidentAttitude,
    ResidentKnowledge,
    WorldEvent,
)

logger = logging.getLogger(__name__)

PREDICATE_HELPED_UNLOAD = "helped_unload"
PREDICATE_PREDICT_DELIVER = "predict_deliver"
ALLOWED_PREDICATES = frozenset({PREDICATE_HELPED_UNLOAD, PREDICATE_PREDICT_DELIVER})

# #532 (society S3): private shared-meal participation predicates. These
# stay OUTSIDE ALLOWED_PREDICATES (never projected into inference or
# telling) and never evolve directed attitudes in S3.
PREDICATE_SHARED_MEAL = "shared_meal"
PREDICATE_SHARED_MEAL_FAILED = "shared_meal_failed"
PRIVATE_PREDICATES = frozenset(
    {PREDICATE_SHARED_MEAL, PREDICATE_SHARED_MEAL_FAILED})

SOURCE_PARTICIPATION = "participation"
SOURCE_OBSERVATION = "observation"
SOURCE_TELLING = "telling"
SOURCE_ASSUMPTION = "assumption"

# #530 D4: the milestone reaction letter. An invitation to discuss the
# next unloading — never a fabricated task or resource promise.
REACTION_BODY = (
    "Спасибо за помощь с разгрузкой. Давай обсудим следующую "
    "разгрузку, когда будет время."
)


def helped_key(root_event_id) -> str:
    return f"helped_unload:{root_event_id}"


def predict_key(offer_id) -> str:
    return f"predict_deliver:offer:{offer_id}"


def _evidence_query(session, world_id, knower_id, proposition_key,
                    source_kind, root_event_id, source_actor_id):
    q = session.query(ResidentKnowledge).filter_by(
        world_id=world_id, knower_id=knower_id,
        proposition_key=proposition_key, source_kind=source_kind,
    )
    if root_event_id is None:
        q = q.filter(ResidentKnowledge.root_event_id.is_(None))
    else:
        q = q.filter(ResidentKnowledge.root_event_id == root_event_id)
    if source_actor_id is None:
        q = q.filter(ResidentKnowledge.source_actor_id.is_(None))
    else:
        q = q.filter(ResidentKnowledge.source_actor_id == source_actor_id)
    return q


def admit_evidence(session: Session, *, world_id, knower_id, subject_id,
                   predicate, proposition_key, source_kind, source_actor_id,
                   root_event_id, acquired_event_id, occurred_game,
                   learned_game, access_scope, confidence):
    """Conflict-safe insert on the normalized evidence identity.

    Returns (row, newly_admitted). A duplicate identity returns the
    existing row with newly_admitted=False — callers update directed
    attitudes ONLY for newly admitted evidence.

    A root event and a source actor are REQUIRED (fix round MINOR-6):
    evidence without a root cannot be normalized into the uniqueness
    identity (NULLs are distinct in SQLite unique indexes), so it is
    refused here and by the NOT NULL schema.
    """
    if root_event_id is None:
        raise ValueError("resident knowledge requires a root event")
    if source_actor_id is None:
        raise ValueError("resident knowledge requires a source actor")
    existing = _evidence_query(
        session, world_id, knower_id, proposition_key, source_kind,
        root_event_id, source_actor_id).first()
    if existing is not None:
        return existing, False
    row = ResidentKnowledge(
        world_id=world_id, knower_id=knower_id, subject_id=subject_id,
        predicate=predicate, proposition_key=proposition_key,
        source_kind=source_kind, source_actor_id=source_actor_id,
        root_event_id=root_event_id, acquired_event_id=acquired_event_id,
        occurred_game=int(occurred_game), learned_game=int(learned_game),
        access_scope=access_scope, confidence=float(confidence),
        status="active", revision=0,
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:
        existing = _evidence_query(
            session, world_id, knower_id, proposition_key, source_kind,
            root_event_id, source_actor_id).first()
        if existing is None:
            raise
        return existing, False
    return row, True


def admit_verified_work(session: Session, *, world_id, knower_id, subject_id,
                        root_event_id, occurred_game, learned_game,
                        source_kind, source_actor_id,
                        access_scope="shareable", confidence=1.0,
                        acquired_event_id=None):
    """Typed seam for verified-work evidence (#494 will feed this too)."""
    return admit_evidence(
        session, world_id=world_id, knower_id=knower_id,
        subject_id=subject_id, predicate=PREDICATE_HELPED_UNLOAD,
        proposition_key=helped_key(root_event_id), source_kind=source_kind,
        source_actor_id=source_actor_id, root_event_id=root_event_id,
        acquired_event_id=acquired_event_id if acquired_event_id is not None
        else root_event_id,
        occurred_game=occurred_game, learned_game=learned_game,
        access_scope=access_scope, confidence=confidence,
    )


def _knowledge_rows(session, world_id, knower_id, subject_id, predicate):
    return (
        session.query(ResidentKnowledge)
        .filter_by(world_id=world_id, knower_id=knower_id,
                   subject_id=subject_id, predicate=predicate)
        .order_by(ResidentKnowledge.root_event_id.asc(),
                  ResidentKnowledge.id.asc())
        .all()
    )


def aggregate_knowledge(session: Session, world_id, knower_id, subject_id,
                        predicate=PREDICATE_HELPED_UNLOAD) -> dict:
    """Deterministic on-read aggregation over admitted evidence.

    Verified roots are DISTINCT root events seen via participation or
    observation; tellings of an already-verified root add nothing.
    Refuted rows never count. Constituent event ids are kept.
    """
    rows = _knowledge_rows(session, world_id, knower_id, subject_id, predicate)
    verified_roots = sorted({
        r.root_event_id for r in rows
        if r.status == "active" and r.root_event_id is not None
        and r.source_kind in (SOURCE_PARTICIPATION, SOURCE_OBSERVATION)
    })
    telling_by_root = {}
    for r in rows:
        if (r.status == "active" and r.root_event_id is not None
                and r.source_kind == SOURCE_TELLING):
            telling_by_root[r.root_event_id] = max(
                r.confidence, telling_by_root.get(r.root_event_id, 0.0))
    telling_only = {
        root: conf for root, conf in telling_by_root.items()
        if root not in verified_roots
    }
    return {
        "knower_id": knower_id,
        "subject_id": subject_id,
        "predicate": predicate,
        "verified_roots": verified_roots,
        "distinct_verified_count": len(verified_roots),
        "telling_roots": sorted(telling_by_root),
        "telling_only": telling_only,
        "event_ids": sorted({
            r.root_event_id for r in rows if r.root_event_id is not None
        }),
    }


def recompute_attitude(session: Session, world_id, from_id, to_id, now,
                       last_evidence_event_id=None):
    """Recompute the DIRECTED attitude from_id -> to_id from evidence.

    Deterministic from-scratch recomputation (refutation therefore
    lowers it again): each distinct verified root contributes
    trust +10 / respect +8; a telling-only root contributes half its
    confidence-weighted share. Bounded to [-100, 100]. No evidence and
    no existing row -> no row (unknown stays unknown).
    """
    if from_id == to_id:
        return None
    agg = aggregate_knowledge(session, world_id, from_id, to_id)
    verified = agg["distinct_verified_count"]
    telling_weight = sum(agg["telling_only"].values())
    trust = max(-100.0, min(100.0, 10.0 * verified + 5.0 * telling_weight))
    respect = max(-100.0, min(100.0, 8.0 * verified + 4.0 * telling_weight))
    row = (
        session.query(ResidentAttitude)
        .filter_by(world_id=world_id, from_id=from_id, to_id=to_id)
        .first()
    )
    if row is None:
        if verified == 0 and not agg["telling_only"]:
            return None
        row = ResidentAttitude(
            world_id=world_id, from_id=from_id, to_id=to_id,
            trust=trust, respect=respect, revision=1,
            last_evidence_event_id=last_evidence_event_id,
            updated_game=int(now),
        )
        session.add(row)
        session.flush()
        return row
    changed = (
        row.trust != trust or row.respect != respect
        or (last_evidence_event_id is not None
            and row.last_evidence_event_id != last_evidence_event_id)
    )
    row.trust = trust
    row.respect = respect
    if last_evidence_event_id is not None:
        row.last_evidence_event_id = last_evidence_event_id
    row.updated_game = int(now)
    if changed:
        row.revision = int(row.revision or 0) + 1
    session.add(row)
    session.flush()
    return row


def directed_attitude(session: Session, world_id, from_id, to_id):
    return (
        session.query(ResidentAttitude)
        .filter_by(world_id=world_id, from_id=from_id, to_id=to_id)
        .first()
    )


def proven_at_location(session: Session, character: Character,
                       location_id, start, end) -> bool:
    """Fail-closed event-time presence proof (never a current scan).

    Proven only when the character's current location is the event
    location AND no MOVE task overlaps the event interval AND no
    CHARACTER_MOVED arrival falls inside the interval. Anything
    ambiguous (in transit, arrived mid-window, departed) fails closed.
    """
    if character is None or not character.alive:
        return False
    if character.location_id != location_id:
        return False
    start = int(start or 0)
    end = int(end or 0)
    overlapping_move = (
        session.query(CharacterTask.id)
        .filter(
            CharacterTask.character_id == character.id,
            CharacterTask.task_type == "MOVE",
            CharacterTask.started_at.isnot(None),
            CharacterTask.started_at < end,
            CharacterTask.ends_at.is_(None) | (CharacterTask.ends_at > start),
        )
        .first()
    )
    if overlapping_move is not None:
        return False
    moved_inside = (
        session.query(WorldEvent.id)
        .filter(
            WorldEvent.world_id == character.world_id,
            WorldEvent.event_type == "CHARACTER_MOVED",
            WorldEvent.actor_id == character.id,
            WorldEvent.game_timestamp > start,
            WorldEvent.game_timestamp <= end,
        )
        .first()
    )
    if moved_inside is not None:
        return False
    # Fix round MINOR-7 (admin teleport): if the character's latest
    # tracked arrival (<= end) landed somewhere else, the current
    # location is unexplained by any tracked movement — an untracked
    # relocation (teleport) may have placed them here mid-window.
    # Fail closed. Characters with no tracked arrivals at all keep
    # the seeded-location path above (no evidence either way).
    import json as _json530

    last_move = (
        session.query(WorldEvent)
        .filter(
            WorldEvent.world_id == character.world_id,
            WorldEvent.event_type == "CHARACTER_MOVED",
            WorldEvent.actor_id == character.id,
            WorldEvent.game_timestamp <= end,
        )
        .order_by(WorldEvent.id.desc())
        .first()
    )
    if last_move is not None:
        try:
            _payload530 = _json530.loads(last_move.payload or "{}")
        except (ValueError, TypeError):
            _payload530 = {}
        _dest530 = _payload530.get("to_location")
        if _dest530 is not None and int(_dest530) != int(location_id):
            return False
    return True


def _resolve_assumptions_for_offer(session, world_id, offer_id, executor_id,
                                   resolution_event_id, now):
    """Confirm/refute active pickup predictions for one offer terminally.

    Fix round MAJOR-4 (D5 scope): ONLY a different terminal executor
    refutes a pickup->deliver prediction here. A None executor
    (cancel/admin/failure settlement) never refutes — release-based
    refutation requires personal witnessing (see
    ``refute_witnessed_release``).
    """
    if executor_id is None:
        return 0
    rows = (
        session.query(ResidentKnowledge)
        .filter_by(world_id=world_id, predicate=PREDICATE_PREDICT_DELIVER,
                   proposition_key=predict_key(offer_id), status="active")
        .all()
    )
    for row in rows:
        row.status = (
            "confirmed" if row.subject_id == executor_id else "refuted"
        )
        row.resolution_event_id = resolution_event_id
        row.revision = int(row.revision or 0) + 1
        session.add(row)
    if rows:
        session.flush()
    return len(rows)


def resolve_offer_assumptions(session: Session, world_id, offer_id,
                              executor_id, resolution_event_id, now) -> int:
    """Public terminal resolution for pickup predictions. A None
    executor (cancelled/failed voyage) refutes NOTHING (MAJOR-4):
    only a different terminal executor or a personally witnessed
    release refutes a prediction."""
    return _resolve_assumptions_for_offer(
        session, world_id, offer_id, executor_id, resolution_event_id, now)


def refute_witnessed_release(session: Session, world_id, offer_id,
                             release_event_id, now, interval_start,
                             pier_location_id) -> int:
    """D5: a PERSONALLY WITNESSED release refutes that knower's
    pickup->deliver prediction for the offer. Knowers without proven
    presence at the release keep their (unrefuted) assumption."""
    rows = (
        session.query(ResidentKnowledge)
        .filter_by(world_id=world_id, predicate=PREDICATE_PREDICT_DELIVER,
                   proposition_key=predict_key(offer_id), status="active")
        .all()
    )
    refuted = 0
    for row in rows:
        knower = session.get(Character, row.knower_id)
        if knower is None:
            continue
        _proven530 = proven_at_location(
            session, knower, pier_location_id, interval_start, now)
        # Multi-line conditional assignment (same form as the terminal
        # resolver above): only a personally witnessed release flips it.
        row.status = (
            "refuted" if _proven530 else row.status
        )
        if not _proven530:
            continue
        row.resolution_event_id = release_event_id
        row.revision = int(row.revision or 0) + 1
        session.add(row)
        refuted += 1
    if refuted:
        session.flush()
    return refuted


def any_refuted_for_offer(session: Session, world_id, knower_id,
                          offer_id) -> bool:
    """True when this knower holds any refuted prediction for the offer
    (the wired suppression signal for invite/verification choices)."""
    return (
        session.query(ResidentKnowledge.id)
        .filter_by(world_id=world_id, knower_id=knower_id,
                   predicate=PREDICATE_PREDICT_DELIVER,
                   proposition_key=predict_key(offer_id), status="refuted")
        .first()
    ) is not None


def capture_help_completion(session: Session, world_id, executor, offer,
                            completed_event_id, occurred_game, learned_game,
                            interval_start, interval_end,
                            pier_location_id) -> dict:
    """#530 D3/D4: admit verified-work evidence after a confirmed
    HELP_UNLOAD completion (post-CAS, completed_event_id assigned).

    The offer issuer earns participation; other residents earn
    observation only with proven event-time presence at the pier.
    Pickup/spectator/cancellation/deadline/chat/name never credit.
    """
    result = {"admitted": 0, "witnesses": 0, "reaction": False,
              "assumptions_resolved": 0}
    if (
        executor is None or offer is None or completed_event_id is None
        or offer.world_id != world_id or offer.kind != "help_unload"
        or offer.state != "completed"
        or offer.player_character_id != executor.id
        or offer.task_id is None or offer.crate_id is None
        or executor.world_id != world_id
    ):
        return result
    issuer_id = offer.npc_character_id
    issuer = session.get(Character, issuer_id)
    if issuer is None or issuer.world_id != world_id:
        return result

    # Terminal resolution of pickup predictions (D5 falsifiable).
    result["assumptions_resolved"] = _resolve_assumptions_for_offer(
        session, world_id, offer.id, executor.id,
        int(completed_event_id), learned_game)

    # Issuer participation (the offer issuer directly involved).
    _row, issuer_new = admit_verified_work(
        session, world_id=world_id, knower_id=issuer_id,
        subject_id=executor.id, root_event_id=int(completed_event_id),
        occurred_game=occurred_game, learned_game=learned_game,
        source_kind=SOURCE_PARTICIPATION, source_actor_id=executor.id,
        access_scope="shareable", confidence=1.0)
    if issuer_new:
        result["admitted"] += 1
        recompute_attitude(session, world_id, issuer_id, executor.id,
                           learned_game,
                           last_evidence_event_id=int(completed_event_id))

    # Proven witnesses only (fail closed; no current-location scan).
    candidates = (
        session.query(Character)
        .filter(
            Character.world_id == world_id,
            Character.alive.is_(True),
            Character.id != executor.id,
            Character.id != issuer_id,
        )
        .all()
    )
    for witness in candidates:
        if not proven_at_location(session, witness, pier_location_id,
                                  interval_start, interval_end):
            continue
        _wrow, is_new = admit_verified_work(
            session, world_id=world_id, knower_id=witness.id,
            subject_id=executor.id, root_event_id=int(completed_event_id),
            occurred_game=occurred_game, learned_game=learned_game,
            source_kind=SOURCE_OBSERVATION, source_actor_id=executor.id,
            access_scope="shareable", confidence=0.9)
        if is_new:
            result["admitted"] += 1
            result["witnesses"] += 1
            recompute_attitude(session, world_id, witness.id, executor.id,
                               learned_game,
                               last_evidence_event_id=int(completed_event_id))

    # D4 reaction: after TWO distinct witnessed successes by the same
    # helper, the issuer's private letter invites discussion of the
    # next unloading — once per milestone (2, 4, 6, ...), persisted
    # atomically with the reply in this transaction.
    #
    # Fix round MAJOR-4: the invite is a real CHOICE wired to belief —
    # when the issuer's pickup prediction for THIS offer was refuted
    # (a different terminal executor delivered), the invite for this
    # completion is suppressed.
    # Fix round MINOR-8: a failed send does NOT burn the milestone.
    # Due milestones (count//2) are compared against letters actually
    # sent; a shortfall retries on the next admitted completion.
    if issuer_new:
        agg = aggregate_knowledge(session, world_id, issuer_id, executor.id)
        count = agg["distinct_verified_count"]
        due = count // 2
        if due >= 1 and not any_refuted_for_offer(
                session, world_id, issuer_id, offer.id):
            from app.db.models import Message as _Message530

            sent = (
                session.query(_Message530)
                .filter_by(world_id=world_id, from_character_id=issuer_id,
                           to_character_id=executor.id, body=REACTION_BODY)
                .count()
            )
            if sent < due:
                attitude = directed_attitude(
                    session, world_id, issuer_id, executor.id)
                if attitude is not None:
                    try:
                        from app.social.messages import send_message

                        send_message(session, world_id, int(learned_game),
                                     issuer, executor.id, REACTION_BODY)
                    except Exception:
                        # Milestone stays pending: last_reaction is NOT
                        # advanced, so the next completion retries.
                        logger.warning(
                            "society reaction letter failed; "
                            "milestone remains pending", exc_info=True)
                    else:
                        attitude.last_reaction_event_id = (
                            int(completed_event_id))
                        attitude.revision = int(attitude.revision or 0) + 1
                        session.add(attitude)
                        session.flush()
                        result["reaction"] = True
    return result


def capture_pickup_assumption(session: Session, world_id, executor, offer,
                              pickup_event_id, now, interval_start,
                              pier_location_id) -> int:
    """#530 D5: observers of a crate pickup predict the executor
    delivers this voyage. A falsifiable assumption only — it never
    grants verified-work credit and is resolved at the terminal."""
    if (
        executor is None or offer is None
        or offer.world_id != world_id or offer.kind != "help_unload"
        or offer.player_character_id != executor.id
    ):
        return 0
    if pickup_event_id is None:
        ev = (
            session.query(WorldEvent)
            .filter_by(world_id=world_id,
                       event_type="OBJECT_CRATE_CHANGED",
                       actor_id=executor.id)
            .order_by(WorldEvent.id.desc())
            .first()
        )
        pickup_event_id = ev.id if ev is not None else None
    if pickup_event_id is None:
        # Fix round MINOR-6: no root event -> no assumption (fail closed).
        return 0
    issuer_id = offer.npc_character_id
    knowers = []
    # Fix round MAJOR-5: the issuer gets NO shortcut — the same
    # proven-presence proof as every other observer is required.
    issuer = session.get(Character, issuer_id)
    if (
        issuer is not None and issuer.world_id == world_id and issuer.alive
        and proven_at_location(session, issuer, pier_location_id,
                               interval_start, now)
    ):
        knowers.append(issuer)
    for cand in (
        session.query(Character)
        .filter(
            Character.world_id == world_id,
            Character.alive.is_(True),
            Character.id != executor.id,
            Character.id != issuer_id,
        )
        .all()
    ):
        if proven_at_location(session, cand, pier_location_id,
                              interval_start, now):
            knowers.append(cand)
    admitted = 0
    for knower in knowers:
        _row, is_new = admit_evidence(
            session, world_id=world_id, knower_id=knower.id,
            subject_id=executor.id, predicate=PREDICATE_PREDICT_DELIVER,
            proposition_key=predict_key(offer.id),
            source_kind=SOURCE_ASSUMPTION, source_actor_id=executor.id,
            root_event_id=pickup_event_id, acquired_event_id=pickup_event_id,
            occurred_game=now, learned_game=now, access_scope="private",
            confidence=0.5)
        if is_new:
            admitted += 1
    return admitted


def shared_meal_key(root_event_id) -> str:
    return f"shared_meal:{root_event_id}"


def shared_meal_failed_key(root_event_id) -> str:
    return f"shared_meal_failed:{root_event_id}"


def capture_shared_meal_completion(session: Session, world_id, host_id,
                                   guest_id, social_event_id, ts,
                                   kitchen_id, interval_start,
                                   interval_end) -> dict:
    """#532 D5: a successful agreed meal admits two distinct PRIVATE
    participation records rooted at the existing SOCIAL_INTERACTION
    event (host knows guest, guest knows host). Proven witnesses get
    only a visible-action observation of the host (no proposal text or
    reason). No directed-attitude evolution in S3."""
    result = {"admitted": 0, "witnesses": 0}
    if (social_event_id is None or host_id == guest_id
            or not host_id or not guest_id):
        return result
    root = int(social_event_id)
    for knower_id, subject_id in ((host_id, guest_id), (guest_id, host_id)):
        _row, is_new = admit_evidence(
            session, world_id=world_id, knower_id=knower_id,
            subject_id=subject_id, predicate=PREDICATE_SHARED_MEAL,
            proposition_key=shared_meal_key(root),
            source_kind=SOURCE_PARTICIPATION, source_actor_id=subject_id,
            root_event_id=root, acquired_event_id=root,
            occurred_game=int(ts), learned_game=int(ts),
            access_scope="private", confidence=1.0)
        if is_new:
            result["admitted"] += 1
    candidates = (
        session.query(Character)
        .filter(
            Character.world_id == world_id,
            Character.alive.is_(True),
            Character.id != host_id,
            Character.id != guest_id,
        )
        .all()
    )
    for witness in candidates:
        if not proven_at_location(session, witness, kitchen_id,
                                  interval_start, interval_end):
            continue
        _wrow, is_new = admit_evidence(
            session, world_id=world_id, knower_id=witness.id,
            subject_id=host_id, predicate=PREDICATE_SHARED_MEAL,
            proposition_key=shared_meal_key(root),
            source_kind=SOURCE_OBSERVATION, source_actor_id=host_id,
            root_event_id=root, acquired_event_id=root,
            occurred_game=int(ts), learned_game=int(ts),
            access_scope="private", confidence=0.9)
        if is_new:
            result["admitted"] += 1
            result["witnesses"] += 1
    return result


def capture_shared_meal_failure(session: Session, world_id, host_id,
                                guest_id, failure_event_id, ts) -> dict:
    """#532 D5: a failed agreement admits private participant records
    rooted at the failure event (both directions). No witnesses, no
    attitude evolution."""
    result = {"admitted": 0}
    if (failure_event_id is None or host_id == guest_id
            or not host_id or not guest_id):
        return result
    root = int(failure_event_id)
    for knower_id, subject_id in ((host_id, guest_id), (guest_id, host_id)):
        _row, is_new = admit_evidence(
            session, world_id=world_id, knower_id=knower_id,
            subject_id=subject_id, predicate=PREDICATE_SHARED_MEAL_FAILED,
            proposition_key=shared_meal_failed_key(root),
            source_kind=SOURCE_PARTICIPATION, source_actor_id=subject_id,
            root_event_id=root, acquired_event_id=root,
            occurred_game=int(ts), learned_game=int(ts),
            access_scope="private", confidence=1.0)
        if is_new:
            result["admitted"] += 1
    return result


def list_meal_participation_evidence(session: Session, world_id, knower_id,
                                     after_id):
    """#533 S4 accessor: this knower's active private shared-meal
    PARTICIPATION evidence after the given knowledge-id cursor, in
    deterministic id order. Observation/rumor rows never enter the
    experience stream."""
    return (
        session.query(ResidentKnowledge)
        .filter_by(
            world_id=world_id, knower_id=knower_id,
            source_kind=SOURCE_PARTICIPATION, access_scope="private",
            status="active")
        .filter(
            ResidentKnowledge.predicate.in_(tuple(PRIVATE_PREDICATES)),
            ResidentKnowledge.id > int(after_id or 0))
        .order_by(ResidentKnowledge.id.asc())
        .all()
    )


def _telling_confidence(session, world_id, recipient_id, teller_id) -> float:
    """Confidence from the recipient's DIRECTED trust toward the teller."""
    attitude = directed_attitude(session, world_id, recipient_id, teller_id)
    if attitude is not None:
        trust = float(attitude.trust)
    else:
        a, b = sorted([recipient_id, teller_id])
        rel = (
            session.query(Relationship)
            .filter_by(world_id=world_id, character_a=a, character_b=b)
            .first()
        )
        trust = float(rel.trust) if rel is not None else 0.0
    return max(0.05, min(0.95, 0.5 + trust / 200.0))


def tell_rumor(session: Session, world_id, teller_id, recipient_id, now,
               acquired_event_id=None):
    """#530 D5: on a successful ordinary NPC-NPC social interaction,
    pass ONE deterministic, directly learned, explicitly shareable
    fact from the actual teller to the actual recipient. The root
    event is kept; the telling is a separate evidence row. No
    multi-hop: hearsay rows are never re-told, and a telling never
    grants verified-work credit.
    """
    if teller_id == recipient_id:
        return None
    candidates = (
        session.query(ResidentKnowledge)
        .filter_by(world_id=world_id, knower_id=teller_id,
                   predicate=PREDICATE_HELPED_UNLOAD, status="active",
                   access_scope="shareable")
        .filter(ResidentKnowledge.source_kind.in_(
            (SOURCE_PARTICIPATION, SOURCE_OBSERVATION)))
        .order_by(ResidentKnowledge.root_event_id.asc(),
                  ResidentKnowledge.id.asc())
        .all()
    )
    for cand in candidates:
        already = (
            session.query(ResidentKnowledge.id)
            .filter_by(world_id=world_id, knower_id=recipient_id,
                       proposition_key=cand.proposition_key)
            .filter(ResidentKnowledge.root_event_id == cand.root_event_id)
            .first()
        )
        if already is not None:
            continue
        confidence = _telling_confidence(
            session, world_id, recipient_id, teller_id)
        row, is_new = admit_evidence(
            session, world_id=world_id, knower_id=recipient_id,
            subject_id=cand.subject_id, predicate=PREDICATE_HELPED_UNLOAD,
            proposition_key=cand.proposition_key, source_kind=SOURCE_TELLING,
            source_actor_id=teller_id, root_event_id=cand.root_event_id,
            acquired_event_id=acquired_event_id,
            occurred_game=cand.occurred_game, learned_game=now,
            access_scope="private", confidence=confidence)
        if is_new:
            recompute_attitude(session, world_id, recipient_id,
                               cand.subject_id, now,
                               last_evidence_event_id=cand.root_event_id)
            return row
    return None


def pending_verification(session: Session, world_id, knower_id):
    """Told facts the knower has not verified first-hand (root ids)."""
    rows = (
        session.query(ResidentKnowledge)
        .filter_by(world_id=world_id, knower_id=knower_id,
                   predicate=PREDICATE_HELPED_UNLOAD, status="active",
                   source_kind=SOURCE_TELLING)
        .order_by(ResidentKnowledge.id.asc())
        .all()
    )
    pending = []
    for row in rows:
        verified = (
            session.query(ResidentKnowledge.id)
            .filter_by(world_id=world_id, knower_id=knower_id,
                       proposition_key=row.proposition_key,
                       status="active")
            .filter(ResidentKnowledge.root_event_id == row.root_event_id)
            .filter(ResidentKnowledge.source_kind.in_(
                (SOURCE_PARTICIPATION, SOURCE_OBSERVATION)))
            .first()
        )
        if verified is None:
            pending.append(row)
    return pending


def assumption_suppresses(session: Session, world_id, knower_id,
                          subject_id, offer_id) -> bool:
    """A refuted pickup prediction suppresses the verification /
    recommendation choice for that predicted executor (D5)."""
    row = (
        session.query(ResidentKnowledge)
        .filter_by(world_id=world_id, knower_id=knower_id,
                   subject_id=subject_id,
                   predicate=PREDICATE_PREDICT_DELIVER,
                   proposition_key=predict_key(offer_id), status="refuted")
        .first()
    )
    return row is not None


def projection_fingerprint(session: Session, world_id, knower_id,
                           audience_id=None):
    """Fix round MAJOR-3: a comparable snapshot of the knower's
    evidence state. Callers fingerprint before inference and compare
    after; any admission/status/revision change discards the stale
    inference instead of finalizing it."""
    # #532: the fingerprint guards the inference projection, which only
    # ever carries ALLOWED_PREDICATES — private S3 meal predicates are
    # outside inference and must not stale an otherwise-valid advice
    # decision (their admission is not an inference input change).
    rows = (
        session.query(ResidentKnowledge)
        .filter_by(world_id=world_id, knower_id=knower_id)
        .filter(ResidentKnowledge.predicate.in_(ALLOWED_PREDICATES))
        .order_by(ResidentKnowledge.id.asc())
        .all()
    )
    return tuple(
        (r.id, r.revision, r.status, r.access_scope, r.confidence,
         r.source_kind, r.root_event_id)
        for r in rows
    )


def project_knowledge(session: Session, world_id, knower_id, audience_id,
                      purpose="dialogue", now=0, limit=5,
                      include_event_ids=False) -> list:
    """#530 D6: the single fail-closed projection before inference.

    Only the knower's own active, allowlisted predicates project, and
    only to the knower themselves or the data subject — never to a
    third party, never raw payloads/private goals/inventory/other
    dialogues. Callers re-project immediately before finalization;
    a stale projection is simply discarded by re-calling this.
    """
    if not knower_id or not audience_id:
        return []
    rows = (
        session.query(ResidentKnowledge)
        .filter_by(world_id=world_id, knower_id=knower_id, status="active")
        .filter(ResidentKnowledge.predicate.in_(ALLOWED_PREDICATES))
        .order_by(ResidentKnowledge.id.asc())
        .all()
    )
    grouped = {}
    for row in rows:
        if audience_id != knower_id and audience_id != row.subject_id:
            continue
        # Fix round MAJOR-1: access_scope is enforced. Private rows
        # project ONLY to the knower themselves (self-inference);
        # any other audience (including the data subject in dialogue)
        # sees shareable rows only.
        if row.access_scope != "shareable" and audience_id != knower_id:
            continue
        key = (row.subject_id, row.predicate)
        entry = grouped.setdefault(key, {
            "subject_id": row.subject_id,
            "predicate": row.predicate,
            "source_kinds": set(),
            "verified_roots": set(),
            "telling_roots": set(),
            "event_ids": set(),
            "confidence": 0.0,
        })
        entry["source_kinds"].add(row.source_kind)
        entry["confidence"] = max(entry["confidence"], float(row.confidence))
        if row.root_event_id is not None:
            entry["event_ids"].add(int(row.root_event_id))
        if row.predicate == PREDICATE_HELPED_UNLOAD:
            if row.source_kind in (SOURCE_PARTICIPATION, SOURCE_OBSERVATION):
                entry["verified_roots"].add(row.root_event_id)
            elif row.source_kind == SOURCE_TELLING:
                entry["telling_roots"].add(row.root_event_id)
    summaries = []
    for (subject_id, predicate), entry in sorted(grouped.items()):
        verified = len(entry["verified_roots"])
        telling = len(entry["telling_roots"] - entry["verified_roots"])
        if predicate == PREDICATE_HELPED_UNLOAD:
            text = (
                f"{subject_id}:helped_unload verified={verified} "
                f"telling={telling}"
            )
        else:
            text = f"{subject_id}:predict_deliver active"
        _summary = {
            "subject_id": subject_id,
            "predicate": predicate,
            "source_kinds": sorted(entry["source_kinds"]),
            "verified_root_count": verified,
            "telling_root_count": telling,
            "confidence": entry["confidence"],
            "summary": text,
        }
        # #531 D3: planning-only opt-in — bounded authorized evidence IDs
        # for the resident-advice contract. Default off keeps every
        # existing projection byte-identical (no fingerprint/raw exposure).
        if include_event_ids:
            _summary["event_ids"] = sorted(entry["event_ids"])[:5]
        summaries.append(_summary)
        if len(summaries) >= max(1, int(limit)):
            break
    return summaries
