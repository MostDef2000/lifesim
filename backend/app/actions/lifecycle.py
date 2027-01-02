import json
import logging
from typing import Any, Dict, Optional

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.actions import arbiter
from app.actions.utility import choose_action
from app.characters import resident as resident_planner
from app.config.config import Settings
from app.db.models import (
    Account,
    Character,
    CharacterPresenceEvent,
    CharacterTask,
    CharacterTaskAuthority,
    CharacterWish,
    Organization,
    WorldObject,
)
from app.economy import transfer as economy_transfer
from app.events.events import EventType, log_event
from app.inventory import adjust_resource, consume_object, transfer_object
from app.presence import lease
from app.world.seed_world import find_path

# #480 PR-8a: internal HELP_UNLOAD task (never a utility candidate/action).
HELP_UNLOAD_TASK_TYPE = "HELP_UNLOAD"
HELP_UNLOAD_DURATION_MINUTES = 30


def settle_offer_for_task(session: Session, task: CharacterTask, state: str,
                          game_timestamp: int):
    """Settle an accepted NpcOffer linked to ``task`` (failed/cancelled).

    Only an accepted offer transitions; terminal states are never overwritten.
    Returns the offer row or None.
    """
    from app.db.models import NpcOffer

    if task is None or task.id is None:
        return None
    offer = session.query(NpcOffer).filter_by(task_id=task.id).first()
    if offer is None or offer.state != "accepted":
        return offer
    offer.state = state
    offer.updated_at = int(game_timestamp)
    session.add(offer)
    session.flush()
    # #489 D8: settling a linked offer releases its crate reservation
    # (or resolves it resident past the claim deadline).
    from app.simulation.engine import _release_crate_for_offer

    _release_crate_for_offer(session, offer, int(game_timestamp))
    # #530 D5 (fix round MAJOR-4): settlement alone (admin cancel,
    # failure, deadline) does NOT refute pickup predictions. Only a
    # PERSONALLY WITNESSED release does — per knower, with the same
    # proven-presence proof. The pickup fact itself stays valid.
    try:
        from app.db.models import WorldEvent as _WorldEvent530
        from app.social.knowledge import refute_witnessed_release

        _char530 = session.get(Character, task.character_id)
        _crate530 = (
            session.get(WorldObject, offer.crate_id)
            if offer.crate_id is not None else None)
        if _char530 is not None and _crate530 is not None:
            _release_ev530 = (
                session.query(_WorldEvent530)
                .filter_by(world_id=_char530.world_id,
                           event_type="OBJECT_CRATE_CHANGED")
                .order_by(_WorldEvent530.id.desc())
                .all()
            )
            _release_id530 = None
            for _ev530 in _release_ev530:
                try:
                    _pl530 = json.loads(_ev530.payload or "{}")
                except (ValueError, TypeError):
                    continue
                if (_pl530.get("kind") == "released"
                        and _pl530.get("object_id") == _crate530.id):
                    _release_id530 = _ev530.id
                    break
            if _release_id530 is not None:
                refute_witnessed_release(
                    session, _char530.world_id, offer.id, _release_id530,
                    int(game_timestamp),
                    int(task.started_at or game_timestamp),
                    int(_crate530.location_id))
    except Exception:
        logging.getLogger(__name__).warning(
            "witnessed-release refutation failed", exc_info=True)
    return offer


def _help_offer_valid_at(session: Session, character: Character,
                         task: CharacterTask, params: Dict[str, Any],
                         now: int) -> bool:
    """Validate the HELP_UNLOAD offer + grounded facts (activation/completion)."""
    from app.db.models import Character as _Character
    from app.db.models import NpcOffer, WorldObject
    from app.simulation.engine import _is_offer_crate, find_offer_pier

    offer_id = params.get("offer_id")
    if not isinstance(offer_id, int) or isinstance(offer_id, bool):
        return False
    offer = session.get(NpcOffer, offer_id)
    if (
        offer is None
        or offer.world_id != character.world_id
        or offer.kind != "help_unload"
        or offer.state != "accepted"
        or offer.task_id != task.id
        or offer.player_character_id != character.id
    ):
        return False
    npc = session.get(_Character, offer.npc_character_id)
    if (
        npc is None
        or npc.world_id != character.world_id
        or npc.user_id is not None
        or not npc.alive
    ):
        return False
    if offer.crate_id is None:
        return False
    # populate_existing: phase/meta below decide activation/completion;
    # a stale identity-map row must never false-fail valid work.
    crate = (
        session.query(WorldObject)
        .populate_existing()
        .filter_by(id=offer.crate_id)
        .first()
    )
    pier = find_offer_pier(session, character.world_id)
    if (
        crate is None
        or pier is None
        or crate.world_id != character.world_id
        or crate.location_id != pier.id
        or not _is_offer_crate(crate)
    ):
        return False
    # #489 D8: phase recheck. Planned (activation) requires the crate
    # reserved on deck by this offer; active (completion) requires it
    # carrying by this executor. Unversioned legacy crates (pre-#489
    # in-flight work) skip the phase check — the CAS transitions stamp
    # them on first use.
    from app.simulation.engine import crate_metadata, crate_phase_of

    meta = crate_metadata(crate)
    if "version" in meta:
        phase = crate_phase_of(crate)
        if task.status == TASK_STATUS_PLANNED:
            if phase != "deck" or meta.get("offer_id") != offer.id:
                return False
        elif task.status == "active":
            if (
                phase != "carrying"
                or meta.get("offer_id") != offer.id
                or meta.get("executor_id") != character.id
            ):
                return False
    return True


def _crate_pickup(session: Session, world_id: str, character: Character,
                  task: CharacterTask, params: Dict[str, Any],
                  now: int) -> bool:
    """#489 D8: actual activation picks the crate up (deck -> carrying,
    holder = executor) via a conditional update on the exact object row.
    Returns False when the reservation no longer matches."""
    from app.db.models import NpcOffer, WorldObject
    from app.simulation.engine import (
        _emit_crate_changed,
        crate_metadata,
        crate_projection,
        crate_version_of,
        find_offer_pier,
    )

    offer_id = params.get("offer_id")
    if not isinstance(offer_id, int) or isinstance(offer_id, bool):
        return False
    offer = session.get(NpcOffer, offer_id)
    if offer is None or offer.crate_id is None:
        return False
    # populate_existing: old_raw feeds the pickup CAS below.
    crate = (
        session.query(WorldObject)
        .populate_existing()
        .filter_by(id=offer.crate_id)
        .first()
    )
    pier = find_offer_pier(session, world_id)
    if crate is None or pier is None:
        return False
    before = crate_projection(crate)
    old_raw = crate.object_metadata
    new_meta = crate_metadata(crate)
    new_meta.update({
        "phase": "carrying",
        "offer_id": offer.id,
        "task_id": task.id,
        "executor_id": character.id,
    })
    if "day" not in new_meta:
        new_meta["day"] = int(now) // 1440
    if "deadline" not in new_meta:
        new_meta["deadline"] = new_meta["day"] * 1440 + 1080
    new_meta["version"] = crate_version_of(crate) + 1
    rows = (
        session.query(WorldObject)
        .filter(
            WorldObject.id == crate.id,
            WorldObject.world_id == world_id,
            WorldObject.location_id == pier.id,
            WorldObject.owner_character_id.is_(None),
            WorldObject.object_metadata == old_raw,
        )
        .update(
            {"object_metadata": json.dumps(new_meta, sort_keys=True)},
            synchronize_session=False,
        )
    )
    if int(rows or 0) != 1:
        return False
    session.flush()
    session.expire(crate)
    after = crate_projection(crate)
    _emit_crate_changed(session, world_id, now, crate, "pickup",
                        before, after, actor_id=character.id)
    # #530 D5: pier observers form a falsifiable pickup prediction.
    try:
        from app.social.knowledge import capture_pickup_assumption

        capture_pickup_assumption(
            session, world_id, character, offer, None, int(now),
            int(task.started_at or now), int(pier.id))
    except Exception:
        logging.getLogger(__name__).warning(
            "pickup assumption capture failed", exc_info=True)
    return True


def _reserve_offer_observation(session: Session, world_id: str,
                               character: Character, task: CharacterTask,
                               game_timestamp: int, settings: Settings) -> None:
    """#480 PR-8a D1: reserve the help-completion frame inside a savepoint
    AFTER gameplay flushed. Never commits; failure leaves gameplay intact."""
    from app.db.models import NpcOffer, WorldObject

    offer = (
        session.query(NpcOffer)
        .populate_existing()
        .filter_by(task_id=task.id)
        .first()
    )
    if (
        offer is None
        or offer.state != "completed"
        or offer.observation_id is not None
        or not getattr(getattr(settings, "visual", None),
                       "observations_enabled", False)
    ):
        return
    crate = session.get(WorldObject, offer.crate_id) if offer.crate_id else None
    if crate is None:
        return
    try:
        from app.visual.observation_snapshot import build_snapshot
        from app.visual.observations import reserve_observation_no_commit

        bundle = build_snapshot(
            session, character,
            {"kind": "world_object", "id": int(crate.id)},
            {"kind": "full"}, {"view": "scene"},
        )
        with session.begin_nested():
            obs, _render, _reused = reserve_observation_no_commit(
                session, bundle, character)
            offer.observation_id = obs.id
            offer.updated_at = int(game_timestamp)
            session.add(offer)
            session.flush()
        try:
            from app.visual.observation_worker import wake_observation_consumer
            wake_observation_consumer()
        except Exception:
            pass
    except Exception:
        logging.getLogger(__name__).warning(
            "offer observation reservation failed", exc_info=True)


def enqueue_task(
    session: Session,
    world_id: str,
    character: Character,
    task_type: str,
    source: str,
    params: Dict[str, Any],
    timestamp: int,
    settings: Settings,
    *,
    authority_epoch: Optional[int] = None,
    session_generation: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    now_utc: Optional[float] = None,
) -> Optional[CharacterTask]:
    """
    Adds a task to the character's planned queue.
    Rejects if an active task already exists.

    #399 PR3 step 3: with ``world.presence_authority_enabled`` ON the caller
    must present the live PRESENT lease (``authority_epoch`` +
    ``session_generation``); the accepted task is stamped with a
    ``CharacterTaskAuthority`` row and the command is idempotent by
    ``idempotency_key``. Missing/stale authority raises ``PresenceError``
    before any write. Flag OFF ignores the authority arguments entirely.
    """
    authority_now: Optional[float] = None
    receipt_payload: Optional[Dict[str, Any]] = None
    has_receipt = False
    if arbiter.flag_enabled(settings):
        # #399 PR3 step 3: only a player-sourced command needs the live
        # PRESENT authority. System tick sources (need/ai/utility/...) carry
        # no session and must keep advancing, so they enqueue without it. A
        # system caller that does pass authority kwargs is still validated.
        needs_authority = (
            source == "player"
            or authority_epoch is not None
            or session_generation is not None
        )
        if needs_authority:
            authority_now = arbiter.utc_now(now_utc)
            arbiter.validate_authority(
                session,
                character.id,
                authority_epoch=authority_epoch,
                session_generation=session_generation,
                now_utc=authority_now,
            )
        receipt_payload = {
            "task_type": task_type, "source": source, "params": params,
        }
        has_receipt = bool(idempotency_key) and needs_authority
        if has_receipt:
            # Replay only under the caller's current live authority. A stored
            # outcome returns the original task; a different payload is a
            # command conflict with no second write.
            receipt = lease.get_receipt(
                session,
                character_id=character.id,
                owner_id=character.user_id,
                session_generation=session_generation,
                authority_epoch=authority_epoch,
                idempotency_key=idempotency_key,
                now_utc=authority_now,
            )
            if receipt is not None:
                if lease._payload_hash(receipt_payload) != receipt["payload_hash"]:
                    raise lease.PresenceError(
                        lease.COMMAND_CONFLICT, 409,
                        "idempotency key reused with different payload",
                    )
                task_id = receipt.get("outcome", {}).get("task_id")
                return session.get(CharacterTask, task_id) if task_id else None

    active_task = session.query(CharacterTask).filter_by(
        character_id=character.id, status="active"
    ).first()
    if active_task:
        # #399 PR3 step 3 (F5): record the rejection under the same idempotency
        # key so a later retry replays the rejection instead of creating a
        # task; a conflicting payload still raises COMMAND_CONFLICT.
        if has_receipt:
            lease.put_receipt(
                session,
                character_id=character.id,
                owner_id=character.user_id,
                session_generation=session_generation,
                authority_epoch=authority_epoch,
                idempotency_key=idempotency_key,
                payload=receipt_payload,
                outcome={"task_id": None, "rejected": "active_task"},
                now_utc=authority_now,
            )
        return None

    task = CharacterTask(
        character_id=character.id,
        priority=0, # Simplified for M1
        task_type=task_type,
        status="planned",
        source=source,
        parameters=json.dumps(params),
        created_at=timestamp
    )
    session.add(task)
    session.flush()

    if arbiter.flag_enabled(settings):
        if has_receipt:
            lease.put_receipt(
                session,
                character_id=character.id,
                owner_id=character.user_id,
                session_generation=session_generation,
                authority_epoch=authority_epoch,
                idempotency_key=idempotency_key,
                payload=receipt_payload,
                outcome={"task_id": task.id},
                now_utc=authority_now,
            )
        if authority_epoch is not None:
            arbiter.stamp_authority(
                session,
                task,
                character_id=character.id,
                authority_epoch=authority_epoch,
                source=source,
                now_utc=authority_now,
            )
    return task

