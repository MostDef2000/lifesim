"""M4 AI Worker (SPEC §52): drain -> prompt -> transport -> validate -> result.

Fixed daily order (spec R4): interactive/critical drain -> memory capture +
consolidation -> background drain. All failures stay inside the worker;
the world keeps its deterministic path (constitution П2).

#401 W2-D: ``run_planning_phase`` is the OFF-LOOP planning consumer. It is
never called from the tick loop; it runs with its own session, scans
committed pending planning rows on startup (a lost wakeup loses nothing),
claims one row at a time with an opaque ``claim_token``, performs inference
with NO open database transaction, and finalizes through a conditional
update fenced on (request id, ``status == "claimed"``, exact token) inside a
fresh serialized transaction. A late worker whose claim was reclaimed is a
silent no-op, never an error that stops the sweep.
"""
import json
import logging
import threading
import uuid
from typing import Dict, List, Optional, Tuple

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.ai import gateway as ai_gateway
from app.ai.prompts import (
    build_decision_prompt,
    build_dialogue_prompt,
    build_resident_advice_prompt,
)
from app.ai.schemas import validate_resident_advice, validate_response
from app.ai.transports import LlmTransport, build_transport
from app.db.models import AiRequest, Character, CharacterTask, DialogueTurn
from app.events.events import EventType, log_event

logger = logging.getLogger("vl1.worker")

# #401 W2-D: post-commit wakeup for the off-loop planning consumer. The
# gateway hook only SETS it; the consumer never blocks on it (it scans
# committed pending rows), so a lost signal loses nothing.
PLANNING_WAKE = threading.Event()


def _is_planning(req: AiRequest) -> bool:
    """A planning row is a ``decide`` row carrying the persisted marker;
    every other row stays on the legacy drain."""
    return bool((req.context or {}).get("planning"))


def _is_resident_advice(req: AiRequest) -> bool:
    """#531 D4: versioned resident discriminator inside the planning row."""
    return bool((req.context or {}).get("resident_advice"))


def _projection_hash(session: Session, world_id: str, character_id: str) -> str:
    import hashlib

    from app.social.knowledge import projection_fingerprint

    fp = projection_fingerprint(session, world_id, character_id, character_id)
    return hashlib.sha256(repr(fp).encode("utf-8")).hexdigest()[:16]


def _expire_stale_resident_advice(session: Session, world_id: str,
                                  game_timestamp: int) -> int:
    """#531 D6: fresh-clock expiry before claim — advice past its deadline
    is failed terminally and never reaches inference."""
    rows = (
        session.query(AiRequest)
        .filter(
            AiRequest.world_id == world_id,
            AiRequest.task == "decide",
            AiRequest.status.in_(["pending", "claimed", "done"]),
        )
        .all()
    )
    expired = 0
    for row in rows:
        if not _is_resident_advice(row):
            continue
        adv = (row.context or {}).get("resident_advice") or {}
        deadline = adv.get("deadline")
        if deadline is None or int(deadline) >= int(game_timestamp):
            continue
        if row.status == "done":
            # Fix round MINOR-4: ready advice never consumed past its
            # deadline expires terminally (counted in metrics).
            result = dict(row.result or {})
            result["advice_state"] = "expired"
            result["skip_reason"] = "expired"
            done = session.execute(
                update(AiRequest)
                .where(
                    AiRequest.id == row.id,
                    AiRequest.status == "done",
                )
                .values(status="expired", result=result,
                        processed_at=int(game_timestamp))
            )
        else:
            done = session.execute(
                update(AiRequest)
                .where(
                    AiRequest.id == row.id,
                    AiRequest.status == row.status,
                )
                .values(status="failed", error="advice expired",
                        processed_at=int(game_timestamp))
            )
        expired += done.rowcount or 0
    if expired:
        session.commit()
    return expired