def activate(
    session: Session, character: Character, timestamp: int, settings: Settings,
    *,
    authority_epoch: Optional[int] = None,
    session_generation: Optional[str] = None,
    now_utc: Optional[float] = None,
    sources: Optional[tuple[str, ...]] = None,
    exclude_task_ids: Optional[tuple[int, ...]] = None,
    prefer_task_id: Optional[int] = None,
):
    """
    Activates the next planned task for a character.

    #399 PR3 step 3: flag ON requires the live PRESENT lease before the
    planned→active mutation; a stale/missing caller raises ``PresenceError``
    and leaves the task ``planned``. Flag OFF is the legacy path.

    #399 PR4 A3b (C3): ``sources`` narrows activation to the given task
    sources. The tick passes the player sources while the owner holds a live
    PRESENT lease so unstarted AI work is fenced; ``None`` keeps the legacy
    unfiltered query byte-for-byte. ``exclude_task_ids`` removes specific
    planned tasks from consideration (the tick fences player wish work while
    the owner is ABSENT); ``None`` keeps the query unchanged.

    #461 (A04): ``prefer_task_id`` makes one planned task the first
    candidate -- the interrupt route passes the replacement command so it
    starts immediately instead of an older planned task. The candidate is
    still subject to the full check loop below; when the id is absent (or
    not planned for this character) the legacy FIFO order applies.
    """
    # #399 PR3 step 3: a caller that supplies authority kwargs is a
    # player-sourced activation and must hold the live PRESENT lease. System
    # tick calls pass no authority and keep the legacy activation path so the
    # autonomous schedule never freezes under the flag.
    if arbiter.flag_enabled(settings) and (
        authority_epoch is not None or session_generation is not None
    ):
        arbiter.validate_authority(
            session,
            character.id,
            authority_epoch=authority_epoch,
            session_generation=session_generation,
            now_utc=arbiter.utc_now(now_utc),
        )

    next_task_query = session.query(CharacterTask).filter_by(
        character_id=character.id, status="planned"
    )
    if sources is not None:
        next_task_query = next_task_query.filter(
            CharacterTask.source.in_(sources)
        )
    if exclude_task_ids:
        next_task_query = next_task_query.filter(
            ~CharacterTask.id.in_(exclude_task_ids)
        )
    # #461 review: ONE ordered candidate list, built once. A ready chain
    # dependent (its chain root already completed) sorts before unrelated
    # planned tasks, then by id -- after a replacement MOVE completes, its
    # queued action starts before older FIFO work. Unrelated tasks keep FIFO
    # by id. Keys are O(1) per task (authority row by pk, root by id), never
    # a scan of completed history, and the planned queue is small.
    candidates = list(next_task_query.order_by(CharacterTask.id))
    # #461 (A04): the ready-dependent-first order is arbiter flag-gated;
    # flag OFF keeps the legacy pure FIFO-by-id queue.
    if arbiter.flag_enabled(settings):
        candidates.sort(key=lambda task: _continuation_sort_key(session, task))
    # #461 (A04): the replacement command is the first candidate. If it is
    # not planned (already advanced, fenced or foreign) the ordered list is
    # used unchanged.
    if prefer_task_id is not None:
        for index, task in enumerate(candidates):
            if task.id == prefer_task_id:
                candidates.insert(0, candidates.pop(index))
                break
    next_task = candidates[0] if candidates else None

    # M2 (#441): the wish checks apply per candidate inside the loop below.
    # Autonomous activation inherits no authority from an earlier presence:
    # a planned task linked to an accepted wish may start only under the live
    # PRESENT lease's CURRENT epoch (checked when the caller presents no
    # authority). Factual revalidation runs for every ownerful activation:
    # acceptance proved the facts of that moment, activation must prove them
    # again (the action may have left the configuration, the character may be
    # unavailable, another task may hold it busy, or an explicit target may
    # be depleted). Both record only terminal_reason -- status, task_id and
    # history stay untouched, historical authority is never rebound -- and
    # the activation moves on without cancelling the task.
    check_stale_authority = (
        arbiter.flag_enabled(settings)
        and authority_epoch is None
        and session_generation is None
        and getattr(character, "user_id", None) is not None
    )
    check_availability = (
        arbiter.flag_enabled(settings)
        and getattr(character, "user_id", None) is not None
    )
    live_epoch = (
        _live_presence_epoch(session, character, settings)
        if check_stale_authority and next_task is not None
        else None
    )

    # A06 (#460): ONE candidate loop -- every check applies to a candidate
    # BEFORE it may start, and advancing for any reason re-runs the full
    # sequence on the next candidate (a corrupt step's cancelled root is
    # rechecked for its dependent, and the wish checks are rerun after any
    # advance):
    #  * malformed persisted parameters must never abort the tick: the task
    #    is settled terminally (corrupt_parameters) and activation moves on.
    #    The inventoried cancellation writer performs the literal status
    #    assignment and merges the reason (unparseable parameters are
    #    replaced with a fresh object carrying only the reason);
    #  * a dependent step never starts once its prerequisite is terminal
    #    without completing: it is settled with an explicit reason
    #    (prerequisite_cancelled; its parameters, incl. gradual-restore
    #    markers, are preserved) and activation moves on;
    #  * an accepted wish under stale authority or with invalid facts records
    #    its non-running outcome (terminal_reason only) and activation moves
    #    on without touching the task.
    # ``started_at`` stays untouched in every advancing case -- the task
    # never ran.
    params: Any = None
    candidate_index = 0
    while next_task is not None:
        try:
            params = json.loads(next_task.parameters)
        except (TypeError, ValueError):
            params = None
        if not isinstance(params, dict):
            _cancel_planned_task(next_task, "corrupt_parameters", timestamp)
            _settle_goal_for_task(
                session, next_task, "queued", timestamp, requeue=True
            )
            # A cancelled task must not leave its accepted wish live forever
            # (it would keep blocking same-key proposals): reconcile the ONE
            # wish owner; terminal/missing wishes are no-ops.
            settle_wish_for_task(
                session, next_task, WISH_STATUS_CANCELLED, timestamp,
                terminal_reason="corrupt_parameters",
            )
        else:
            chain_id = _task_chain_id(session, next_task)
            root = (
                _chain_root(session, next_task, chain_id)
                if chain_id is not None else None
            )
            if root is None or root.status not in ("cancelled", "failed"):
                # #461 (A04): a ready chain dependent (completed root) must
                # still hold its facts before it starts -- the prerequisite
                # MOVE may have left the target depleted or the step needing
                # another move. Refused or needs_move: cancel with an
                # explicit reason, settle goal+wish, advance to the next
                # candidate. Non-chain tasks keep the legacy path.
                # #461 review: revalidation is arbiter flag-gated; flag OFF
                # activates ready dependents exactly as base (completion-time
                # checks still apply).
                dependent_holds = True
                validated_params: Optional[Dict[str, Any]] = None
                if (
                    arbiter.flag_enabled(settings)
                    and root is not None
                    and root.status == "completed"
                ):
                    dependent_holds, validated = _dependent_facts_hold(
                        session, character, next_task, timestamp,
                        settings, params,
                    )
                    validated_params = validated
                if (
                    dependent_holds
                    and next_task.task_type == HELP_UNLOAD_TASK_TYPE
                    and not _help_offer_valid_at(
                        session, character, next_task, params, timestamp
                    )
                ):
                    _cancel_planned_task(
                        next_task, "offer_unavailable", timestamp
                    )
                    settle_offer_for_task(
                        session, next_task, "cancelled", timestamp
                    )
                    dependent_holds = False
                if not dependent_holds:
                    _cancel_planned_task(
                        next_task, "prerequisite_unavailable", timestamp
                    )
                    _settle_goal_for_task(
                        session, next_task, "queued", timestamp, requeue=True
                    )
                    settle_wish_for_task(
                        session, next_task, WISH_STATUS_CANCELLED, timestamp,
                        terminal_reason="prerequisite_unavailable",
                    )
                else:
                    if validated_params is not None:
                        # #461 review: rebind the persisted parameters to the
                        # target the revalidation actually approved (e.g. the
                        # next food item after the first depleted during the
                        # prerequisite MOVE), preserving persisted chain and
                        # gradual-restore markers.
                        persisted = _task_parameters(next_task)
                        merged = {**persisted, **validated_params}
                        for key in ("chain_id", "restored_until", "reason"):
                            if key in persisted:
                                merged[key] = persisted[key]
                        next_task.parameters = json.dumps(merged)
                        params = merged
                    wish = None
                    if check_stale_authority or check_availability:
                        wish = (
                            session.query(CharacterWish)
                            .filter_by(
                                task_id=next_task.id,
                                status=WISH_STATUS_ACCEPTED,
                            )
                            .first()
                        )
                    # #529 (D6): a resident MOVE re-proves its route at
                    # activation; an invalid route is cancelled and the
                    # plan settles as refused instead of teleporting.
                    resident_move_invalid = (
                        next_task.task_type == "MOVE"
                        and resident_planner.is_resident_task(next_task)
                        and not resident_planner.validate_move_params(
                            session, character.world_id, character, params
                        )
                    )
                    if resident_move_invalid:
                        _cancel_planned_task(
                            next_task, "route_unavailable", timestamp
                        )
                        resident_planner.settle_task_outcome(
                            session, character.world_id, character,
                            next_task, "cancelled", timestamp, settings,
                        )
                    elif (
                        wish is not None
                        and check_stale_authority
                        and (
                            live_epoch is None
                            or int(wish.authority_epoch) != live_epoch
                        )
                    ):
                        wish.terminal_reason = "stale_authority"
                    elif (
                        wish is not None
                        and check_availability
                        and _wish_unavailable_at_activation(
                            session, character, wish, settings
                        )
                    ):
                        wish.terminal_reason = "unavailable_at_activation"
                    else:
                        break
            else:
                _cancel_planned_task(
                    next_task, "prerequisite_cancelled", timestamp
                )
                _settle_goal_for_task(
                    session, next_task, "queued", timestamp, requeue=True
                )
                # Same reconciliation as the corrupt branch: the cancelled
                # dependent's linked wish is settled, never left accepted.
                settle_wish_for_task(
                    session, next_task, WISH_STATUS_CANCELLED, timestamp,
                    terminal_reason="prerequisite_cancelled",
                )
        candidate_index += 1
        next_task = (
            candidates[candidate_index]
            if candidate_index < len(candidates) else None
        )

    if not next_task:
        return None

    duration = 0

    if next_task.task_type == "MOVE":
        # Duration is the precomputed total travel time along the path
        duration = params.get("total_minutes", 0)
    elif next_task.task_type == HELP_UNLOAD_TASK_TYPE:
        # #480 PR-8a: internal help task has a fixed server duration.
        duration = HELP_UNLOAD_DURATION_MINUTES
    else:
        # duration_minutes from config
        duration = getattr(settings.actions, next_task.task_type).duration_minutes

    # #489 D8: HELP activation rechecks the reservation and picks the
    # crate up (deck -> carrying) before the task goes active. A lost CAS
    # cancels the planned task and settles its offer (crate release is a
    # no-op when another reservation holds the cargo).
    if next_task.task_type == HELP_UNLOAD_TASK_TYPE:
        if not _crate_pickup(
            session, character.world_id, character, next_task, params,
            timestamp
        ):
            _cancel_planned_task(next_task, "offer_unavailable", timestamp)
            settle_offer_for_task(
                session, next_task, "cancelled", timestamp
            )
            return None

    next_task.status = "active"
    next_task.started_at = timestamp
    next_task.ends_at = timestamp + duration
    # #400 W2-B: ``running`` is derived ONLY here, at the actual activation.
    settle_wish_for_task(
        session, next_task, WISH_STATUS_RUNNING, timestamp
    )
    # #532 fix round: row-bound agreement tasks share ONE interval from
    # the proposal params, so a guest activating late (e.g. after an
    # IDLE rest whose ends_at lies hours ahead) still runs the agreed
    # window with its host. Params never bind identity — live rows do.
    if next_task.task_type == "SHARED_MEAL":
        try:
            from app.social import resident_proposals as _props532a

            _bound532, _role532 = _props532a.proposal_role_for_task(
                session, next_task)
            if _bound532 is not None:
                _pparams532 = (
                    _bound532.params
                    if isinstance(_bound532.params, dict) else {})
                if _pparams532.get("start_at") is not None \
                        and _pparams532.get("ends_at") is not None:
                    next_task.started_at = int(_pparams532["start_at"])
                    next_task.ends_at = int(_pparams532["ends_at"])
                if _role532 == "host":
                    _props532a.claim_proposal_state(
                        session, _bound532.id, ("accepted",), "running",
                        int(timestamp))
        except Exception:
            logging.getLogger(__name__).warning(
                "proposal activation binding failed", exc_info=True)
    session.flush()
    return next_task