def _counts_today(session: Session, world_id: str, day_start: int) -> Dict:
    rows = (
        session.query(AiRequest)
        .filter(
            AiRequest.world_id == world_id,
            AiRequest.processed_at >= day_start,
            AiRequest.processed_at < day_start + 1440,
            AiRequest.status.in_(["done"]),
        )
        .all()
    )
    per_task: Dict[str, int] = {}
    for r in rows:
        per_task[r.task] = per_task.get(r.task, 0) + 1
    return {"total": sum(per_task.values()), "per_task": per_task}


def _process_request(session: Session, world_id: str, settings, req: AiRequest,
                     transport: LlmTransport, day_start: int,
                     counts: Dict) -> None:
    budgets = settings.llm.budgets
    if counts["total"] >= budgets.max_per_day:
        req.status, req.error = "skipped", "budget: max_per_day"
        req.processed_at = day_start
        return
    if counts["per_task"].get(req.task, 0) >= budgets.per_task.get(
            req.task, 0):
        req.status, req.error = "skipped", f"budget: {req.task}"
        req.processed_at = day_start
        return

    raw, data, error = None, None, ""
    for _ in range(settings.llm.retry + 1):
        prompt_bundle = _build_prompt(session, world_id, settings, req)
        prompt = prompt_bundle["prompt"]
        schema_hint = _SCHEMA_HINTS[req.task]
        try:
            raw = transport.complete(prompt, schema_hint)
        except Exception as exc:  # transport failure -> retry -> failed
            error = f"transport error: {exc}"
            continue
        ok, data, error = validate_response(
            req.task, raw, prompt_bundle, settings.llm.min_confidence)
        if ok:
            break

    if data is None:
        req.status = "failed"
        req.error = error or "unknown failure"
        req.processed_at = day_start
        return

    req.status = "done"
    req.result = data
    req.processed_at = day_start
    counts["total"] += 1
    counts["per_task"][req.task] = counts["per_task"].get(req.task, 0) + 1
    session.flush()

    if req.task == "decide":
        applied = _apply_decision(session, world_id, req, settings)
        req.result = {**data, "applied": bool(applied)}


_SCHEMA_HINTS = {
    "decide": "decision",
    "classify": "classify",
    "dialogue": "dialogue",
    "summarize": "summarize",
}


def _build_prompt(session: Session, world_id: str, settings, req: AiRequest
                  ) -> Dict:
    if req.task == "decide" and _is_resident_advice(req):
        # #531 D3: resident-specific bounded builder — never the legacy
        # free-form reason prompt, never available_actions overwrite.
        return build_resident_advice_prompt(
            session, world_id, req.character_id, settings,
            req.context.get("resident_advice") or {},
            now=req.game_timestamp)
    if req.task == "decide":
        bundle = build_decision_prompt(
            session, world_id, req.character_id, settings,
            req.context.get("event_type", "UNKNOWN"), now=req.game_timestamp)
        # #530 D6: the legacy recent_memories line (unfiltered M4
        # summaries) is replaced before inference by the fail-closed
        # personal-knowledge projection for this knower/audience.
        # prompts.py itself is untouched (direct-builder pins stay).
        # Fix round MAJOR-2: FAIL CLOSED. Any projection failure
        # replaces the legacy line with [] — the unfiltered summaries
        # must never reach inference as a fallback.
        _summaries530 = []
        try:
            from app.social.knowledge import project_knowledge

            _proj530 = project_knowledge(
                session, world_id, req.character_id, req.character_id,
                purpose="planning", now=req.game_timestamp)
            _summaries530 = [s["summary"] for s in _proj530]
        except Exception:
            logger.warning("knowledge projection failed; failing closed",
                           exc_info=True)
            _summaries530 = []
        _lines530 = []
        for _line in bundle["prompt"].split("\n"):
            if _line.startswith("recent_memories:"):
                _line = "recent_memories: " + json.dumps(_summaries530)
            _lines530.append(_line)
        bundle = {**bundle, "prompt": "\n".join(_lines530)}
        req.context = {**req.context,
                       "available_actions": bundle["available_actions"],
                       "nearby": bundle["nearby"]}
        return bundle
    if req.task == "dialogue":
        return {"prompt": build_dialogue_prompt(
            session, world_id, req.character_id,
            req.context.get("messages", []))}
    if req.task == "classify":
        return {"prompt": f"current_event: "
                f"{req.context.get('event_type', 'UNKNOWN')}\n"
                "Classify importance 0-100. Reply strict JSON: "
                '{"importance": int}'}
    if req.task == "summarize":
        from app.ai.prompts import build_summarize_prompt
        return {"prompt": build_summarize_prompt(
            req.context.get("summaries", []))}
    return {"prompt": json.dumps(req.context)}


def _apply_decision(session: Session, world_id: str, req: AiRequest,
                    settings=None) -> bool:
    """Spec R7: a valid decision is recorded as an event and executed via
    the existing M2 path (SOCIALIZE task, source='ai') — constitution П1:
    the LLM proposes intent, existing mechanics mutate the world.

    #399 PR3 step 3: with ``presence_authority_enabled`` ON the worker holds no
    owner authority, so it must never write the legacy direct ``STARTED`` task;
    the decision is rejected gracefully (logged applied=False) and the world
    keeps its deterministic path. Flag OFF keeps the legacy write. Callers
    without explicit settings (direct helper use) fall back to the live
    PRESENT lease as the authority signal."""
    data = req.result or {}
    decision = data.get("decision")
    target = data.get("target_character_id")

    applied = decision == "socialize_with" and target
    if applied:
        me = session.query(Character).filter_by(
            world_id=world_id, id=req.character_id).first()
        other = session.query(Character).filter_by(
            world_id=world_id, id=target).first()
        applied = (
            me is not None and me.alive
            and other is not None and other.alive
            and me.location_id == other.location_id
        )
    if applied:
        from app.actions import arbiter

        # Fail closed when no explicit settings are threaded in: a helper
        # without authority context must not write a raw task. The production
        # caller (`_process_request`) always passes settings, so flag OFF keeps
        # the legacy write and flag ON skips it.
        authority_on = (
            True if settings is None else arbiter.flag_enabled(settings)
        )
        if authority_on:
            # No owner authority in the worker: skip the direct write instead
            # of bypassing the arbiter with an unstamped STARTED task.
            applied = False
        else:
            ts = req.game_timestamp
            session.add(CharacterTask(
                character_id=req.character_id,
                priority=1,
                task_type="SOCIALIZE",
                target_id=target,
                status="STARTED",
                source="ai",
                parameters=json.dumps({
                    "target_id": target,
                    "affection_at_start": 0.0,
                    "request_id": req.id,
                }),
                created_at=ts,
                started_at=ts,
                ends_at=ts + 30,
            ))
            session.flush()

    log_event(
        session, world_id, req.processed_at or req.game_timestamp,
        EventType.AI_DECISION,
        actor_id=req.character_id, target_id=target,
        # #530 D6: generated reasoning ("reason") never enters
        # /world/events — the payload carries only the decision facts.
        payload={
            "request_id": req.id,
            "decision": decision,
            "target_character_id": target,
            "confidence": data.get("confidence"),
            "applied": bool(applied),
        },
    )
    return bool(applied)


def _drain(session: Session, world_id: str, settings, transport: LlmTransport,
           priorities: List[str], day_start: int, counts: Dict) -> None:
    rows = (
        session.query(AiRequest)
        .filter(
            AiRequest.world_id == world_id,
            AiRequest.status == "pending",
            AiRequest.priority.in_(priorities),
        )
        .order_by(AiRequest.id)
        .all()
    )
    for req in rows:
        # #401 W2-D: planning rows belong to run_planning_phase only.
        if _is_planning(req):
            continue
        _process_request(session, world_id, settings, req, transport,
                         day_start, counts)