def complete_task(
    session: Session,
    world_id: str,
    character: Character,
    task: CharacterTask,
    game_timestamp: int,
    settings: Settings
):
    """
    Performs the mutation logic for completed tasks.
    """
    params = json.loads(task.parameters)
    task_type = task.task_type
    # #480 PR-8a: duplicate terminal calls are no-ops before any side effect.
    if getattr(task, "status", None) in ("completed", "failed", "cancelled"):
        return
    # #532 fix round CRITICAL: agreement identity is bound by LIVE
    # host/guest task rows only — forged params bind nothing.
    _prop_bound532 = None
    _prop_role532 = None
    _guest_started532 = False
    if task_type == "SHARED_MEAL":
        try:
            from app.social import resident_proposals as _props532c

            _prop_bound532, _prop_role532 = (
                _props532c.proposal_role_for_task(session, task))
        except Exception:
            _prop_bound532, _prop_role532 = None, None

    # #489 D10: enriched HELP completion payload (filled by the HELP branch).
    help_event_extra: Dict[str, Any] = {}

    if task_type == "SLEEP":
        # Restore already handled gradually in progress_tick
        pass

    elif task_type == "EAT":
        obj_id = params.get("object_id")
        if obj_id:
            # Guard: Ensure object exists and has quantity
            from app.db.models import WorldObject
            obj = session.query(WorldObject).get(obj_id)
            if not obj or obj.quantity < 1:
                fail_task(session, world_id, character, task, game_timestamp, "еда кончилась")
                return

            consume_object(session, world_id, game_timestamp, obj_id, 1, character.id)

    elif task_type == "DRINK":
        from app.db.models import ResourceBalance
        community_org = (
            session.query(Organization)
            .filter_by(world_id=world_id, type="community")
            .first()
        )
        drink_amount = settings.economy.water_per_drink
        if community_org:
            # Guard: re-check balance at completion time (validator raced
            # with other characters in the same tick).
            water_balance = (
                session.query(ResourceBalance)
                .filter_by(
                    world_id=world_id, resource_key="water",
                    owner_type="organization", owner_id=str(community_org.id)
                )
                .first()
            )
            if not water_balance or water_balance.quantity < drink_amount:
                fail_task(session, world_id, character, task, game_timestamp, "вода кончилась")
                return
            adjust_resource(
                session, world_id, "water", "organization", str(community_org.id),
                -drink_amount, game_timestamp
            )

    elif task_type == "WORK":
        # Material results handled by daily tick (salary)
        pass

    elif task_type == "MOVE":
        # #529 (D6): a resident MOVE re-proves route/origin/duration/access
        # at arrival; an invalid arrival is refused with no location change.
        if resident_planner.is_resident_task(task) and not resident_planner.validate_move_params(
            session, world_id, character, params
        ):
            fail_task(session, world_id, character, task, game_timestamp,
                      "цель недоступна")
            return
        # Final path node
        path = params.get("path", [])
        if path:
            character.location_id = path[-1]
            # #82 (A3): spec payload for the client state machine
            # (interpreting → travelling → arrived).
            log_event(
                session, world_id, game_timestamp, EventType.CHARACTER_MOVED,
                actor_id=character.id,
                payload={
                    "character_id": character.id,
                    "from_location": params.get("from"),
                    "to_location": character.location_id,
                    "arrived_at": game_timestamp,
                }
            )

    elif task_type == "BUY_ITEM":
        obj_id = params.get("object_id")
        price = params.get("price", 0)
        if obj_id:
            # Guards: re-check funds and stock at completion time (the
            # validator raced with other characters in the same tick).
            from app.db.models import WorldObject
            from app.economy import get_balance
            stock_obj = session.query(WorldObject).get(obj_id)
            if not stock_obj or stock_obj.quantity < 1:
                fail_task(session, world_id, character, task, game_timestamp, "запасы кончились")
                return

            char_acc = (
                session.query(Account)
                .filter_by(owner_type="character", owner_id=character.id)
                .one()
            )
            if get_balance(session, char_acc.id) < price:
                fail_task(session, world_id, character, task, game_timestamp, "не хватило денег")
                return

            shop_org = (
                session.query(Organization)
                .filter_by(world_id=world_id, type="business")
                .first()
            )
            shop_acc = (
                session.query(Account)
                .filter_by(owner_type="organization", owner_id=str(shop_org.id))
                .one()
            )

            economy_transfer(
                session, world_id, game_timestamp, char_acc.id, shop_acc.id,
                price, reason="PURCHASE"
            )

            # 2. Transfer object
            transfer_object(
                session, world_id, game_timestamp, obj_id, 1,
                new_owner_character_id=character.id, location_id=character.location_id
            )

            log_event(
                session, world_id, game_timestamp, EventType.PURCHASE,
                actor_id=character.id,
                payload={"object_id": obj_id, "price": price}
            )

    elif task_type == "TRAVEL_EXTERNAL":
        # M7 (SPEC §39): off-island trip completion.
        # Order: DEPARTED -> ledger/purchases/heal -> RETURNED.
        from app.db.models import ExternalService
        from app.economy import get_balance as _get_balance

        service = session.get(ExternalService, params.get("service_id"))
        purpose = params.get("purpose", "")
        travel_cost = int(params.get("travel_cost", 0))
        basket_cost = int(params.get("basket_cost", 0))
        items = params.get("items") or {}
        # 013: supply/demand — final price = base × live multiplier
        if service is not None and basket_cost > 0:
            basket_cost = int(
                round(basket_cost * getattr(service, "price_multiplier", 1.0))
            )

        if service is None or service.world_id != world_id:
            fail_task(session, world_id, character, task, game_timestamp, "услуга недоступна")
            return

        log_event(
            session, world_id, game_timestamp, EventType.TRAVEL_EXTERNAL_DEPARTED,
            actor_id=character.id,
            payload={"service_id": service.id, "purpose": purpose,
                     "travel_cost": travel_cost},
        )

        char_acc = (
            session.query(Account)
            .filter_by(owner_type="character", owner_id=character.id)
            .one()
        )
        if _get_balance(session, char_acc.id) < travel_cost + basket_cost:
            fail_task(
                session, world_id, character, task, game_timestamp,
                "не хватило денег на дорогу",
            )
            return

        spent = 0
        # Ferry cost -> business org (ferry operator stand-in)
        business = (
            session.query(Organization)
            .filter_by(world_id=world_id, type="business")
            .first()
        )
        from app.inventory import create_object  # noqa: F401 (branch scope)

        if business is not None and travel_cost > 0:
            business_acc = (
                session.query(Account)
                .filter_by(owner_type="organization", owner_id=str(business.id))
                .one()
            )
            economy_transfer(
                session, world_id, game_timestamp, char_acc.id, business_acc.id,
                travel_cost, reason="EXTERNAL_TRAVEL",
            )
            spent += travel_cost

        # Purchase basket: transfer + new inventory objects (external import)
        if items and service.service_type == "purchase":
            if basket_cost > 0:
                business_acc = (
                    session.query(Account)
                    .filter_by(owner_type="organization", owner_id=str(business.id))
                    .one()
                )
                economy_transfer(
                    session, world_id, game_timestamp, char_acc.id, business_acc.id,
                    basket_cost, reason="EXTERNAL_PURCHASE",
                )
                spent += basket_cost
            for item_type, qty in items.items():
                create_object(
                    session, world_id, item_type, character.location_id, qty,
                    owner_character_id=character.id,
                    metadata={"source": "external_purchase",
                              "external_location_id": service.external_location_id},
                )

        healed = 0.0
        if service.service_type == "treatment":
            from app.db.models import CharacterHealth
            health = session.get(CharacterHealth, character.id)
            if health is not None:
                heal_amount = float(service.heal_amount or 0.0)
                before = health.health
                health.health = min(100.0, health.health + heal_amount)
                healed = round(health.health - before, 2)

        log_event(
            session, world_id, game_timestamp, EventType.TRAVEL_EXTERNAL_RETURNED,
            actor_id=character.id,
            payload={"purpose": purpose, "spent": spent, "items": items,
                     "healed": healed},
        )

    elif task_type == "CREATIVE_WORK":
        # #465 (044-P1): creativity pilot — consume 1 wood_pile, create one
        # craft_keepsake at the workshop, log CREATIVE_WORK_COMPLETED.
        from app.db.models import CharacterPersonality, Location, WorldObject
        from app.inventory import create_object

        # #465 review: resolve the workshop from the WORLD only — never from
        # caller-supplied params (forged workshop_id = arbitrary keepsake
        # location). Same lookup the validator uses.
        workshop = (
            session.query(Location)
            .filter_by(world_id=character.world_id, type="workshop")
            .order_by(Location.id)
            .first()
        )
        if workshop is None:
            fail_task(session, world_id, character, task, game_timestamp,
                      "нет мастерской")
            return
        workshop_id = workshop.id

        rows = (
            session.query(WorldObject)
            .filter_by(
                world_id=world_id,
                owner_character_id=character.id,
                object_type="wood_pile",
            )
            .order_by(WorldObject.id)
            .all()
        )
        if sum(row.quantity for row in rows) < 1:
            fail_task(session, world_id, character, task, game_timestamp,
                      "не хватает материалов")
            return
        left = 1
        for row in rows:
            if left <= 0:
                break
            if row.quantity <= 0:
                session.delete(row)
                continue
            use = min(row.quantity, left)
            consume_object(
                session, world_id, game_timestamp, row.id, use, character.id
            )
            left -= use

        # Quality from the canonical openness axis; neutral 50 without a row.
        personality = session.get(CharacterPersonality, character.id)
        quality = int(personality.openness) if personality is not None else 50
        new_obj = create_object(
            session, world_id, "craft_keepsake",
            location_id=workshop_id,
            quantity=1, owner_character_id=character.id,
            metadata={"quality": quality, "made_at": game_timestamp},
        )
        log_event(
            session, world_id, game_timestamp,
            EventType.CREATIVE_WORK_COMPLETED, actor_id=character.id,
            payload={"object_id": new_obj.id, "quality": quality,
                     "minutes": settings.actions.CREATIVE_WORK.duration_minutes},
        )

    elif task_type == "CONSTRUCT":
        # 012 (§75): construction — resources consumed at completion,
        # new object created at the character's location (§75 pipeline).
        from app.db.models import WorldObject
        from app.inventory import create_object

        object_type = params.get("object_type", "")
        costs = settings.construction.costs.get(object_type)
        if costs is None:
            fail_task(session, world_id, character, task, game_timestamp,
                      "неизвестный чертёж")
            return
        required = costs.get("required_items", {})
        for item_type, qty in required.items():
            owned = (
                session.query(WorldObject)
                .filter_by(
                    world_id=world_id,
                    owner_character_id=character.id,
                    object_type=item_type,
                )
                .all()
            )
            if sum(o.quantity for o in owned) < qty:
                fail_task(session, world_id, character, task,
                          game_timestamp, "не хватает материалов")
                return
        for item_type, qty in required.items():
            left = qty
            rows = (
                session.query(WorldObject)
                .filter_by(
                    world_id=world_id,
                    owner_character_id=character.id,
                    object_type=item_type,
                )
                .order_by(WorldObject.id)
                .all()
            )
            for row in rows:
                if left <= 0:
                    break
                take = min(row.quantity, left)
                row.quantity -= take
                left -= take
                if row.quantity <= 0:
                    session.delete(row)
        new_obj = create_object(
            session, world_id, object_type,
            location_id=character.location_id,
            quantity=1, owner_character_id=character.id,
            metadata={"constructed_day": game_timestamp // 1440},
        )
        log_event(
            session, world_id, game_timestamp,
            EventType.CONSTRUCTED, actor_id=character.id,
            payload={"object_id": new_obj.id,
                     "object_type": object_type},
        )

    elif task_type == "SOCIALIZE":
        from app.db.models import Character, Relationship
        from app.social.affection import apply_socialize_affection

        # Target locked at decision time (validator enqueued the MOVE toward
        # them). The interaction applies at completion if the target is still
        # alive — physical co-location is a decision-time property; with
        # synchronized schedules the target may legally move during the
        # 30-minute window (known M2 simplification, documented in spec).
        target_id = params.get("target_id")
        target_char = (
            session.query(Character)
            .filter_by(id=target_id, world_id=world_id)
            .first()
            if target_id else None
        )
        # #529 (D6): resident SOCIALIZE binds the exact target -- a busy,
        # refusing or departed partner replans, never substitutes.
        if resident_planner.is_resident_task(task) and (
            not target_char
            or not target_char.alive
            or target_char.location_id != character.location_id
            or resident_planner.target_busy_during(
                session, target_char.id,
                task.started_at or 0, task.ends_at or 0,
            )
            # #531 D7: completion-time consent recheck for bound actions.
            or resident_planner.partner_refuses(
                session, world_id, character.id,
                target_char.id if target_char else None, settings,
            )
        ):
            fail_task(session, world_id, character, task, game_timestamp,
                      "цель недоступна")
            return
        if not target_char or not target_char.alive:
            # Enqueued target died: fall back to the best co-located alive
            # candidate; if none, complete as a no-op (restore already
            # applied, no events, no mutation).
            co_located = session.query(Character).filter(
                Character.world_id == world_id,
                Character.alive,
                Character.location_id == character.location_id,
                Character.id != character.id,
            ).all()
            scored = []
            for c in co_located:
                a, b = sorted([character.id, c.id])
                rel = session.query(Relationship).filter_by(
                    world_id=world_id, character_a=a, character_b=b
                ).first()
                aff = (
                    rel.affection if rel else settings.social.initial_affection
                )
                scored.append((aff, c.id, c))
            scored.sort(key=lambda x: (-x[0], x[1]))
            target_char = next(
                (c for aff, _cid, c in scored
                 if aff > settings.social.refusal_threshold),
                None,
            )
        if target_char is None:
            pass
        else:
            target_id = target_char.id
            # 1. Lazy row creation (kept here — the conflict path and the
            # band-crossing events below need the live row; the scalar
            # mutation itself rides with the shared helper).
            a, b = sorted([character.id, target_id])
            rel = session.query(Relationship).filter_by(
                world_id=world_id, character_a=a, character_b=b
            ).first()

            if not rel:
                rel = Relationship(
                    world_id=world_id, character_a=a, character_b=b,
                    affection=settings.social.initial_affection, updated_at=game_timestamp
                )
                session.add(rel)
                session.flush()

            # affection_before from the live row (stale params ignored).
            affection_before = rel.affection

            # #183: the scalar affection mutation IS the shared SOCIALIZE
            # rule — extracted to app.social.affection so the HTTP dialogue
            # encounter applies the exact same math (affection-only: the
            # helper writes affection + updated_at and nothing else). The
            # conflict-path side effects below stay here, gated on the same
            # fresh-value condition.
            affection_delta = apply_socialize_affection(
                session, world_id, character.id, target_id,
                game_timestamp, settings,
            )

            if affection_before < -30:
                # Conflict path — side effects only (the -5.0 affection
                # mutation rode with the helper above).

                # Both participants get stress += 5.0
                from app.db.models import CharacterHealth
                for cid in [character.id, target_id]:
                    health = (
                        session.query(CharacterHealth)
                        .filter_by(character_id=cid)
                        .first()
                    )
                    if health is None:
                        continue  # defensive: participant without a health row
                    health.stress = max(0.0, min(100.0, health.stress + 5.0))

                conflict_event_id = log_event(
                    session, world_id, game_timestamp, EventType.CONFLICT,
                    actor_id=character.id, target_id=target_id,
                    payload={
                        "affection_before": affection_before,
                        "affection_after": rel.affection,
                        "stress_delta": 5.0
                    }
                )

                # M3 R4: enforce the no_conflict law (gate R1 inside — zero
                # DB access when org laws are disabled; byte-identity kept).
                from app.policies.org import enforce_no_conflict
                enforce_no_conflict(
                    session, world_id, settings, game_timestamp,
                    conflict_event_id, [character.id, target_id]
                )

                # M4 R7: conflict triggers an LLM decision request per
                # participant (gate R1 inside; <= 1 per character per day).
                from app.ai.gateway import enqueue_decide
                for cid in (character.id, target_id):
                    enqueue_decide(
                        session, world_id, settings, cid, conflict_event_id,
                        EventType.CONFLICT.value, game_timestamp
                    )

            affection_after = rel.affection
            # (rel.updated_at = game_timestamp is written by the shared
            # helper — #183.)

            # 2. Events
            # SOCIAL_INTERACTION
            social_event_id = log_event(
                session, world_id, game_timestamp, EventType.SOCIAL_INTERACTION,
                actor_id=character.id, target_id=target_id,
                payload={
                    "target_id": target_id,
                    "duration": task.ends_at - task.started_at,
                    "affection_delta": affection_delta,
                    "affection_after": affection_after
                }
            )
            # #530 D5: an ordinary NPC-NPC interaction passes ONE
            # directly learned, shareable fact teller -> recipient.
            if character.user_id is None and target_char.user_id is None:
                try:
                    from app.social.knowledge import tell_rumor

                    tell_rumor(session, world_id, character.id, target_id,
                               int(game_timestamp),
                               acquired_event_id=int(social_event_id))
                except Exception:
                    logging.getLogger(__name__).warning(
                        "rumor telling failed", exc_info=True)

            # RELATIONSHIP_CHANGED (band crossing)
            def get_band(aff):
                if aff < -30:
                    return "conflicted"
                if aff < 10:
                    return "stranger"
                if aff < 50:
                    return "acquaintance"
                return "friend"

            band_before = get_band(affection_before)
            band_after = get_band(affection_after)
            if band_before != band_after:
                event_id = log_event(
                    session, world_id, game_timestamp, EventType.RELATIONSHIP_CHANGED,
                    actor_id=character.id, target_id=target_id,
                    payload={
                        "band": band_after,
                        "affection_before": affection_before,
                        "affection_after": affection_after
                    }
                )
                # Record in RelationshipEvent table
                from app.db.models import RelationshipEvent
                session.add(RelationshipEvent(
                    world_id=world_id, character_a=a, character_b=b,
                    event_type=EventType.RELATIONSHIP_CHANGED.value,
                    impact=affection_delta,
                    event_id=event_id,
                    game_timestamp=game_timestamp
                ))

    elif task_type == "SHARED_MEAL" and _prop_role532 == "guest":
        # #532 fix round: guest completion checks proposal state — a
        # departed/failed host settles the agreement (safety net; the
        # fail_task hook normally settles first). Occupation only.
        try:
            from app.social import resident_proposals as _props532g

            if _prop_bound532 is not None \
                    and _prop_bound532.state in ("accepted", "running"):
                _host_task532 = session.get(
                    CharacterTask, _prop_bound532.host_task_id)
                if _host_task532 is not None and _host_task532.status in (
                        "failed", "cancelled"):
                    _props532g.settle_proposal_for_task(
                        session, task, "failed", int(game_timestamp),
                        settings=settings, reason_code="task_failed")
        except Exception:
            logging.getLogger(__name__).warning(
                "guest proposal state check failed", exc_info=True)

    elif task_type == "SHARED_MEAL" and _prop_role532 != "guest":
        # #532 D3: an agreed-meal GUEST task is occupation only — it
        # falls through to the completed tail with no consumption,
        # restoration, affection or social event. The host owns effects.
        # #466 (044-P2 §6.2): social pilot — consume exactly 2 kitchen food
        # units, restore hunger (EAT rate) and social (SOCIALIZE rate) for
        # BOTH participants, apply the SOCIALIZE affection rule, log
        # SOCIAL_INTERACTION with activity="shared_meal".
        from app.db.models import (
            Character,
            CharacterNeeds,
            Location,
            Relationship,
            WorldObject,
        )
        from app.social.affection import apply_socialize_affection

        # Resolve the kitchen from the WORLD only — never from caller-supplied
        # params (same discipline as CREATIVE_WORK).
        kitchen = (
            session.query(Location)
            .filter_by(world_id=world_id, type="kitchen")
            .order_by(Location.id)
            .first()
        )
        if kitchen is None:
            fail_task(session, world_id, character, task, game_timestamp,
                      "нет кухни")
            return

        # Target locked at decision time: alive is required, physical
        # co-location is a decision-time property (same as SOCIALIZE — the
        # target may legally move during the 45-minute window).
        target_id = params.get("target_id")
        # Fix round CRITICAL: a bound host's partner comes from the
        # live proposal row, never from (possibly forged) params.
        if _prop_bound532 is not None and _prop_role532 == "host":
            target_id = _prop_bound532.recipient_id
        target_char = (
            session.query(Character)
            .filter_by(id=target_id, world_id=world_id)
            .first()
            if target_id else None
        )
        if not target_char or not target_char.alive:
            fail_task(session, world_id, character, task, game_timestamp,
                      "цель недоступна")
            return

        # #529 (D6): a resident meal binds the exact partner and exactly
        # the bound community-owned food units -- atomic recheck before
        # any consumption, never player-owned stock, no double spend.
        resident_bindings = (
            params.get("food_bindings")
            if resident_planner.is_resident_task(task) else None
        )
        if resident_planner.is_resident_task(task):
            if (
                target_char.location_id != kitchen.id
                or character.location_id != kitchen.id
                or resident_planner.target_busy_during(
                    session, target_char.id,
                    task.started_at or 0, task.ends_at or 0,
                    exclude_task_id=resident_planner.proposal_partner_task_id(
                        session, task),
                )
                # #531 D7: completion-time consent recheck for bound actions.
                or resident_planner.partner_refuses(
                    session, world_id, character.id, target_char.id, settings,
                )
            ):
                fail_task(session, world_id, character, task, game_timestamp,
                          "цель недоступна")
                return
            community_org = (
                session.query(Organization)
                .filter_by(world_id=world_id, type="community")
                .first()
            )
            bound_ok = bool(resident_bindings)
            for binding in resident_bindings or []:
                row = session.get(WorldObject, binding.get("object_id"))
                if (
                    row is None
                    or row.quantity < int(binding.get("quantity", 0))
                    or row.location_id != kitchen.id
                    or community_org is None
                    or row.owner_organization_id != community_org.id
                ):
                    bound_ok = False
                    break
            if not bound_ok:
                fail_task(session, world_id, character, task, game_timestamp,
                          "еда кончилась")
                return
            # #532 fix round: single pair settlement at the first due
            # boundary. The guest must have started on the shared
            # interval (or completed its occupation); a guest still
            # planned at settlement fails the whole pair (below).
            if _prop_bound532 is not None and _prop_role532 == "host":
                _guest_task532 = session.get(
                    CharacterTask, _prop_bound532.guest_task_id)
                if _guest_task532 is None \
                        or _guest_task532.status in ("failed", "cancelled"):
                    fail_task(session, world_id, character, task,
                              game_timestamp, "цель недоступна")
                    return
                if _guest_task532.started_at is None:
                    # Fix round 3 (MAJOR-2 residual): pair settlement
                    # drives BOTH tasks at the shared boundary. If the
                    # guest task is next in the guest's queue and the
                    # guest is present/eligible, its occupation runs
                    # now as part of the pair settlement (never hours
                    # later). Otherwise the pair settles FAILED with
                    # zero meal effects — fail_task settles the
                    # proposal, releases the guest, and captures
                    # failure records rooted at this failure event.
                    _guest_char532 = session.get(
                        Character, _guest_task532.character_id)
                    _pparams532 = (
                        _prop_bound532.params
                        if isinstance(_prop_bound532.params, dict) else {})
                    _ran532 = False
                    if _guest_char532 is not None \
                            and _guest_char532.alive \
                            and _guest_char532.location_id == kitchen.id:
                        _first_planned532 = (
                            session.query(CharacterTask)
                            .filter_by(
                                character_id=_guest_char532.id,
                                status="planned")
                            .order_by(CharacterTask.id)
                            .first())
                        _active_other532 = (
                            session.query(CharacterTask)
                            .filter_by(
                                character_id=_guest_char532.id,
                                status="active")
                            .first())
                        if _first_planned532 is not None \
                                and _first_planned532.id == _guest_task532.id \
                                and (_active_other532 is None
                                     or _active_other532.task_type == "IDLE"):
                            _act532 = activate(
                                session, _guest_char532,
                                int(_pparams532.get(
                                    "start_at", game_timestamp)),
                                settings)
                            if _act532 is not None \
                                    and _act532.id == _guest_task532.id:
                                _merge_task_parameters(
                                    _act532, settled_without_run=True)
                                complete_task(
                                    session, world_id, _guest_char532,
                                    _act532,
                                    int(_pparams532.get(
                                        "ends_at", game_timestamp)),
                                    settings)
                                _ran532 = True
                    if not _ran532:
                        fail_task(session, world_id, character, task,
                                  game_timestamp, "цель недоступна")
                        return
                    # Guest ran only via settlement drive: meal effects
                    # proceed (S1 semantics), but no participation
                    # capture — the guest never advanced on its own.
                else:
                    _guest_started532 = True
            # #532 D3: conditional running->completed claim BEFORE any
            # effect, in this same transaction. A lost claim (already
            # settled by partner failure/cancel) fails this task with
            # zero consumption — exactly one settlement per agreement.
            if _prop_bound532 is not None and _prop_role532 == "host":
                from app.social import resident_proposals as _props532

                if not _props532.claim_proposal_state(
                        session, _prop_bound532.id, ("accepted", "running"),
                        "completed", int(game_timestamp)):
                    fail_task(session, world_id, character, task,
                              game_timestamp, "цель недоступна")
                    return
            for binding in resident_bindings:
                consume_object(
                    session, world_id, game_timestamp,
                    binding["object_id"], int(binding["quantity"]),
                    character.id,
                )
        else:
            # Insufficient stock at completion -> fail without partial effects.
            food_rows = (
                session.query(WorldObject)
                .filter(
                    WorldObject.world_id == world_id,
                    WorldObject.location_id == kitchen.id,
                    WorldObject.object_type.like("food%"),
                )
                .order_by(WorldObject.id)
                .all()
            )
            if sum(row.quantity for row in food_rows) < 2:
                fail_task(session, world_id, character, task, game_timestamp,
                          "еда кончилась")
                return

            # Consume exactly 2 units — one ITEM_CONSUMED event per unit (EAT
            # consumes one unit per event).
            for _ in range(2):
                row = (
                    session.query(WorldObject)
                    .filter(
                        WorldObject.world_id == world_id,
                        WorldObject.location_id == kitchen.id,
                        WorldObject.object_type.like("food%"),
                        WorldObject.quantity >= 1,
                    )
                    .order_by(WorldObject.id)
                    .first()
                )
                if row is None:
                    fail_task(session, world_id, character, task,
                              game_timestamp, "еда кончилась")
                    return
                consume_object(
                    session, world_id, game_timestamp, row.id, 1, character.id
                )

        # Restore hunger (EAT rate) and social (SOCIALIZE rate) over the meal
        # duration for BOTH participants.
        minutes = (
            task.ends_at - task.started_at
            if task.ends_at is not None and task.started_at is not None
            else settings.actions.SHARED_MEAL.duration_minutes
        )
        hunger_rate = settings.needs.recovery_rates.EAT.get("hunger", 0.0)
        social_rate = (
            settings.needs.recovery_rates.SOCIALIZE or {}
        ).get("social", 0.0)
        for cid in (character.id, target_id):
            needs = session.get(CharacterNeeds, cid)
            if needs is None:
                continue
            needs.hunger = min(100.0, needs.hunger + hunger_rate * minutes)
            needs.social = min(100.0, needs.social + social_rate * minutes)
            needs.updated_at = game_timestamp

        # Affection: the shared SOCIALIZE rule (+2.0 normal / -5.0 conflict).
        affection_delta = apply_socialize_affection(
            session, world_id, character.id, target_id,
            game_timestamp, settings,
        )
        a, b = sorted([character.id, target_id])
        rel = (
            session.query(Relationship)
            .filter_by(world_id=world_id, character_a=a, character_b=b)
            .first()
        )
        affection_after = (
            rel.affection if rel is not None
            else settings.social.initial_affection
        )
        social_event_id = log_event(
            session, world_id, game_timestamp, EventType.SOCIAL_INTERACTION,
            actor_id=character.id, target_id=target_id,
            payload={
                "target_id": target_id,
                "activity": "shared_meal",
                "participants": [character.id, target_id],
                "duration": minutes,
                "affection_delta": affection_delta,
                "affection_after": affection_after,
            },
        )
        # #530 D5: same one-fact NPC-NPC telling as SOCIALIZE.
        if character.user_id is None and target_char.user_id is None:
            try:
                from app.social.knowledge import tell_rumor

                tell_rumor(session, world_id, character.id, target_id,
                           int(game_timestamp),
                           acquired_event_id=int(social_event_id))
            except Exception:
                logging.getLogger(__name__).warning(
                    "rumor telling failed", exc_info=True)
        # #532 D5: agreed-meal participation knowledge, rooted at the
        # social event above. Private predicates only; no attitude change.
        # Fix round: capture regardless of advice ownership (the
        # projection fingerprint only covers inference predicates, so
        # admission cannot stale a prefetched advice decision) — but
        # only when the guest actually started on the shared interval
        # (a never-activated guest did not participate).
        if _prop_bound532 is not None and _prop_role532 == "host" \
                and _guest_started532:
            try:
                from app.social.knowledge import (
                    capture_shared_meal_completion as _cap532,
                )

                _prop_bound532.outcome_event_id = int(social_event_id)
                session.add(_prop_bound532)
                _cap532(
                    session, world_id, character.id, target_id,
                    int(social_event_id), int(game_timestamp),
                    kitchen.id,
                    int(task.started_at or game_timestamp),
                    int(task.ends_at or game_timestamp))
                session.flush()
            except Exception:
                logging.getLogger(__name__).warning(
                    "shared-meal knowledge capture failed", exc_info=True)

    elif task_type == HELP_UNLOAD_TASK_TYPE:
        # #480 PR-8a: conditional accepted->completed; the winner alone
        # applies the shared affection rule once.
        from app.db.models import NpcOffer
        from app.social.affection import apply_socialize_affection

        if not _help_offer_valid_at(
            session, character, task, params, game_timestamp
        ):
            fail_task(
                session, world_id, character, task, game_timestamp,
                "цель недоступна",
            )
            return
        offer = (
            session.query(NpcOffer)
            .filter_by(
                task_id=task.id,
                player_character_id=character.id,
                world_id=world_id,
                kind="help_unload",
                state="accepted",
            )
            .first()
        )
        if offer is None:
            fail_task(
                session, world_id, character, task, game_timestamp,
                "цель недоступна",
            )
            return
        # #489 D8/D10: crate (carrying -> roof) and offer
        # (accepted -> completed) CAS together. A failed second CAS
        # reverts the crate CAS by exact-metadata restore; reread then
        # decides — a completed winner is never failed, anything else
        # fails this task. (No savepoint: releasing an outermost SQLite
        # savepoint without a preceding BEGIN would commit prematurely.)
        from app.db.models import WorldObject as _WorldObject
        from app.simulation.engine import (
            crate_metadata,
            crate_version_of,
        )

        # populate_existing: a stale identity-map row would feed a wrong
        # old_raw into the CAS and false-fail a valid completion.
        crate_row = (
            session.query(_WorldObject)
            .populate_existing()
            .filter_by(id=offer.crate_id)
            .first()
            if offer.crate_id is not None else None
        )
        claim_lost = False
        crate_old_raw = None
        crate_new_raw = None
        if crate_row is not None:
            crate_old_raw = crate_row.object_metadata
            new_meta = crate_metadata(crate_row)
            new_meta.update({
                "phase": "roof",
                "offer_id": offer.id,
                "task_id": task.id,
                "executor_id": character.id,
            })
            if "day" not in new_meta:
                new_meta["day"] = int(game_timestamp) // 1440
            if "deadline" not in new_meta:
                new_meta["deadline"] = new_meta["day"] * 1440 + 1080
            new_meta["version"] = crate_version_of(crate_row) + 1
            crate_new_raw = json.dumps(new_meta, sort_keys=True)
            crate_rows = (
                session.query(_WorldObject)
                .filter(
                    _WorldObject.id == crate_row.id,
                    _WorldObject.world_id == world_id,
                    _WorldObject.location_id == crate_row.location_id,
                    _WorldObject.owner_character_id.is_(None),
                    _WorldObject.object_metadata == crate_old_raw,
                )
                .update(
                    {"object_metadata": crate_new_raw},
                    synchronize_session=False,
                )
            )
            if int(crate_rows or 0) != 1:
                claim_lost = True
            else:
                help_event_extra = {
                    "pier_id": int(crate_row.location_id),
                    "location_id": int(crate_row.location_id),
                    "object_id": int(crate_row.id),
                    "day": int(new_meta.get("day") or 0),
                    "version": int(new_meta["version"]),
                    "placement": "roof",
                    "executor_id": character.id,
                    "offer_id": offer.id,
                }
        if not claim_lost:
            result = session.query(NpcOffer).filter_by(
                id=offer.id, state="accepted", task_id=task.id,
                player_character_id=character.id, world_id=world_id,
            ).update(
                {"state": "completed", "updated_at": game_timestamp},
                synchronize_session=False,
            )
            if int(result or 0) != 1:
                claim_lost = True
                if crate_row is not None and crate_new_raw is not None:
                    session.query(_WorldObject).filter(
                        _WorldObject.id == crate_row.id,
                        _WorldObject.object_metadata == crate_new_raw,
                    ).update(
                        {"object_metadata": crate_old_raw},
                        synchronize_session=False,
                    )
                    session.flush()
        if claim_lost:
            help_event_extra = {}
            fresh = (
                session.query(NpcOffer)
                .populate_existing()
                .filter_by(id=offer.id)
                .first()
            )
            if fresh is not None and fresh.state == "completed":
                # The winner already completed this work; never fail it
                # and never emit a second outcome.
                return
            fail_task(
                session, world_id, character, task, game_timestamp,
                "цель недоступна",
            )
            return
        session.flush()
        apply_socialize_affection(
            session, world_id, character.id, offer.npc_character_id,
            game_timestamp, settings,
        )

    task.status = "completed"

    task.completed_at = game_timestamp
    _settle_goal_for_task(session, task, "done", game_timestamp)  # M5 R6
    # #400 W2-B: the linked wish reaches its terminal outcome with the task.
    settle_wish_for_task(
        session, task, WISH_STATUS_COMPLETED, game_timestamp
    )
    completed_event_id = log_event(
        session, world_id, game_timestamp, EventType.TASK_COMPLETED,
        actor_id=character.id,
        payload={"task_type": task_type, "task_id": task.id,
                 **help_event_extra}
    )
    session.flush()
    # #529: settle the linked resident plan exactly once (a completed MOVE
    # revalidates and commits the intended next step here).
    resident_planner.settle_task_outcome(
        session, world_id, character, task, "completed",
        game_timestamp, settings,
    )
    if task_type == HELP_UNLOAD_TASK_TYPE:
        # #489 D10: capture the outcome event id into the terminal crate
        # (provenance kept after the holder clears; no extra version bump).
        crate_object_id = help_event_extra.get("object_id")
        if crate_object_id is not None:
            from app.db.models import WorldObject as _WorldObject2
            from app.simulation.engine import crate_metadata as _cm

            crate_row = (
                session.query(_WorldObject2)
                .populate_existing()
                .filter_by(id=crate_object_id)
                .first()
            )
            if crate_row is not None:
                meta = _cm(crate_row)
                meta["outcome_event_id"] = int(completed_event_id)
                crate_row.object_metadata = json.dumps(meta, sort_keys=True)
                session.add(crate_row)
                session.flush()
        # #530 D3/D4: personal-knowledge capture AFTER the completion
        # CAS + completed_event_id, BEFORE the optional visual
        # reservation. Savepoint-guarded: a capture failure never
        # rolls back the confirmed gameplay completion.
        try:
            from app.db.models import NpcOffer as _NpcOffer530
            from app.social.knowledge import capture_help_completion

            offer_row530 = (
                session.query(_NpcOffer530)
                .populate_existing()
                .filter_by(id=offer.id)
                .first()
            )
            with session.begin_nested():
                capture_help_completion(
                    session, world_id, character, offer_row530,
                    int(completed_event_id), int(game_timestamp),
                    int(game_timestamp),
                    int(task.started_at or game_timestamp),
                    int(game_timestamp),
                    help_event_extra.get("pier_id"))
        except Exception:
            logging.getLogger(__name__).warning(
                "help completion knowledge capture failed", exc_info=True)
        _reserve_offer_observation(
            session, world_id, character, task, game_timestamp, settings)

def fail_task(
    session: Session, world_id: str, character: Character,
    task: CharacterTask, game_timestamp: int, reason: str
):
    task.status = "failed"
    # #480 PR-8a: failure settles a linked accepted offer (failed).
    if task.task_type == HELP_UNLOAD_TASK_TYPE:
        settle_offer_for_task(session, task, "failed", game_timestamp)
    # #482 PR-7a review: failed tasks carry their terminal timestamp too
    # (diary projection reads completed_at for both completed and failed;
    # recent_terminal ordering uses the same terminal field).
    task.completed_at = game_timestamp
    _settle_goal_for_task(session, task, "failed", game_timestamp)  # M5 R6
    # #400 W2-B: a failed task settles its wish terminally; later writers
    # (death, admin cancel) must never overwrite that committed outcome.
    settle_wish_for_task(
        session, task, WISH_STATUS_FAILED, game_timestamp,
        terminal_reason=reason,
    )
    _failed_event_id = log_event(
        session, world_id, game_timestamp, EventType.TASK_FAILED,
        actor_id=character.id,
        # #531 D7: link the actual failure event directly to settlement.
        payload={"task_type": task.task_type, "task_id": task.id,
                 "reason": reason}
    )
    session.flush()
    # #529: a failed resident task settles its plan as refused/waiting.
    # (fail_task carries no settings; settlement tolerates None.)
    resident_planner.settle_task_outcome(
        session, world_id, character, task, "failed",
        game_timestamp, None,
    )
    # #532 D3: a failed agreed-meal task settles the whole agreement
    # (partner released, private failure records rooted at this event).
    try:
        from app.social import resident_proposals as _props532f

        _props532f.settle_proposal_for_task(
            session, task, "failed", int(game_timestamp),
            failure_event_id=int(_failed_event_id), settings=None)
    except Exception:
        logging.getLogger(__name__).warning(
            "proposal failure settlement failed", exc_info=True)

# ---------- dependency chains (#460/A06) ----------
#
# A multi-step decision (MOVE precondition + action) is one dependency chain:
# every step carries the same chain id, the id of the root MOVE task. The
# authority row's chain_id is authoritative when present; the task parameters
# mirror it for rows without an authority row (system work).
# ``TASK_STATUS_PLANNED`` is named for the planned-status comparisons. The
# cancellation assignment in ``_cancel_planned_task`` is a literal
# ``.status = "cancelled"`` because the #399 writer inventory pins every
# literal assignment -- that site is registered in its KNOWN_SITES table.

TASK_STATUS_PLANNED = "planned"


def _task_parameters(task: CharacterTask) -> Dict[str, Any]:
    try:
        params = json.loads(task.parameters or "{}")
    except (TypeError, ValueError):
        return {}
    return params if isinstance(params, dict) else {}


def _merge_task_parameters(task: CharacterTask, **updates: Any) -> None:
    """Update selected parameter keys, preserving every other key."""
    params = _task_parameters(task)
    params.update(updates)
    task.parameters = json.dumps(params)


# #460 review: the parameters mirror is caller-supplied for player tasks
# (POST /actions persists the request params verbatim through
# ``_validated_enqueue``), so only these server-written sources may
# contribute a chain id from parameters. The authority row is server-stamped
# and stays trusted for every source.
_CHAIN_PARAM_SOURCES = frozenset({"need", "goal", "ai", "utility"})


# A chain id that can name a task row fits the id column: the signed int64
# range (root task ids are positive). Anything wider is rejected before
# grouping.
_INT64_MIN = -(2 ** 63)
_INT64_MAX = 2 ** 63 - 1


def _chain_id_scalar(value: Any) -> Optional[str]:
    """A usable chain id scalar, else None.

    Chain ids are opaque text: only str or int (never bool -- an int subclass
    -- nor float/containers) can be one. Malformed persisted values read as
    "no chain"; they never raise. Numeric values that cannot be a task id --
    ints outside the signed int64 range, all-digit strings outside
    1..INT64_MAX -- are rejected here, BEFORE any chain grouping, so an
    oversized key never groups tasks behind a root lookup that can only fail.
    """
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    try:
        if isinstance(value, int):
            if not (_INT64_MIN <= value <= _INT64_MAX):
                return None
        elif value.isdigit():
            try:
                numeric = int(value)
            except (TypeError, ValueError):
                # Non-ASCII digits: not a task id.
                return None
            if not (1 <= numeric <= _INT64_MAX):
                return None
        return str(value) or None
    except Exception:  # defensive: no scalar conversion may break the tick
        return None


def _task_chain_id(session: Session, task: CharacterTask) -> Optional[str]:
    """Chain id from the authority row first, then the parameters mirror.

    The authority row is server-stamped, so it is trusted for any source.
    The parameters mirror is honored only for server-written sources: player
    params are caller-controlled and must never link or unlink tasks. Every
    lookup is guarded -- malformed persisted metadata (bool/dict/list/float/
    huge int, corrupt JSON) reads as "no chain" instead of raising inside
    activation or the tick, including on pre-existing rows.
    """
    try:
        if task.id is not None:
            authority = session.get(CharacterTaskAuthority, task.id)
            if authority is not None and authority.chain_id:
                return _chain_id_scalar(authority.chain_id)
        if task.source in _CHAIN_PARAM_SOURCES:
            return _chain_id_scalar(_task_parameters(task).get("chain_id"))
    except Exception:
        return None
    return None


def _stamp_chain_id(task: Optional[CharacterTask], chain_id: str) -> None:
    if task is not None:
        _merge_task_parameters(task, chain_id=str(chain_id))


def _chain_tasks(
    session: Session, character_id: str, chain_id: str,
) -> list[CharacterTask]:
    """All of the character's tasks that resolve to ``chain_id``."""
    if not chain_id:
        return []
    tasks = (
        session.query(CharacterTask)
        .filter_by(character_id=character_id)
        .order_by(CharacterTask.id)
        .all()
    )
    return [task for task in tasks if _task_chain_id(session, task) == chain_id]


def _chain_root(
    session: Session, task: CharacterTask, chain_id: str,
) -> Optional[CharacterTask]:
    """The earliest chain member before ``task`` (its prerequisite).

    The writers stamp the root task id as the chain id, so a numeric chain id
    is loaded directly (O(1)) instead of scanning the whole task history.
    Non-numeric ids (fixture/authority-linked chains such as
    ``goal-chain-1``) keep the full scan -- takeover-only and rare.
    """
    if chain_id.isdigit():
        try:
            root_id = int(chain_id)
        except (TypeError, ValueError):
            # Digit-limit / non-ASCII digits: not a task id.
            return None
        try:
            root = session.get(CharacterTask, root_id)
        except Exception:
            # A huge int overflows the DB integer binding -- no prerequisite.
            return None
        if (
            root is not None
            and root.character_id == task.character_id
            and root.id != task.id
        ):
            return root
        return None
    earlier = [
        member
        for member in _chain_tasks(session, task.character_id, chain_id)
        if member.id < task.id
    ]
    return earlier[0] if earlier else None


def _continuation_sort_key(
    session: Session, task: CharacterTask,
) -> tuple[int, int]:
    """Activation order key: ready chain dependents first, then FIFO by id.

    A dependent is ready when its chain root has completed (the prerequisite
    MOVE is done), so the rest of that chain starts before unrelated planned
    work. Everything else -- chain roots, unstarted chains, tasks without a
    chain -- keeps the legacy FIFO-by-id order.
    """
    chain_id = _task_chain_id(session, task)
    root = (
        _chain_root(session, task, chain_id)
        if chain_id is not None else None
    )
    ready = 0 if root is not None and root.status == "completed" else 1
    return (ready, task.id)


def _buy_item_dependent_holds(
    session: Session, character: Character, params: Dict[str, Any],
) -> bool:
    """Re-prove a ready BUY_ITEM dependent against its PERSISTED terms.

    Unlike the generic validator (which selects the first food in stock),
    the purchase terms fixed at decision/acceptance time -- object_id and
    price -- are revalidated as-is: substituting another item would make the
    completion buy and charge something the chain never approved. Any
    in-stock shop item is eligible (acquire_items goals are not food-only),
    pinned to the persisted object_id, plus the at-shop position the
    prerequisite MOVE established.
    """
    from app.db.models import Location
    from app.economy import get_balance, open_account

    object_id = params.get("object_id")
    if object_id is None:
        return False
    try:
        price = int(params.get("price", 0))
    except (TypeError, ValueError):
        return False

    world_id = character.world_id
    # Same type-indexed lookups as validators.py BUY_ITEM.
    loc_by_type = {
        loc.type: loc
        for loc in session.query(Location).filter_by(world_id=world_id).all()
    }
    shop_loc = loc_by_type.get("shop")
    if shop_loc is None:
        return False
    org_by_type = {
        org.type: org
        for org in session.query(Organization).filter_by(world_id=world_id).all()
    }
    shop_org = org_by_type.get("business")
    if shop_org is None:
        return False

    stock_item = (
        session.query(WorldObject)
        .filter(
            WorldObject.id == object_id,
            WorldObject.world_id == world_id,
            WorldObject.location_id == shop_loc.id,
            WorldObject.owner_organization_id == shop_org.id,
            WorldObject.quantity >= 1,
        )
        .first()
    )
    if stock_item is None:
        return False
    if character.location_id != shop_loc.id:
        return False
    char_acc = open_account(session, world_id, "character", character.id)
    if get_balance(session, char_acc.id) < price:
        return False
    return True


def _dependent_facts_hold(
    session: Session, character: Character, task: CharacterTask,
    timestamp: int, settings: Settings, params: Dict[str, Any],
) -> tuple[bool, Optional[Dict[str, Any]]]:
    """Re-prove a ready chain dependent's facts before it may start (#461).

    Acceptance proved the facts at request time; by the time the
    prerequisite MOVE completes the world may have moved on (stock depleted,
    another location needed, an unreachable target). The factual validation
    runs again with the task's own parameters: a refusal OR a required move
    means the queued step can no longer run where the character stands.
    Returns ``(holds, validated_params)`` so the caller can rebind the task
    to the target the validator actually approved. BUY_ITEM never rebinds:
    its purchase terms are pinned (returns None validated params), and a
    depleted/unavailable persisted item is a refusal. Non-chain candidates
    never reach this check (legacy behaviour).
    """
    from app.actions import validators  # local import: avoid import cycle
    if task.task_type == "BUY_ITEM":
        return _buy_item_dependent_holds(session, character, params), None
    ok, _reason, needs_move, validated = validators.validate(
        session,
        character.world_id,
        character,
        task.task_type,
        timestamp,
        settings,
        params=params,
    )
    if not ok or needs_move is not None:
        return False, {}
    return True, validated if isinstance(validated, dict) else {}


def _cancel_planned_task(
    task: CharacterTask, reason: str, game_timestamp: int,
) -> bool:
    """Cancel one unstarted task; ``started_at`` stays untouched (None)."""
    if task.status != TASK_STATUS_PLANNED:
        return False
    task.status = "cancelled"
    _merge_task_parameters(task, reason=reason)
    if task.ends_at is None or task.ends_at > game_timestamp:
        task.ends_at = game_timestamp
    return True


def cancel_chain_for_task(
    session: Session, task: CharacterTask, reason: str, game_timestamp: int,
) -> list[CharacterTask]:
    """Cancel every planned step of ``task``'s chain (the task alone if none)."""
    chain_id = _task_chain_id(session, task)
    members = (
        _chain_tasks(session, task.character_id, chain_id)
        if chain_id else [task]
    )
    cancelled = [
        member for member in members
        if _cancel_planned_task(member, reason, game_timestamp)
    ]
    for member in cancelled:
        if member.task_type == HELP_UNLOAD_TASK_TYPE:
            settle_offer_for_task(session, member, "cancelled", game_timestamp)
    return cancelled

def _enqueue_decision(
    session: Session, world_id: str, char: Character,
    action_type: str, params: dict, needs_move_id, game_timestamp: int,
    settings: Settings
) -> None:
    """Enqueue the chosen action, with a MOVE precondition when needed."""
    if needs_move_id is not None:
        path, total_min = find_path(
            session, world_id, char.location_id, needs_move_id
        )
        if path:
            move_task = enqueue_task(
                session, world_id, char, "MOVE", "need",
                {
                    "path": path, "total_minutes": total_min,
                    "from": char.location_id
                },
                game_timestamp, settings
            )
            # The target action is enqueued after the MOVE and activates
            # only once the MOVE completes.
            action_task = enqueue_task(
                session, world_id, char, action_type,
                "need", params, game_timestamp, settings
            )
            # A06 (#460): both steps form one dependency chain rooted at the
            # MOVE, so a takeover or a dead prerequisite settles them together.
            if move_task is not None and action_task is not None:
                chain_id = str(move_task.id)
                _stamp_chain_id(move_task, chain_id)
                _stamp_chain_id(action_task, chain_id)
            return
        # Path not found, fallback to IDLE
        enqueue_task(
            session, world_id, char, "IDLE", "need", {},
            game_timestamp, settings
        )
        return
    enqueue_task(
        session, world_id, char, action_type,
        "need", params, game_timestamp, settings
    )


# ---------- M5 (SPEC §104/R4/R6): player goals ----------

GOAL_ACTION_MAP = {
    "travel_to": "MOVE",
    "socialize_with": "SOCIALIZE",
    "acquire_items": "BUY_ITEM",
}


def _convert_queued_goal(
    session: Session, world_id: str, char: Character,
    game_timestamp: int, settings: Settings
):
    """
    GUIDED mode: convert the oldest queued player goal into a task chain.

    Returns the action CharacterTask or None (nothing queued / validation
    failed — the failed goal is settled and utility takes over).
    """
    from app.db.models import CharacterGoal

    goal = (
        session.query(CharacterGoal)
        .filter_by(world_id=world_id, character_id=char.id, status="queued")
        .order_by(CharacterGoal.id)
        .first()
    )
    if goal is None:
        return None

    action_type = GOAL_ACTION_MAP.get(goal.goal_type)
    if action_type is None:
        goal.status = "failed"
        goal.updated_at = game_timestamp
        return None

    # Game-fact validation for the goal (П1: same facts the validators
    # enforce; need thresholds are NOT applied — player intent overrides).

    if goal.goal_type == "travel_to":
        from app.db.models import Location
        dest_id = (goal.params or {}).get("destination_location_id")
        dest = session.get(Location, int(dest_id)) if dest_id else None
        if dest is None or dest.world_id != world_id:
            goal.status = "failed"
            goal.updated_at = game_timestamp
            return None
        path, total_min = find_path(session, world_id, char.location_id, dest.id)
        if not path:
            goal.status = "failed"
            goal.updated_at = game_timestamp
            return None
        action_task = enqueue_task(
            session, world_id, char, "MOVE", "goal",
            {"path": path, "total_minutes": total_min, "from": char.location_id},
            game_timestamp, settings,
        )

    elif goal.goal_type == "socialize_with":
        from app.db.models import Character as _Character
        target = (
            session.query(_Character)
            .filter_by(
                id=(goal.params or {}).get("target_character_id"),
                world_id=world_id,
            )
            .first()
        )
        if target is None or not target.alive or target.id == char.id:
            goal.status = "failed"
            goal.updated_at = game_timestamp
            return None
        action_task = enqueue_task(
            session, world_id, char, "SOCIALIZE", "goal",
            {"target_id": target.id}, game_timestamp, settings,
        )

    else:  # acquire_items
        from app.db.models import Location as _Location
        from app.db.models import Organization, WorldObject
        from app.economy import get_balance, open_account

        item_key = (goal.params or {}).get("item_key")
        shop_loc = (
            session.query(_Location)
            .filter_by(world_id=world_id, type="shop")
            .order_by(_Location.id)
            .first()
        )
        shop_org = (
            session.query(Organization)
            .filter_by(world_id=world_id, type="business")
            .order_by(Organization.id)
            .first()
        )
        stock = None
        if shop_loc is not None and shop_org is not None and item_key:
            stock = (
                session.query(WorldObject)
                .filter(
                    WorldObject.world_id == world_id,
                    WorldObject.location_id == shop_loc.id,
                    WorldObject.owner_organization_id == shop_org.id,
                    WorldObject.quantity >= 1,
                )
                .order_by(WorldObject.id)
                .all()
            )
            exact = [o for o in stock if o.object_type == item_key]
            if not exact:
                prefix = [o for o in stock if o.object_type.startswith(item_key)]
                stock = prefix or None
        if stock is None:
            goal.status = "failed"
            goal.updated_at = game_timestamp
            return None
        stock_obj = stock[0]
        price = settings.economy.prices.get(stock_obj.object_type, 0)
        acc = open_account(session, world_id, "character", char.id)
        if get_balance(session, acc.id) < price:
            goal.status = "failed"
            goal.updated_at = game_timestamp
            return None
        path, total_min = find_path(session, world_id, char.location_id, shop_loc.id)
        if path:
            move_task = enqueue_task(
                session, world_id, char, "MOVE", "goal",
                {"path": path, "total_minutes": total_min, "from": char.location_id},
                game_timestamp, settings,
            )
        else:
            goal.status = "failed"
            goal.updated_at = game_timestamp
            return None
        action_task = enqueue_task(
            session, world_id, char, "BUY_ITEM", "goal",
            {"object_id": stock_obj.id, "price": price},
            game_timestamp, settings,
        )
        # A06 (#460): MOVE + BUY_ITEM are one dependency chain.
        if move_task is not None and action_task is not None:
            chain_id = str(move_task.id)
            _stamp_chain_id(move_task, chain_id)
            _stamp_chain_id(action_task, chain_id)

    goal.status = "active"
    goal.task_id = action_task.id if action_task is not None else None
    goal.updated_at = game_timestamp
    return action_task


def _settle_goal_for_task(
    session: Session, task: CharacterTask, status: str, game_timestamp: int,
    *, requeue: bool = False,
) -> None:
    """On task completion/failure, settle the owning player goal (R6).

    ``requeue`` puts a goal whose task was cancelled back to the queue
    without the dead task, so it stays reachable for a later retry.
    """
    from app.db.models import CharacterGoal

    goal = session.query(CharacterGoal).filter_by(task_id=task.id).first()
    if goal is not None:
        goal.status = status
        if requeue:
            goal.task_id = None
        goal.updated_at = game_timestamp


def _apply_gradual_restore(
    session: Session, char: Character, task: CharacterTask,
    window_start: int, window_end: int, settings: Settings
) -> None:
    """Apply need restore in bulk for [window_start, window_end).

    Idempotent: the task's parameters carry a `restored_until` marker so
    repeated progress_tick calls never double-apply the same window.
    Bulk application is equivalent to per-minute application because all
    recovery rates are constant over the window and clamps are monotone.
    """
    from app.db.models import CharacterNeeds

    params = json.loads(task.parameters)
    restored_until = params.get("restored_until", task.started_at)
    if window_end <= restored_until:
        return
    minutes = window_end - restored_until
    recovery = getattr(settings.needs.recovery_rates, task.task_type, None)
    if recovery:
        needs = session.query(CharacterNeeds).filter_by(character_id=char.id).one()
        for need_name, rate in recovery.items():
            current_val = getattr(needs, need_name)
            setattr(needs, need_name, min(100.0, current_val + rate * minutes))
    params["restored_until"] = window_end
    task.parameters = json.dumps(params)


# A04 (#461): an explicit player interrupt may only preempt these active
# task types. Every other active type (MOVE, BUY_ITEM, TRAVEL_EXTERNAL,
# CONSTRUCT, ...) refuses with NOT_INTERRUPTIBLE and zero mutation. IDLE is
# immediately interruptible (spec 026 §59).
INTERRUPTIBLE_TASK_TYPES = frozenset({
    "IDLE", "WORK", "SLEEP", "EAT", "DRINK", "SOCIALIZE", "SHARED_MEAL",
})


def interrupt_active_task(
    session: Session,
    character: Character,
    task: CharacterTask,
    game_timestamp: int,
    settings: Settings,
    reason: str = "player_interrupt",
) -> None:
    """A04 (#461): cancel an active task for an explicit player interrupt.

    The interrupted task never completes: the elapsed restore window is
    applied exactly once (the ``restored_until`` marker advances to the
    interrupt time, never to ``ends_at``), the task is cancelled with
    ``reason`` merged into its parameters and its schedule is clamped like
    any other cancellation (``_cancel_planned_task`` semantics).
    ``started_at`` stays untouched; completion-only effects (EAT consume,
    MOVE location change, ...) are never applied here.

    #461 review: the restore window never crosses the task's own end -- a
    task already due at ``game_timestamp`` restores only up to ``ends_at``
    (the remaining window is the lifecycle's completion, not an interrupt).
    """
    restore_until = game_timestamp
    if task.ends_at is not None:
        restore_until = min(game_timestamp, task.ends_at)
    _apply_gradual_restore(
        session, character, task, task.started_at, restore_until, settings
    )
    task.status = "cancelled"
    _merge_task_parameters(task, reason=reason)
    if task.ends_at is None or task.ends_at > game_timestamp:
        task.ends_at = game_timestamp
    if task.task_type == HELP_UNLOAD_TASK_TYPE:
        settle_offer_for_task(session, task, "cancelled", game_timestamp)


def _presence_now(session: Session, now_utc: Optional[float] = None) -> float:
    """The tick transaction's single UTC authority instant, else real now.

    C2a (#441): inside a live tick the driver pins ONE UTC reading on
    ``session.info``; every presence decision in that transaction reads it
    instead of sampling the wall clock again. Outside a tick the key is
    absent and the legacy caller-supplied value / default clock is unchanged.
    """
    scoped = session.info.get(lease.AUTHORITY_NOW_INFO)
    if scoped is not None:
        return float(scoped)
    return arbiter.utc_now(now_utc)


def live_present_player_ids(
    session: Session, world_id: str, location_id: int,
    pinned_now: float | None = None,
) -> set:
    """#532 D6: ids of co-located players holding a live PRESENT lease
    at the tick's single pinned UTC instant (no extra clock sample).
    Fix round MINOR: the caller passes the tick's pinned instant
    explicitly; absent that, the session-pinned instant is used."""
    now = _presence_now(session, pinned_now)
    out = set()
    players = (
        session.query(Character)
        .filter(
            Character.world_id == world_id,
            Character.alive.is_(True),
            Character.user_id.isnot(None),
            Character.location_id == location_id,
        )
        .all()
    )
    for player in players:
        try:
            state = lease.get_state(session, player.id)
        except Exception:
            continue
        if state.get("state") != lease.STATE_PRESENT:
            continue
        expires_at = state.get("expires_at")
        if expires_at is not None and float(expires_at) <= now:
            continue
        out.add(player.id)
    return out


def _owner_present(
    session: Session, character: Character, settings: Settings
) -> bool:
    """#399 PR4 A3b (C3): True while the owner holds a live PRESENT lease.

    The lease TTL is real UTC time (independent of game pause/time_scale),
    so an expired row is not PRESENT even before the sweep marks it. Flag OFF
    or an NPC (ownerless) character is never present. C2a (#441): inside a
    tick the decision uses the transaction's pinned authority instant.
    """
    if not arbiter.flag_enabled(settings):
        return False
    if getattr(character, "user_id", None) is None:
        return False
    state = lease.get_state(session, character.id)
    if state.get("state") != lease.STATE_PRESENT:
        return False
    expires_at = state.get("expires_at")
    return expires_at is not None and float(expires_at) > _presence_now(session)


def _live_presence_epoch(
    session: Session, character: Character, settings: Settings
) -> Optional[int]:
    """M2 (#441): the owner's live PRESENT authority epoch, else None.

    Same liveness rule as ``_owner_present`` (flag ON, ownerful character,
    PRESENT row, unexpired lease at the transaction's pinned instant), but it
    exposes the epoch so an activation can compare a wish's historical
    authority with the CURRENT one instead of rebinding it.
    """
    if not arbiter.flag_enabled(settings):
        return None
    if getattr(character, "user_id", None) is None:
        return None
    state = lease.get_state(session, character.id)
    if state.get("state") != lease.STATE_PRESENT:
        return None
    expires_at = state.get("expires_at")
    if expires_at is None or float(expires_at) <= _presence_now(session):
        return None
    epoch = state.get("epoch")
    return int(epoch) if epoch is not None else None


def _mark_stale_wish_tasks(
    session: Session, character: Character, settings: Settings,
) -> tuple[int, ...]:
    """M2 (#441): record and fence accepted wish tasks under stale authority.

    The check inside ``activate`` only sees the task it is about to start, so
    a task removed by the ``exclude_task_ids`` fence would never record why
    it did not run. This pass runs BEFORE that fence: every planned player
    task linked to an accepted wish whose epoch is not the live PRESENT epoch
    gets ``wish.terminal_reason = "stale_authority"`` -- only that field;
    status, task_id and updated_at stay untouched, historical authority is
    never rebound -- and its id is returned for exclusion.

    Ownerless characters are included: they can never hold a live lease, so
    an accepted wish of theirs is stale by definition. Flag OFF returns ()
    and changes nothing.
    """
    if not arbiter.flag_enabled(settings):
        return ()
    live_epoch = _live_presence_epoch(session, character, settings)
    fenced: list[int] = []
    seen: set[int] = set()
    wishes = (
        session.query(CharacterWish)
        .join(CharacterTask, CharacterWish.task_id == CharacterTask.id)
        .filter(
            CharacterTask.character_id == character.id,
            CharacterTask.status == "planned",
            CharacterTask.source == "player",
            CharacterWish.status == WISH_STATUS_ACCEPTED,
        )
        .order_by(CharacterTask.id)
    )
    for wish in wishes:
        if live_epoch is not None and int(wish.authority_epoch) == live_epoch:
            continue
        wish.terminal_reason = "stale_authority"
        task_id = int(wish.task_id)
        if task_id not in seen:
            seen.add(task_id)
            fenced.append(task_id)
    return tuple(fenced)


def _wish_unavailable_at_activation(
    session: Session,
    character: Character,
    wish: CharacterWish,
    settings: Settings,
) -> bool:
    """M2 (#441): factual revalidation of an accepted wish before it starts.

    Between acceptance and activation the facts behind a wish can change:
    the action may no longer be configured, the character may be unavailable
    or another task may hold the character busy. The SAME read-only
    availability check the offers projection uses decides -- no domain logic
    is re-invented and nothing is written here: no task is enqueued, no row
    is transitioned and no history is rebound. ``True`` means the linked
    planned task must not start; the caller records the explicit non-running
    outcome (``terminal_reason`` only) and moves on to the next planned task.
    """
    busy = (
        session.query(CharacterTask.id)
        .filter_by(character_id=character.id, status="active")
        .first()
        is not None
    )
    available, _reason = _wish_offer_availability(
        character, wish, settings, busy=busy
    )
    if not available:
        return True
    # M2 (#441): an explicit target can be depleted between acceptance and
    # activation (an accepted EAT wish whose food was consumed elsewhere).
    # Read-only row lookup -- never validators.validate, which can write
    # through open_account.
    params = wish.params if isinstance(wish.params, dict) else {}
    object_id = params.get("object_id")
    if object_id is not None:
        target = session.get(WorldObject, object_id)
        if target is None or target.quantity < 1:
            return True
    return False


def _verified_loss_game_timestamp(
    session: Session, character_id: str
) -> Optional[int]:
    """C2b (#441): game time of the latest VERIFIED PRESENT-interval end.

    A loss is verified evidence only when its ``event_cursor`` decodes as v2
    (C1: the world-scoped WorldEvent watermark behind ``JOURNAL_CURSOR_FLAG``)
    and the event ends a PRESENT interval. Every reason the lease service
    writes for such a transition counts -- owner ``expire``/``leave``, system
    ``logout``/``disable``/``death`` revocations and runtime invalidation
    (restart or generation mismatch) -- because each one really ended the
    owner's PRESENT interval. The target state of a real loss is ABSENT, with
    one exception: ``handle_death`` clears ``alive`` before revoking, so
    ``revoke`` records the death as PRESENT→UNAVAILABLE. That single reason
    is accepted at UNAVAILABLE; every other UNAVAILABLE transition is not a
    verified loss. Legacy v1 rows carry a game-time-derived cursor and prove
    nothing about it, so they never bound autonomous catch-up. Returns None
    when no verified loss exists.
    """
    rows = (
        session.query(
            CharacterPresenceEvent.game_timestamp,
            CharacterPresenceEvent.event_cursor,
        )
        .filter(
            CharacterPresenceEvent.character_id == character_id,
            CharacterPresenceEvent.from_state == lease.STATE_PRESENT,
            CharacterPresenceEvent.reason.in_(lease.PRESENT_LOSS_REASONS),
            CharacterPresenceEvent.event_cursor.isnot(None),
            or_(
                CharacterPresenceEvent.to_state == lease.STATE_ABSENT,
                and_(
                    CharacterPresenceEvent.reason == "death",
                    CharacterPresenceEvent.to_state == lease.STATE_UNAVAILABLE,
                ),
            ),
        )
        .order_by(CharacterPresenceEvent.id.desc())
    )
    for game_timestamp, event_cursor in rows:
        is_v2, _watermark = lease.decode_journal_cursor(event_cursor)
        if is_v2:
            return int(game_timestamp)
    return None


def _propose_present_warning(
    session: Session, world_id: str, char: Character,
    now: int, settings: Settings
) -> None:
    """#401 W2-C (M04): online proposal from the SAME Tier-0 ranker.

    While the owner holds the live PRESENT lease the tick never takes work
    over: the ranker may only surface a warning as a wish PROPOSAL -- no
    task is enqueued and no active work is cancelled. Only a critical top
    candidate is worth interrupting the owner with, and the wish service
    deduplicates repeats by the ranker's semantic dedup key.
    """
    from app.actions.ranker import rank_candidates

    ranked = rank_candidates(session, world_id, char, now, settings)
    if not ranked or not ranked[0].critical:
        return
    state = lease.get_state(session, char.id)
    epoch = state.get("epoch")
    generation = state.get("session_generation")
    if (
        state.get("state") != lease.STATE_PRESENT
        or epoch is None
        or generation is None
    ):
        return
    top = ranked[0]
    try:
        propose_wish(
            session,
            world_id,
            char,
            action_type=top.action_type,
            params=top.params,
            source_text=top.reason,
            reason=top.reason,
            dedup_key=top.dedup_key,
            # The proposal is valid for the ranker ruleset that produced
            # it: a later weights version supersedes it instead of silently
            # accepting a stale candidate.
            context_revision=top.weights_version,
            authority_epoch=int(epoch),
            session_generation=generation,
            game_timestamp=now,
            settings=settings,
        )
    except lease.PresenceError:
        # A warning never breaks the tick: a lease that expired between the
        # presence check and the proposal is simply not warned about.
        return


# Spec 026 §4 (task table): only these unstarted AI step types end at
# takeover; every other type is fenced only (stays planned, resumes later).
_TAKEOVER_CANCEL_TASK_TYPES = frozenset({"IDLE", "MOVE", "BUY_ITEM"})


def _settle_taken_over_ai_work(
    session: Session, character: Character, game_timestamp: int,
) -> None:
    """A06 (#460): settle the unstarted AI plan when its owner takes over.

    Spec 026 §4 pins which unstarted steps end at takeover: IDLE, MOVE and
    BUY_ITEM are cancelled (a MOVE together with its dependent chain), a
    goal-linked task follows its step type or a cancelled chain root, and
    every other type stays planned -- activation fencing keeps it from
    starting and the AI resumes it after the owner leaves. Each cancelled
    step's goal returns to ``queued`` without its dead task, so the goal
    stays reachable instead of staying falsely ``active``.
    """
    from app.db.models import CharacterGoal

    planned = (
        session.query(CharacterTask)
        .filter(
            CharacterTask.character_id == character.id,
            CharacterTask.status == TASK_STATUS_PLANNED,
            CharacterTask.source.in_(("ai", "need", "goal")),
        )
        .order_by(CharacterTask.id)
        .all()
    )
    for task in planned:
        if task.status != TASK_STATUS_PLANNED:
            continue
        chain_id = _task_chain_id(session, task)
        root = _chain_root(session, task, chain_id) if chain_id else None
        goal_linked = (
            session.query(CharacterGoal).filter_by(task_id=task.id).first()
            is not None
        )
        if task.task_type not in _TAKEOVER_CANCEL_TASK_TYPES and not (
            goal_linked and root is not None and root.status == "cancelled"
        ):
            continue
        for member in cancel_chain_for_task(
            session, task, "takeover", game_timestamp
        ):
            _settle_goal_for_task(
                session, member, "queued", game_timestamp, requeue=True
            )
            # Per cancelled member: a linked wish settles with its task
            # instead of staying accepted behind a cancelled step.
            settle_wish_for_task(
                session, member, WISH_STATUS_CANCELLED, game_timestamp,
                terminal_reason="takeover",
            )


def _advance_character(
    session: Session, world_id: str, char: Character,
    now: int, settings: Settings
) -> None:
    """Catch up one character to `now`: bulk restore, task boundaries,
    then activate/decide until the character has a future-dated active task.

    Completion takes precedence over timeout: a task whose ends_at has
    passed completed in time regardless of when the tick observes it.
    Timeout only fires when the configured duration itself exceeds the
    per-action max_duration (config drift safety net).

    Task chaining: tasks completed inside the past window finish AT their
    own ends_at, and their successors start at that completion time (not at
    `now`) — so a 1440-minute step advances the character's whole daily
    schedule back-to-back instead of one small task per step. Exception:
    owned DIRECT characters start new tasks at max(start_at, now) (see the
    clamp below).
    """

    # Completion time of the most recent boundary processed in this catch-up
    # call; None until the first in-window completion. Decisions and
    # activations after a completion are dated at chain_time so consecutive
    # tasks are time-consistent. Always <= now by construction.
    chain_time: int | None = None

    # #399 PR4 A3b (C3): takeover while the owner holds the live PRESENT
    # lease. Active work is preserved (no preemption/timeout cancel),
    # unstarted AI work is fenced, player work activates at the current
    # game clock (no backdating) and no new AI decision starts.
    present = _owner_present(session, char, settings)
    if present:
        # A06 (#460): the owner's return settles the unstarted AI plan before
        # any activation; active work is preserved and player work untouched.
        _settle_taken_over_ai_work(session, char, now)

    # C2b (#441): while the owner is ABSENT under the flag, autonomous
    # catch-up must not replay the earlier PRESENT interval. The latest
    # verified loss boundary is a floor for new task starts; no verified
    # loss invents no bound. Active work is untouched.
    verified_loss: int | None = None
    if (
        arbiter.flag_enabled(settings)
        and not present
        and getattr(char, "user_id", None) is not None
    ):
        verified_loss = _verified_loss_game_timestamp(session, char.id)

    for _ in range(1000):  # safety cap against pathological loops
        active_task = session.query(CharacterTask).filter_by(
            character_id=char.id, status="active"
        ).first()

        if active_task:
            # IDLE interrupt: only IDLE may be preempted by a better action
            if (
                not present
                and active_task.task_type == "IDLE"
                and now < active_task.ends_at
            ):
                # #529: an eligible resident re-decides through the planner
                # (system source "need", no PRESENT authority involved);
                # a waiting plan keeps the character resting this tick.
                if resident_planner.is_eligible_resident(session, char, settings):
                    fail_task(
                        session, world_id, char, active_task, now, "прервано"
                    )
                    result = resident_planner.decide(
                        session, world_id, char, now, settings, now
                    )
                    if result["enqueued"]:
                        continue
                    return
                action_type, params, needs_move_id = choose_action(
                    session, world_id, char, now, settings
                )
                # Guard: only interrupt when the better action is actually
                # reachable. If the path does not exist, keep resting IDLE —
                # otherwise interrupt→IDLE-fallback→interrupt loops forever.
                if (
                    action_type != "IDLE"
                    and needs_move_id is not None
                    and find_path(
                        session, world_id, char.location_id, needs_move_id
                    )[0] is None
                ):
                    return
                if action_type != "IDLE":
                    # #399 PR3 step 3: replacing an active IDLE is an
                    # authority-bearing mutation. The autonomous tick holds no
                    # PRESENT authority, so under the flag it fails closed
                    # before cancelling the IDLE work.
                    if arbiter.flag_enabled(settings):
                        arbiter.validate_authority(
                            session,
                            char.id,
                            authority_epoch=None,
                            session_generation=None,
                            now_utc=None,
                        )
                    fail_task(
                        session, world_id, char, active_task, now, "прервано"
                    )
                    _enqueue_decision(
                        session, world_id, char, action_type, params,
                        needs_move_id, now, settings
                    )
                    continue

            # #529 (D6): a resident task whose prerequisites collapsed is
            # settled BEFORE any gradual restore interval is applied, so
            # recovery is never banked for invalidated work.
            if resident_planner.is_resident_task(active_task):
                invalid = resident_planner.prerequisite_invalidated(
                    session, char, active_task, settings
                )
                if invalid is not None:
                    fail_task(
                        session, world_id, char, active_task, now,
                        "цель недоступна",
                    )
                    continue

            # Bulk restore up to completion or now, whichever is earlier
            effective_end = min(now, active_task.ends_at)
            _apply_gradual_restore(
                session, char, active_task,
                active_task.started_at, effective_end, settings
            )

            if now >= active_task.ends_at:
                complete_task(
                    session, world_id, char, active_task,
                    active_task.ends_at, settings
                )
                chain_time = active_task.ends_at
                continue

            max_dur = (
                HELP_UNLOAD_DURATION_MINUTES
                if active_task.task_type == HELP_UNLOAD_TASK_TYPE
                else getattr(settings.actions, active_task.task_type).max_duration_minutes
            )
            if not present and active_task.ends_at - active_task.started_at > max_dur:
                fail_task(session, world_id, char, active_task, now, "время вышло")
                continue

            # #531 D2: healthy resident task in its final window prefetches
            # advice for the NEXT decision (never waits, never replaces).
            try:
                resident_planner.maybe_prefetch_advice(
                    session, world_id, char, active_task, now, settings
                )
            except Exception:
                logging.getLogger(__name__).warning(
                    "resident advice prefetch failed", exc_info=True)

            # Still in progress and healthy — done for this character
            return

        # No active task: start the next one at the last in-window boundary
        # (chain_time) so back-to-back chains stay time-consistent. Without
        # an in-window boundary, resume from the character's last recorded
        # task end (0 for a fresh character) so the first catch-up of a new
        # character reconstructs its schedule from genesis instead of
        # starting at `now` with already-collapsed needs.
        if present:
            # #399 PR4 A3b (C3/A09): player work activated after join is
            # dated at the current game clock, never at a pre-join chain end.
            start_at = now
        elif chain_time is not None:
            start_at = chain_time
        else:
            last_end = (
                session.query(func.max(CharacterTask.ends_at))
                .filter(
                    CharacterTask.character_id == char.id,
                    CharacterTask.ends_at.isnot(None),
                    CharacterTask.status != "cancelled",  # M5: cancelled ≠ scheduled
                )
                .scalar()
            )
            start_at = last_end if last_end is not None else 0
        # DIRECT players are the exception to historical chaining: a command
        # issued at world time `now` must never produce events dated before
        # it (#261), so their new tasks start at max(start_at, now).
        if getattr(char, "user_id", None) is not None and char.control_mode == "DIRECT":
            start_at = max(start_at, now)
        # C2b (#441): never start autonomous work inside the verified
        # PRESENT interval that ended at this boundary.
        if verified_loss is not None:
            start_at = max(start_at, verified_loss)
        # #529 (D6): resident decisions never backdate to genesis after
        # late provisioning -- floor at the creation boundary.
        if resident_planner.is_eligible_resident(session, char, settings):
            start_at = max(start_at, min(int(char.created_at or 0), now))
        fenced_ids: tuple[int, ...] = ()
        if arbiter.flag_enabled(settings) and not present:
            # #400 W2-B (M02-D1) + M2 (#441): no execution after leave. An
            # accepted wish's planned player task may only start under the
            # live PRESENT lease; while the owner is ABSENT it stays planned
            # and the wish keeps its status, but the stale authority is
            # recorded BEFORE the fence hides the task from activate().
            # Flag OFF keeps the legacy path.
            fenced_ids = _mark_stale_wish_tasks(session, char, settings)
        activated = activate(
            session, char, start_at, settings,
            sources=("player",) if present else None,
            exclude_task_ids=fenced_ids,
        )
        if activated:
            continue

        if present:
            # #399 PR4 A3b (C3/A01/A06): fence unstarted AI work and new AI
            # decisions while the owner holds the live PRESENT lease.
            # #401 W2-C (M04): the SAME Tier-0 ranker feeds online
            # proposals/warnings -- warning only, never an enqueue or a
            # cancellation of active work.
            _propose_present_warning(session, world_id, char, now, settings)
            return

        # Nothing planned: M5 player control gates first (SPEC §104/R1/R4)
        if getattr(char, "user_id", None) is not None:
            if char.control_mode == "DIRECT":
                # Player commands directly; utility AI must not assign tasks.
                # Needs still decay via needs_tick; existing tasks finish.
                return
            if char.control_mode == "GUIDED":
                goal_task = _convert_queued_goal(
                    session, world_id, char, start_at, settings
                )
                if goal_task is not None:
                    continue
                # No queued goal: fall through to utility (GUIDED = goals + AI)

        # #529: eligible ordinary residents decide through the planner
        # (one committed step, persisted plan, RESIDENT_PLAN events).
        # Flag OFF / ineligible characters keep the legacy path below.
        if resident_planner.is_eligible_resident(session, char, settings):
            result = resident_planner.decide(
                session, world_id, char, now, settings, start_at
            )
            if result["handled"]:
                if result["enqueued"]:
                    continue
                return

        # Nothing planned: decide a new action and enqueue it
        action_type, params, needs_move_id = choose_action(
            session, world_id, char, start_at, settings
        )
        _enqueue_decision(
            session, world_id, char, action_type, params,
            needs_move_id, start_at, settings
        )


def progress_tick(session: Session, world_id: str, game_timestamp: int, settings: Settings):
    """
    Main progression logic for characters (catch-up semantics).

    Safe to call with arbitrary game_timestamp jumps: each character's
    active tasks are restored in bulk up to min(now, ends_at) and completed
    when due, then the next planned task activates or a new decision is
    made. Repeated calls with the same timestamp are no-ops thanks to the
    `restored_until` marker.
    """
    from app.characters.needs import iter_alive_characters

    # #529 (D5): death settles resident plans before the alive loop.
    if arbiter.flag_enabled(settings):
        resident_planner.settle_dead_plans(
            session, world_id, game_timestamp, settings
        )
        # #532 D1/D3: proposal sweep — dead parties / terminal-bad tasks
        # fail the agreement; unstarted proposals expire at deadline.
        try:
            from app.social import resident_proposals as _props532s

            _props532s.expire_and_settle(
                session, world_id, int(game_timestamp), settings)
        except Exception:
            logging.getLogger(__name__).warning(
                "resident proposal sweep failed", exc_info=True)

    for char in iter_alive_characters(session, world_id):
        # 016 (§35): prisoners make no decisions; pinned + slow decay.
        # Release is handled by the daily police phase.
        if (
            char.prison_until_day is not None
            and char.prison_until_day > game_timestamp // 1440
        ):
            continue
        _advance_character(session, world_id, char, game_timestamp, settings)

    session.flush()


# ---------- #400 W2-B (026 §6): wish service ----------
#
# A wish is a PROPOSAL (grounded action + params + reason + semantic dedup
# key) owned by the player; only an explicit owner command turns it into a
# CharacterTask. All game boundaries are integer game minutes. Authority is
# the #399 command fence: mutations need the live PRESENT lease and are
# exactly-once per (character, idempotency_key) through the command receipts.
# Nothing here commits: exactly like app.presence.lease, the caller owns the
# serialized transaction and the single commit.
#
# The implementation lives in this module (not in app/actions/wishes.py)
# because the #399 dormant-boundary inventory confines presence wiring to its
# runtime seam files; wishes.py re-exports this contract under its pinned name.

WISH_STATUS_PROPOSED = "proposed"
WISH_STATUS_ACCEPTED = "accepted"
WISH_STATUS_RUNNING = "running"
WISH_STATUS_COMPLETED = "completed"
WISH_STATUS_FAILED = "failed"
WISH_STATUS_CANCELLED = "cancelled"
WISH_STATUS_DEFERRED = "deferred"
WISH_STATUS_EXPIRED = "expired"
WISH_STATUS_SUPERSEDED = "superseded"
WISH_STATUS_UNAVAILABLE = "unavailable"

WISH_TERMINAL_STATUSES = frozenset({
    WISH_STATUS_COMPLETED,
    WISH_STATUS_FAILED,
    WISH_STATUS_CANCELLED,
    WISH_STATUS_EXPIRED,
    WISH_STATUS_SUPERSEDED,
    WISH_STATUS_UNAVAILABLE,
})
WISH_LIVE_STATUSES = frozenset({
    WISH_STATUS_PROPOSED,
    WISH_STATUS_ACCEPTED,
    WISH_STATUS_RUNNING,
})

WISH_TTL_GAME_MINUTES = 60
WISH_DEFER_COOLDOWN_GAME_MINUTES = 30
WISH_ALREADY_RESOLVED = "WISH_ALREADY_RESOLVED"

_OPERATION_ACCEPT = "wish_accept"
_OPERATION_DEFER = "wish_defer"


def _wish_outcome(wish: CharacterWish) -> Dict[str, Any]:
    """Stable command outcome: the three keys pinned by the W2-B contract."""
    return {"wish_id": wish.id, "status": wish.status, "task_id": wish.task_id}


def settle_wish_for_task(
    session: Session,
    task: CharacterTask,
    status: str,
    game_timestamp: int,
    *,
    terminal_reason: Optional[str] = None,
) -> Optional[CharacterWish]:
    """Derive the linked wish's state from its task's actual outcome.

    The ONE reconciliation owner used by every terminal task writer:
    ``activate`` -> running, ``complete_task`` -> completed, ``fail_task`` ->
    failed, admin cancel -> cancelled, death -> cancelled. A wish that is
    already terminal keeps its committed outcome (a failed wish stays failed
    when death later cancels the task); no writer ever resurrects it.
    """
    if task.id is None:
        return None
    wish = session.query(CharacterWish).filter_by(task_id=task.id).first()
    if wish is None or wish.status in WISH_TERMINAL_STATUSES:
        return wish
    wish.status = status
    if terminal_reason is not None:
        wish.terminal_reason = terminal_reason
    wish.updated_at = int(game_timestamp)
    return wish


def _wish_is_live(
    wish: CharacterWish,
    game_timestamp: int,
    authority_epoch: Optional[int] = None,
) -> bool:
    """A wish that still blocks a same-dedup-key proposal.

    M1 (#441 PR2): a ``proposed`` row is stale -- not live -- once it is
    expired at the current game time or was proposed under an authority
    epoch other than the caller's. Accepted/running rows are real work and
    stay live regardless of epoch; a deferred row blocks only inside its
    cooldown and before its TTL. This is a pure read: no row is rewritten or
    transitioned.
    """
    if wish.status in (WISH_STATUS_ACCEPTED, WISH_STATUS_RUNNING):
        return True
    if wish.status == WISH_STATUS_PROPOSED:
        if _wish_expired(wish, game_timestamp):
            return False
        return (
            authority_epoch is None
            or int(wish.authority_epoch) == int(authority_epoch)
        )
    return (
        wish.status == WISH_STATUS_DEFERRED
        and wish.deferred_until_game is not None
        and int(wish.deferred_until_game) > int(game_timestamp)
        and not _wish_expired(wish, game_timestamp)
    )


def _wish_expired(wish: CharacterWish, game_timestamp: int) -> bool:
    """Inclusive TTL boundary: at ``valid_until_game`` the wish is expired."""
    return (
        wish.valid_until_game is not None
        and int(game_timestamp) >= int(wish.valid_until_game)
    )


def _wish_action_available(settings: Settings, action_type: str) -> bool:
    return getattr(settings.actions, action_type, None) is not None


def _require_wish_authority(
    session: Session,
    character: Character,
    settings: Settings,
    *,
    authority_epoch: Optional[int],
    session_generation: Optional[str],
    now_utc: Optional[float],
) -> None:
    """Flag OFF is disabled; flag ON needs the live PRESENT lease."""
    if not arbiter.flag_enabled(settings):
        raise lease.PresenceError(
            lease.PRESENCE_UNAVAILABLE, 409, "wish authority disabled"
        )
    arbiter.validate_authority(
        session,
        character.id,
        authority_epoch=authority_epoch,
        session_generation=session_generation,
        now_utc=now_utc,
    )


def _wish_command_payload(operation: str, wish_id: int) -> Dict[str, Any]:
    """Hash-bound payload: one idempotency key cannot serve two commands."""
    return {"operation": operation, "wish_id": int(wish_id)}


def _wish_replay(
    session: Session,
    character: Character,
    *,
    operation: str,
    wish_id: int,
    authority_epoch: Optional[int],
    session_generation: Optional[str],
    idempotency_key: Optional[str],
    now_utc: Optional[float],
) -> Optional[Dict[str, Any]]:
    """Return the stored outcome for this key, or None; never writes."""
    if not idempotency_key:
        return None
    receipt = lease.get_receipt(
        session,
        character_id=character.id,
        owner_id=character.user_id,
        session_generation=session_generation,
        authority_epoch=authority_epoch,
        idempotency_key=idempotency_key,
        now_utc=now_utc,
    )
    if receipt is None:
        return None
    payload = _wish_command_payload(operation, wish_id)
    if lease._payload_hash(payload) != receipt["payload_hash"]:
        raise lease.PresenceError(
            lease.COMMAND_CONFLICT, 409,
            "idempotency key reused with different payload",
        )
    return receipt["outcome"]


def _wish_record_receipt(
    session: Session,
    character: Character,
    *,
    operation: str,
    wish_id: int,
    authority_epoch: Optional[int],
    session_generation: Optional[str],
    idempotency_key: Optional[str],
    outcome: Dict[str, Any],
    now_utc: Optional[float],
) -> None:
    """Record the outcome under the caller's live authority (one row per key)."""
    if not idempotency_key:
        return
    lease.put_receipt(
        session,
        character_id=character.id,
        owner_id=character.user_id,
        session_generation=session_generation,
        authority_epoch=authority_epoch,
        idempotency_key=idempotency_key,
        payload=_wish_command_payload(operation, wish_id),
        outcome=outcome,
        now_utc=now_utc,
    )


def _load_wish(
    session: Session, world_id: str, character: Character, wish_id: int
) -> CharacterWish:
    wish = session.get(CharacterWish, int(wish_id))
    if wish is None:
        raise lease.PresenceError(
            WISH_ALREADY_RESOLVED, 404, "wish not found"
        )
    if wish.world_id != world_id or wish.character_id != character.id:
        raise lease.PresenceError(
            WISH_ALREADY_RESOLVED, 409, "wish does not belong to caller"
        )
    return wish


def propose_wish(
    session: Session,
    world_id: str,
    character: Character,
    *,
    action_type: str,
    params: Dict[str, Any],
    source_text: str,
    reason: str,
    dedup_key: str,
    context_revision: int,
    authority_epoch: Optional[int],
    session_generation: Optional[str],
    game_timestamp: int,
    settings: Settings,
    valid_until_game: Optional[int] = None,
) -> Optional[CharacterWish]:
    """Flag-gated proposal; never creates a task or an execution event.

    Flag OFF returns None without writing (legacy surface unchanged). Flag ON
    requires the live PRESENT lease (same rule as ``enqueue_task``). A live
    wish with the same semantic ``dedup_key`` is not duplicated.
    """
    if not arbiter.flag_enabled(settings):
        return None
    _require_wish_authority(
        session,
        character,
        settings,
        authority_epoch=authority_epoch,
        session_generation=session_generation,
        now_utc=_presence_now(session),
    )
    if character.world_id != world_id:
        raise lease.PresenceError(
            lease.PRESENCE_UNAVAILABLE, 409, "wish world mismatch"
        )
    for existing in (
        session.query(CharacterWish)
        .filter_by(character_id=character.id, dedup_key=dedup_key)
        .all()
    ):
        if _wish_is_live(existing, game_timestamp, authority_epoch):
            return None

    stamp = int(game_timestamp)
    wish = CharacterWish(
        world_id=world_id,
        character_id=character.id,
        status=WISH_STATUS_PROPOSED,
        source_text=source_text,
        action_type=action_type,
        params=dict(params or {}),
        reason=reason,
        dedup_key=dedup_key,
        context_revision=int(context_revision),
        authority_epoch=int(authority_epoch),
        created_game=stamp,
        valid_until_game=(
            int(valid_until_game)
            if valid_until_game is not None
            else stamp + WISH_TTL_GAME_MINUTES
        ),
        created_at=stamp,
        updated_at=stamp,
    )
    session.add(wish)
    session.flush()
    return wish


def _accept_wish_effect(
    session: Session,
    world_id: str,
    character: Character,
    wish: CharacterWish,
    game_timestamp: int,
    settings: Settings,
    *,
    authority_epoch: Optional[int],
    session_generation: Optional[str],
    now_utc: float,
    context_revision: Optional[int] = None,
) -> Dict[str, Any]:
    """Revalidate and apply one acceptance; returns the outcome dict."""
    if wish.status in WISH_TERMINAL_STATUSES:
        return _wish_outcome(wish)
    if wish.status in (WISH_STATUS_ACCEPTED, WISH_STATUS_RUNNING):
        # Already accepted: idempotent outcome, never a second task.
        return _wish_outcome(wish)
    if (
        context_revision is not None
        and int(context_revision) != int(wish.context_revision)
    ):
        # The caller's live context moved past the proposal: refuse without
        # touching the wish (no task, no status change).
        raise lease.PresenceError(
            lease.PRESENCE_STALE, 409, "wish context revision is stale"
        )
    if wish.status == WISH_STATUS_DEFERRED:
        if (
            wish.deferred_until_game is not None
            and int(game_timestamp) < int(wish.deferred_until_game)
        ):
            raise lease.PresenceError(
                WISH_ALREADY_RESOLVED, 409, "wish is deferred"
            )
    if _wish_expired(wish, game_timestamp):
        wish.status = WISH_STATUS_EXPIRED
        wish.terminal_reason = "ttl"
        wish.updated_at = int(game_timestamp)
        return _wish_outcome(wish)
    if int(wish.authority_epoch) != int(authority_epoch):
        raise lease.PresenceError(
            lease.PRESENCE_STALE, 409, "wish authority epoch is stale"
        )
    if not character.alive:
        raise lease.PresenceError(
            lease.PRESENCE_UNAVAILABLE, 409, "character is not available"
        )
    if character.world_id != world_id:
        raise lease.PresenceError(
            lease.PRESENCE_UNAVAILABLE, 409, "wish world mismatch"
        )
    if not _wish_action_available(settings, wish.action_type):
        wish.status = WISH_STATUS_UNAVAILABLE
        wish.terminal_reason = "unknown_action"
        wish.updated_at = int(game_timestamp)
        return _wish_outcome(wish)

    task = enqueue_task(
        session,
        world_id,
        character,
        wish.action_type,
        "player",
        dict(wish.params or {}),
        int(game_timestamp),
        settings,
        authority_epoch=authority_epoch,
        session_generation=session_generation,
        now_utc=now_utc,
    )
    if task is None:
        wish.status = WISH_STATUS_UNAVAILABLE
        wish.terminal_reason = "busy"
        wish.updated_at = int(game_timestamp)
        return _wish_outcome(wish)
    wish.task_id = task.id
    wish.status = WISH_STATUS_ACCEPTED
    wish.updated_at = int(game_timestamp)
    return _wish_outcome(wish)


def accept_wish(
    session: Session,
    world_id: str,
    character: Character,
    wish_id: int,
    game_timestamp: int,
    settings: Settings,
    *,
    authority_epoch: Optional[int] = None,
    session_generation: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    now_utc: Optional[float] = None,
    context_revision: Optional[int] = None,
) -> Dict[str, Any]:
    """Exactly-once owner acceptance inside the caller's serialized transaction.

    The caller takes ``lease.serialized`` before the first read and commits
    exactly once; this function never commits. Flag OFF raises
    ``PresenceError(PRESENCE_UNAVAILABLE)`` before any write. When the caller
    supplies its live ``context_revision`` it must match the one stored on the
    wish, else the command is refused before any task or wish mutation.
    """
    now = arbiter.utc_now(now_utc)
    _require_wish_authority(
        session,
        character,
        settings,
        authority_epoch=authority_epoch,
        session_generation=session_generation,
        now_utc=now,
    )
    replay = _wish_replay(
        session,
        character,
        operation=_OPERATION_ACCEPT,
        wish_id=wish_id,
        authority_epoch=authority_epoch,
        session_generation=session_generation,
        idempotency_key=idempotency_key,
        now_utc=now,
    )
    if replay is not None:
        return replay
    wish = _load_wish(session, world_id, character, wish_id)
    outcome = _accept_wish_effect(
        session,
        world_id,
        character,
        wish,
        game_timestamp,
        settings,
        authority_epoch=authority_epoch,
        session_generation=session_generation,
        now_utc=now,
        context_revision=context_revision,
    )
    _wish_record_receipt(
        session,
        character,
        operation=_OPERATION_ACCEPT,
        wish_id=wish_id,
        authority_epoch=authority_epoch,
        session_generation=session_generation,
        idempotency_key=idempotency_key,
        outcome=outcome,
        now_utc=now,
    )
    return outcome


def _defer_wish_effect(
    wish: CharacterWish,
    game_timestamp: int,
    *,
    authority_epoch: Optional[int],
) -> Dict[str, Any]:
    """Revalidate and apply one deferral; returns the outcome dict."""
    if wish.status in WISH_TERMINAL_STATUSES:
        return _wish_outcome(wish)
    if wish.status in (WISH_STATUS_ACCEPTED, WISH_STATUS_RUNNING):
        raise lease.PresenceError(
            WISH_ALREADY_RESOLVED, 409, "wish already accepted"
        )
    if wish.status == WISH_STATUS_DEFERRED:
        # Cooldown already armed: a second command never extends it.
        return _wish_outcome(wish)
    if _wish_expired(wish, game_timestamp):
        wish.status = WISH_STATUS_EXPIRED
        wish.terminal_reason = "ttl"
        wish.updated_at = int(game_timestamp)
        return _wish_outcome(wish)
    if int(wish.authority_epoch) != int(authority_epoch):
        raise lease.PresenceError(
            lease.PRESENCE_STALE, 409, "wish authority epoch is stale"
        )
    wish.status = WISH_STATUS_DEFERRED
    wish.deferred_until_game = (
        int(game_timestamp) + WISH_DEFER_COOLDOWN_GAME_MINUTES
    )
    wish.updated_at = int(game_timestamp)
    return _wish_outcome(wish)


def defer_wish(
    session: Session,
    world_id: str,
    character: Character,
    wish_id: int,
    game_timestamp: int,
    settings: Settings,
    *,
    authority_epoch: Optional[int] = None,
    session_generation: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    now_utc: Optional[float] = None,
) -> Dict[str, Any]:
    """Exactly-once owner deferral; same boundary and receipt rules as accept."""
    now = arbiter.utc_now(now_utc)
    _require_wish_authority(
        session,
        character,
        settings,
        authority_epoch=authority_epoch,
        session_generation=session_generation,
        now_utc=now,
    )
    replay = _wish_replay(
        session,
        character,
        operation=_OPERATION_DEFER,
        wish_id=wish_id,
        authority_epoch=authority_epoch,
        session_generation=session_generation,
        idempotency_key=idempotency_key,
        now_utc=now,
    )
    if replay is not None:
        return replay
    wish = _load_wish(session, world_id, character, wish_id)
    outcome = _defer_wish_effect(
        wish, game_timestamp, authority_epoch=authority_epoch
    )
    _wish_record_receipt(
        session,
        character,
        operation=_OPERATION_DEFER,
        wish_id=wish_id,
        authority_epoch=authority_epoch,
        session_generation=session_generation,
        idempotency_key=idempotency_key,
        outcome=outcome,
        now_utc=now,
    )
    return outcome


def expire_wish(
    session: Session,
    world_id: str,
    character: Character,
    wish_id: int,
    game_timestamp: int,
    settings: Settings,
) -> Dict[str, Any]:
    """TTL sweep: at/after ``valid_until_game`` the wish expires exactly once.

    No-op before the boundary (inclusive at it), no task, no penalty. Flag OFF
    only reads: the legacy surface stays byte-equivalent.
    """
    wish = session.get(CharacterWish, int(wish_id))
    if (
        wish is None
        or wish.world_id != world_id
        or wish.character_id != character.id
    ):
        return {"wish_id": int(wish_id), "status": None, "task_id": None}
    if (
        arbiter.flag_enabled(settings)
        and wish.status in (WISH_STATUS_PROPOSED, WISH_STATUS_DEFERRED)
        and _wish_expired(wish, game_timestamp)
    ):
        wish.status = WISH_STATUS_EXPIRED
        wish.terminal_reason = "ttl"
        wish.updated_at = int(game_timestamp)
    return _wish_outcome(wish)


# ---------- #441 PR2: read-only wish offer projection ----------
#
# The offers endpoint is a PROJECTION of the wish service, never a command:
# it reuses the acceptance predicates (world/owner, live authority epoch,
# proposed-only liveness, inclusive TTL, action availability, busy guard)
# and mutates nothing -- no wish/task/receipt/lease row, no event, no commit.
# The route owns authentication and the live-authority gate; this function
# only reads.

WISH_OFFERS_LIMIT = 3
WISH_OFFER_CHARACTER_UNAVAILABLE = "character_unavailable"
WISH_OFFER_UNKNOWN_ACTION = "unknown_action"
WISH_OFFER_BUSY = "busy"


def wish_offers(
    session: Session,
    world_id: str,
    character: Character,
    *,
    authority_epoch: int,
    game_timestamp: int,
    settings: Settings,
    limit: int = WISH_OFFERS_LIMIT,
) -> list[Dict[str, Any]]:
    """Latest proposed wish per semantic key for the caller's live epoch.

    Only rows a live PRESENT lease could act on are projected: this
    character's world, ``proposed`` status (a deferred row is never an offer,
    even after its cooldown), ``created_game <= G``, unexpired at the
    inclusive TTL boundary (``valid_until_game`` NULL or ``> G``) and the
    validated live ``authority_epoch``. Newest first
    (``created_game DESC, id DESC``), one row per ``dedup_key``, at most
    ``limit`` offers -- the first one is the active one. Raw params and the
    dedup key are never exposed.
    """
    now = int(game_timestamp)
    rows = (
        session.query(CharacterWish)
        .filter(
            CharacterWish.world_id == world_id,
            CharacterWish.character_id == character.id,
            CharacterWish.status == WISH_STATUS_PROPOSED,
            CharacterWish.created_game <= now,
            or_(
                CharacterWish.valid_until_game.is_(None),
                CharacterWish.valid_until_game > now,
            ),
            CharacterWish.authority_epoch == int(authority_epoch),
        )
        .order_by(CharacterWish.created_game.desc(), CharacterWish.id.desc())
    )
    busy = (
        session.query(CharacterTask.id)
        .filter_by(character_id=character.id, status="active")
        .first()
        is not None
    )
    offers: list[Dict[str, Any]] = []
    seen: set[str] = set()
    for wish in rows:
        if wish.dedup_key in seen:
            continue
        seen.add(wish.dedup_key)
        available, unavailable_reason = _wish_offer_availability(
            character, wish, settings, busy=busy
        )
        offers.append({
            "wish_id": wish.id,
            "status": wish.status,
            "action_type": wish.action_type,
            "source_text": wish.source_text,
            "reason": wish.reason,
            "context_revision": wish.context_revision,
            "created_game": wish.created_game,
            "valid_until_game": wish.valid_until_game,
            "available": available,
            "unavailable_reason": unavailable_reason,
        })
        if len(offers) >= limit:
            break
    return offers


def _wish_offer_availability(
    character: Character,
    wish: CharacterWish,
    settings: Settings,
    *,
    busy: bool,
) -> tuple[bool, Optional[str]]:
    """The acceptance predicates as a pure check (same reasons accept records).

    Order mirrors ``_accept_wish_effect``: character usability, action
    availability, then the enqueue busy guard. Nothing here changes state.
    """
    if not character.alive:
        return False, WISH_OFFER_CHARACTER_UNAVAILABLE
    if not _wish_action_available(settings, wish.action_type):
        return False, WISH_OFFER_UNKNOWN_ACTION
    if busy:
        return False, WISH_OFFER_BUSY
    return True, None