def run_ai_phase(session: Session, world_id: str, settings,
                 game_timestamp: int, transport: Optional[LlmTransport] = None
                 ) -> None:
    """Daily AI phase (spec R4). Gate R1 is the first line: llm-off does
    nothing at all (byte-identity, AE5'')."""
    if not settings.llm.enabled:
        return
    if transport is None:
        transport = build_transport(settings.llm)

    day_start = (game_timestamp // 1440) * 1440
    counts = _counts_today(session, world_id, day_start)

    # 1. critical + interactive
    _drain(session, world_id, settings, transport,
           ["critical", "interactive"], day_start, counts)

    # 2. memory capture + consolidation (previous day's window)
    from app.ai.memory import capture_memories, consolidate_memories
    capture_memories(session, world_id, settings, game_timestamp)
    consolidate_memories(session, world_id, settings, game_timestamp,
                         transport)

    # 3. background
    _drain(session, world_id, settings, transport, ["background"],
           day_start, counts)


# ---------- #401 W2-D: off-loop planning consumer ----------

# #401 W2-D (M01-R1): bounded claim window in game minutes. A claim older
# than this belongs to a worker that died mid-inference, so the sweep returns
# it to ``pending``. One planning cap window (6 game hours) is far above any
# bounded inference (timeout_sec * (retry + 1) = 60 s real) and below a game
# day, so a lost claim never strands a request for long.
PLANNING_CLAIM_WINDOW_MINUTES = 360


def _claim_age_anchor(req: AiRequest) -> int:
    """Game-minute anchor of the current claim.

    New claims persist their stamp in ``context["claim"]["claimed_at"]``;
    rows claimed without a stamp (pre-existing/seeded rows) fall back to the
    request's own game timestamp.
    """
    claim = (req.context or {}).get("claim")
    if isinstance(claim, dict) and isinstance(claim.get("claimed_at"), int):
        return claim["claimed_at"]
    return int(req.game_timestamp)


def _reap_stale_claims(session: Session, world_id: str,
                       game_timestamp: int) -> int:
    """Return abandoned planning claims to ``pending`` (M01-R1).

    A claim is abandoned when its age exceeds the bounded window; a claim
    inside the window is never stolen. The release is a conditional UPDATE
    on the exact (id, claimed status, token) triple, so a racing owner that
    re-claimed in between keeps its row. Committed before any new claim.
    """
    rows = (
        session.query(AiRequest)
        .filter(
            AiRequest.world_id == world_id,
            AiRequest.status == "claimed",
            AiRequest.task == "decide",
        )
        .all()
    )
    reaped = 0
    for row in rows:
        if not _is_planning(row):
            continue
        age = game_timestamp - _claim_age_anchor(row)
        if age <= PLANNING_CLAIM_WINDOW_MINUTES:
            continue
        released = session.execute(
            update(AiRequest)
            .where(
                AiRequest.id == row.id,
                AiRequest.status == "claimed",
                AiRequest.claim_token == row.claim_token,
            )
            .values(status="pending", claim_token=None)
        )
        reaped += released.rowcount
    if reaped:
        session.commit()
        logger.info("released %d stale planning claim(s)", reaped)
    return reaped


def _claim_planning_request(
    session: Session, world_id: str, game_timestamp: int
) -> Optional[Tuple[int, str, Optional[int]]]:
    """Claim the oldest pending planning row with a fresh opaque token.

    The claim is one short transaction: a conditional UPDATE gated on the
    row still being pending, committed before any inference. The authority
    epoch is snapshotted in the same transaction so finalization can
    revalidate it. A racing consumer that lost the race simply retries the
    next row.
    """
    from app.db.models import CharacterPresence

    while True:
        rows = (
            session.query(AiRequest)
            .filter(
                AiRequest.world_id == world_id,
                AiRequest.status == "pending",
                AiRequest.task == "decide",
            )
            .order_by(AiRequest.id)
            .all()
        )
        # Fix round MAJOR-3: priority first (critical < interactive <
        # background), FIFO by id within a priority.
        _rank = ai_gateway.PRIORITY_RANK
        rows.sort(key=lambda r: (_rank.get(r.priority, 2), r.id))
        candidate = next((r for r in rows if _is_planning(r)), None)
        if candidate is None:
            return None
        token = uuid.uuid4().hex
        claimed = session.execute(
            update(AiRequest)
            .where(
                AiRequest.id == candidate.id,
                AiRequest.status == "pending",
            )
            .values(
                status="claimed",
                claim_token=token,
                # Claim-age stamp read by the stale-claim reaper.
                context={
                    **(candidate.context or {}),
                    "claim": {"claimed_at": game_timestamp},
                },
            )
        )
        if claimed.rowcount == 1:
            presence = (
                session.query(CharacterPresence)
                .filter_by(character_id=candidate.character_id)
                .first()
            )
            epoch_snapshot = (
                None if presence is None else int(presence.epoch)
            )
            session.commit()
            # The identity map may hold pre-claim values (expire_on_commit
            # can be off); the consumer always re-reads after the claim.
            session.expire_all()
            return candidate.id, token, epoch_snapshot
        session.rollback()


def _tier0_decision(session: Session, world_id: str, settings,
                    req: AiRequest, game_timestamp: int) -> Optional[Dict]:
    """#401 W2-D Tier 0: a routine request whose top ranked candidate is a
    critical (survival) action is unambiguous — resolve it with the pure
    ranker and ZERO transport calls."""
    if req.task != "decide":
        return None
    if _is_resident_advice(req):
        # #531 D1: resident advice is only for genuinely competing
        # noncritical goals — Tier 0 never resolves it deterministically.
        return None
    character = session.query(Character).filter_by(
        world_id=world_id, id=req.character_id).first()
    if character is None:
        return None
    from app.actions.ranker import rank_candidates

    ranked = rank_candidates(session, world_id, character, game_timestamp,
                             settings)
    if not ranked or not ranked[0].critical:
        return None
    top = ranked[0]
    params = top.params or {}
    return {
        "decision": top.action_type,
        "target_character_id": params.get("target_id"),
        "confidence": 1.0,
        "reason": top.reason,
    }


def _infer_planning(session: Session, world_id: str, settings,
                    req: AiRequest, transport: LlmTransport,
                    game_timestamp: int) -> Tuple[Optional[Dict], str]:
    """Resolve one claimed request. NO database transaction stays open
    across the transport call (the claim was committed, prompt reads are
    rolled back before inference)."""
    data = _tier0_decision(session, world_id, settings, req, game_timestamp)
    if data is not None:
        return data, ""

    prompt_bundle = _build_prompt(session, world_id, settings, req)
    prompt = prompt_bundle["prompt"]
    resident = _is_resident_advice(req)
    schema_hint = "resident_advice" if resident else _SCHEMA_HINTS["decide"]
    # End the read transaction before the blocking transport call.
    session.rollback()

    data, error = None, ""
    for _ in range(settings.llm.retry + 1):
        try:
            raw = transport.complete(prompt, schema_hint)
        except Exception as exc:  # transport failure -> retry -> failed
            error = f"transport error: {exc}"
            continue
        if resident:
            ok, data, error = validate_resident_advice(
                raw, prompt_bundle, settings.llm.min_confidence)
        else:
            ok, data, error = validate_response(
                "decide", raw, prompt_bundle, settings.llm.min_confidence)
        if ok:
            break
        data = None
    return data, error


def _finalize_planning(
    session: Session,
    world_id: str,
    settings,
    request_id: int,
    token: str,
    epoch_snapshot: Optional[int],
    game_timestamp: int,
    data: Optional[Dict],
    error: str,
) -> None:
    """Fenced finalization in a fresh serialized transaction.

    The write is conditional on the exact claim (request id, claimed
    status, own token): a late worker whose claim was reclaimed matches no
    row and is a silent no-op. The authority epoch snapshotted at claim
    time is revalidated before any result is applied.
    """
    from app.db.models import CharacterPresence
    from app.presence import lease as presence_lease

    if session.in_transaction():
        session.rollback()
    with presence_lease.serialized(session):
        req = (
            session.query(AiRequest)
            .populate_existing()
            .filter_by(id=request_id)
            .one_or_none()
        )
        # No early return inside serialized(): the BEGIN IMMEDIATE block
        # must exit normally so the single commit below always runs.
        if req is not None:
            presence = (
                session.query(CharacterPresence)
                .filter_by(character_id=req.character_id)
                .first()
            )
            current_epoch = None if presence is None else int(presence.epoch)
            stale_epoch = current_epoch != epoch_snapshot
            # #531 D3/D5/D6: resident advice is revalidated at finalization
            # (fresh clock deadline, profile fingerprint, evidence
            # projection) and stored — never executed by the worker.
            resident = _is_resident_advice(req)
            if resident and data is not None and not stale_epoch:
                adv = (req.context or {}).get("resident_advice") or {}
                from app.ai.transports import llm_config_fingerprint

                if int(game_timestamp) > int(adv.get("deadline", 0)):
                    data, error = None, "advice expired"
                elif adv.get("config_id") != llm_config_fingerprint(
                        settings.llm):
                    data, error = None, "profile switched"
                else:
                    try:
                        current_hash = _projection_hash(
                            session, world_id, req.character_id)
                    except Exception:
                        current_hash = None
                    if current_hash != adv.get("projection_hash"):
                        data, error = None, "stale evidence"
            values: Dict = {"processed_at": game_timestamp}
            if stale_epoch:
                values.update(status="failed", error="stale authority epoch")
            elif data is not None and resident:
                adv = (req.context or {}).get("resident_advice") or {}
                stored = {
                    **data,
                    "advice_state": "ready",
                    "contract_version": adv.get("contract_version", 1),
                    "config_id": adv.get("config_id"),
                    "snapshot_token": adv.get("snapshot_token"),
                    "predecessor_task_id": adv.get("predecessor_task_id"),
                    "resident_revision": adv.get("resident_revision"),
                    "expected_completion": adv.get("expected_completion"),
                    "deadline": adv.get("deadline"),
                    "projection_hash": adv.get("projection_hash"),
                    "applied": False,
                }
                values.update(status="done", result=stored, error=None)
            elif data is not None:
                values.update(status="done", result=data, error=None)
            else:
                values.update(
                    status="failed", error=error or "unknown failure")
            finalized = session.execute(
                update(AiRequest)
                .where(
                    AiRequest.id == request_id,
                    AiRequest.status == "claimed",
                    AiRequest.claim_token == token,
                )
                .values(**values)
            )
            if finalized.rowcount == 1 and not stale_epoch and data is not None:
                req = (
                    session.query(AiRequest)
                    .populate_existing()
                    .filter_by(id=request_id)
                    .one()
                )
                if resident:
                    # #531 D4: the worker persists advice; S1 consumes it.
                    # Never execute resident tasks here.
                    pass
                else:
                    applied = _apply_decision(session, world_id, req, settings)
                    req.result = {**data, "applied": bool(applied)}
    session.commit()


def run_planning_phase(
    session: Session,
    world_id: str,
    settings,
    game_timestamp: int,
    transport: Optional[LlmTransport] = None,
) -> None:
    """#401 W2-D off-loop planning consumer (R8/R11).

    Scans committed pending planning rows on startup, claims one at a time,
    infers with no open transaction, and finalizes under the claim fence.
    """
    if not settings.llm.enabled:
        return
    if not settings.world.presence_authority_enabled:
        return
    if transport is None:
        transport = build_transport(settings.llm)

    # Startup sweep (M01-R1): an abandoned claim is released before the
    # claim loop; a fresh claim is never stolen.
    _reap_stale_claims(session, world_id, game_timestamp)
    # #531 D6: fresh-clock expiry of resident advice before any claim.
    _expire_stale_resident_advice(session, world_id, game_timestamp)

    while True:
        claimed = _claim_planning_request(session, world_id, game_timestamp)
        if claimed is None:
            return
        request_id, token, epoch_snapshot = claimed
        req = session.get(AiRequest, request_id)
        if req is None:
            continue
        data, error = _infer_planning(
            session, world_id, settings, req, transport, game_timestamp)
        _finalize_planning(
            session, world_id, settings, request_id, token, epoch_snapshot,
            game_timestamp, data, error)


# Seconds the consumer waits between sweeps: the wake event is the fast
# path, this timeout is the recovery path for a signal lost mid-run.
PLANNING_CONSUMER_POLL_SECONDS = 5.0


class PlanningConsumer:
    """#401 W2-D bounded off-loop planning consumer (lifespan-owned).

    One daemon thread waits on ``PLANNING_WAKE`` and runs
    ``run_planning_phase`` with its OWN sessions — the tick loop never runs
    planning inference. The first sweep runs before the first wait (startup
    scan of committed pending rows), so a wakeup lost before boot cannot
    strand work. ``stop`` is idempotent and joins the thread so lifespan
    shutdown leaks nothing.
    """

    def __init__(self, settings, session_factory):
        self._settings = settings
        self._session_factory = session_factory
        self._world_id = settings.world.world_id
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="vl1-planning-consumer", daemon=True,
        )

    def start(self) -> "PlanningConsumer":
        self._thread.start()
        return self

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        # Unblock the bounded wait; a stray set only causes one extra
        # (empty) sweep, it never strands a row.
        PLANNING_WAKE.set()
        if self._thread.is_alive():
            self._thread.join(timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            # Clear BEFORE the sweep: a wake raised during the sweep stays
            # set and re-arms the next wait; the startup sweep covers a
            # wake lost before boot.
            PLANNING_WAKE.clear()
            self._sweep()
            PLANNING_WAKE.wait(timeout=PLANNING_CONSUMER_POLL_SECONDS)

    def _sweep(self) -> None:
        """One planning sweep on its own session; a failure never kills the
        consumer (the world keeps its deterministic path, П2)."""
        try:
            with self._session_factory() as session:
                from app.db.models import WorldClock

                clock = (
                    session.query(WorldClock)
                    .filter_by(world_id=self._world_id)
                    .first()
                )
                game_timestamp = (
                    int(clock.game_timestamp) if clock is not None else 0
                )
                run_planning_phase(
                    session, self._world_id, self._settings, game_timestamp,
                )
                session.commit()
        except Exception:  # the bounded consumer must survive any sweep
            logger.exception("planning consumer sweep failed; continuing")


def start_planning_consumer(settings, session_factory) -> PlanningConsumer:
    """Spawn the bounded off-loop planning consumer (lifespan startup)."""
    return PlanningConsumer(settings, session_factory).start()


def process_dialogue(session: Session, world_id: str, settings,
                     character_id: str, messages: List[Dict],
                     session_id: str, game_timestamp: int,
                     transport: Optional[LlmTransport] = None
                     ) -> Optional[str]:
    """Synchronous dialogue (spec R9): enqueue + immediate processing.
    Journal-only: dialogue never mutates the world."""
    if not settings.llm.enabled:
        return None
    req_id = ai_gateway.enqueue_dialogue(
        session, world_id, settings, character_id, messages, game_timestamp,
        session_id)
    for msg in messages:
        session.add(DialogueTurn(
            world_id=world_id, session_id=session_id,
            character_id=character_id, role=msg.get("role", "user"),
            content=msg.get("content", ""), game_timestamp=game_timestamp,
            request_id=req_id))
    if req_id is None:
        return None
    session.flush()
    if transport is None:
        transport = build_transport(settings.llm)

    req = session.query(AiRequest).filter_by(id=req_id).first()
    day_start = (game_timestamp // 1440) * 1440
    _process_request(session, world_id, settings, req, transport,
                     day_start, _counts_today(session, world_id, day_start))
    session.flush()

    if req.status == "done" and req.result:
        reply = req.result.get("reply", "")
        session.add(DialogueTurn(
            world_id=world_id, session_id=session_id,
            character_id=character_id, role="assistant", content=reply,
            game_timestamp=game_timestamp, request_id=req_id))
        session.flush()
        return reply
    return None
