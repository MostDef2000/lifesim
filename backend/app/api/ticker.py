"""#151 [alpha-v1][engine] Live tick driver: the API runtime advances game time.

Sibling of ws.py's event poll — but for TIME. A single asyncio task
(started in the FastAPI lifespan, so `vl1 serve` and `uvicorn app.run:app`
both get it) steps the simulation on a real-time interval by calling
Engine.step — batch-mode semantics reused verbatim (bulk needs decay,
progress_tick catch-up per app.actions.lifecycle, weather/fire/external/
crime/electricity phases, hour/day boundary phases). Nothing here
reinvents phase logic.

Speed: world_clock.time_scale means "game minutes advance time_scale×
faster than real" (see app.simulation.weather). The driver therefore earns
time_scale × live_tick_interval_s / 60 game-minutes per beat and steps
whole minutes once at least one has accumulated; the fractional remainder
is carried across beats, so long-run speed matches time_scale exactly.

Single writer per world (#151): the live driver REPLACES an external
cron-driven `vl1 simulate` — never run both against one DB. The batch
simulate CLI is a separate process that never builds the API app, so it
never starts this driver.

SQLite courtesy: one short-lived session per tick, committed at the end of
the step; no session is held across awaits. A failed tick (e.g. lock
contention) is logged and the loop continues — an error must not kill the
driver or the server. is_paused → the beat is skipped (task stays alive
and resumes when the world unpauses).
"""

import asyncio
import fcntl
import logging

logger = logging.getLogger("vl1.ticker")

# Process-lifetime fd holding the single-writer flock (None when this
# process is not the ticker — second worker/server on the same DB).
_TICK_LOCK_FD = None

# session.info marker set by step_world_live_in_session when a real tick
# stepped. The legacy wrapper reads it to commit only on the existing
# successful tick path (pause / sub-minute no-ops must stay commit-free).
_STEPPED_INFO = "ticker.step_world_live_in_session.stepped"

# session.info marker set by the tick's expiry-first presence sweep (C2a,
# #441) lives on app.presence.lease.PRESENCE_MUTATED_INFO: the lease service
# marks it whenever it mutates a presence row OR participant, so the legacy
# wrapper commits that mutation even when the tick itself is paused or earns
# no whole game minute. The marker is popped by step_world_live.


class _FixedPresenceClock:
    """``PresenceClock``-shaped source pinned to the tick's authority instant.

    One serialized tick transaction takes ONE UTC reading; every presence
    decision inside it (expiry sweep, pause check, simulation presence) reads
    this fixed value, so no decision can straddle a lease TTL boundary.
    """

    def __init__(self, now_utc: float) -> None:
        self._now_utc = float(now_utc)

    def now_utc(self) -> float:
        return self._now_utc

    def monotonic_now(self) -> float:
        # Constant, never decreasing: a single transaction has no ordering
        # between two readings that a monotonic guard would need to preserve.
        return 0.0


def _live_presence_holds(session) -> bool:
    """#399 PR4 A3b (C3): any live PRESENT lease in this world?

    Live means PRESENT with a real-time TTL in the future of the presence
    clock (the same clock the lease service uses). Read-only; the caller
    owns the transaction.

    C2a (#441): inside a live tick the driver pins ONE UTC authority instant
    on ``session.info`` -- this check reads it instead of sampling again, so
    the pause decision uses the same instant as the expiry sweep. Outside a
    tick the key is absent and the real clock is used.
    """
    from app.actions import arbiter
    from app.db.models import CharacterPresence
    from app.presence import lease as presence_lease

    authority_now = session.info.get(presence_lease.AUTHORITY_NOW_INFO)
    now = (
        float(authority_now)
        if authority_now is not None
        else arbiter.utc_now(None)
    )
    return (
        session.query(CharacterPresence)
        .filter(
            CharacterPresence.state == presence_lease.STATE_PRESENT,
            CharacterPresence.expires_at.isnot(None),
            CharacterPresence.expires_at > now,
        )
        .first()
        is not None
    )



def _ensure_character_health(session, world_id: str) -> None:
    """Data-integrity self-heal before the tick's health phase.

    ``apply_health_decay`` requires the 1:1 ``character_health`` row for
    every alive character; a world with a character created outside the
    population generator/player factory (imports, fixtures, hand-built
    worlds) would otherwise abort the whole tick body on every beat and
    never advance the clock. Additive only: existing rows are never
    touched; a complete world costs one indexed LEFT JOIN.
    """
    from app.db.models import Character, CharacterHealth

    missing = (
        session.query(Character.id)
        .outerjoin(
            CharacterHealth, CharacterHealth.character_id == Character.id
        )
        .filter(
            Character.world_id == world_id,
            Character.alive.is_(True),
            CharacterHealth.character_id.is_(None),
        )
        .all()
    )
    if not missing:
        return
    for (character_id,) in missing:
        session.add(CharacterHealth(
            character_id=character_id,
            health=100.0,
            body_temperature=36.6,
            stress=0.0,
        ))
    session.flush()


def step_world_live_in_session(session, settings, carry: float) -> float:
    """Run one live tick body on a caller-owned session; return the carry.

    This is the real tick body: clock read, pause/no-op, due/minutes
    calculation, Engine construction and step. It never creates a session
    and never commits — an outer caller that takes the write lock and
    serializes the call owns the single transaction and commit.
    Engine.step runs with ``commit_interval=False`` so the persistence
    interval does not commit from inside the step.

    C2a (#441): with ``presence_authority_enabled`` and a published runtime
    generation, ONE UTC instant is taken at the top of the serialized
    transaction and pinned on ``session.info``. The expiry sweep, the pause
    decision and every simulation presence decision in this tick read that
    same instant -- never a second sample. The expiry sweep runs BEFORE the
    pause check and BEFORE Engine.step, so an expired lease is recorded
    before any effect it newly permits; the wrapper commits it even when the
    tick itself is paused or too short. Without a published generation there
    is no authority to fence with: the sweep is skipped (no fabricated
    generation, no expiry boundary written) and the legacy pause/step path
    runs on the real clock as before.
    """
    from app.actions import arbiter
    from app.db.models import PresenceRuntimeState
    from app.db.models import WorldClock as WorldClockModel
    from app.presence import lease as presence_lease
    from app.simulation.engine import Engine, TickScheduler, WorldClock

    world_id = settings.world.world_id
    authority_clock = None
    runtime = None
    if settings.world.presence_authority_enabled:
        runtime = session.get(PresenceRuntimeState, 1)
        if runtime is not None:
            authority_now = float(arbiter.utc_now(None))
            session.info[presence_lease.AUTHORITY_NOW_INFO] = authority_now
            authority_clock = _FixedPresenceClock(authority_now)
    row = (
        session.query(WorldClockModel)
        .filter_by(world_id=world_id)
        .first()
    )
    if row is None:
        return carry
    if authority_clock is not None:
        # Expiry-first: record the real-time sweep at boundary G in THIS
        # transaction before any effect it newly permits (the pause bypass)
        # and before Engine.step.
        expired = presence_lease.expire(
            session,
            runtime_generation=runtime.generation,
            game_timestamp=int(row.game_timestamp),
            event_cursor=presence_lease.journal_cursor(session, world_id),
            clock=authority_clock,
        )
        if expired:
            session.info[presence_lease.PRESENCE_MUTATED_INFO] = True
    if bool(row.is_paused):
        # #399 PR4 A3b (C3/A02/A09): under presence authority the pause only
        # holds while a live PRESENT lease exists (real-time TTL). After the
        # last leave or a real-time expiry the next tick resumes AI even
        # though WorldClock.is_paused is set. Flag OFF keeps the legacy skip.
        if (
            not settings.world.presence_authority_enabled
            or _live_presence_holds(session)
        ):
            return carry  # paused: skip ticking, keep the task alive
    due = carry + float(row.time_scale) * (
        settings.world.live_tick_interval_s / 60.0
    )
    minutes = int(due)
    if minutes < 1:
        return due
    _ensure_character_health(session, world_id)
    clock = WorldClock(initial_timestamp=int(row.game_timestamp))
    engine = Engine(clock, TickScheduler())
    # Exactly the batch-mode step (clock persist + weather/fire/external/
    # crime/police/electricity + needs → character → health → hour/day
    # boundaries); Engine.step writes the clock row back on this session.
    # commit_interval=False: the caller owns the single commit.
    engine.step(
        minutes, session=session, world_id=world_id, settings=settings,
        commit_interval=False,
    )
    session.info[_STEPPED_INFO] = True
    return due - minutes


def step_world_live(session_factory, settings, carry: float) -> float:
    """Run one live tick; return the fractional game-minute carry.

    Paused (or missing) clock → no-op. Fewer than 1 whole earned
    game-minute → no-op (the carry keeps accumulating). The clock row is
    re-read every tick, so /admin/world/pause, /resume and /timescale take
    effect without a restart.

    Legacy wrapper: opens the session, runs step_world_live_in_session and
    commits exactly once on the successful tick path (pause / sub-minute
    no-ops commit nothing) -- or when the tick's expiry-first presence sweep
    mutated rows (C2a, #441), so a paused / no-step tick still records an
    expired lease. One commit at most, never two.

    #399 PR4 A3a: with ``presence_authority_enabled`` ON the tick takes
    SQLite's write lock (``BEGIN IMMEDIATE``) BEFORE its first read, so the
    live tick and presence writers serialize on one transaction. The tick
    body runs inside that transaction and never re-enters ``serialized()``.
    Flag OFF keeps the legacy plain-session path unchanged.
    """
    with session_factory() as session:
        if settings.world.presence_authority_enabled:
            from app.presence import lease as presence_lease

            with presence_lease.serialized(session):
                result = step_world_live_in_session(session, settings, carry)
            presence_mutated = session.info.pop(
                presence_lease.PRESENCE_MUTATED_INFO, False
            )
        else:
            result = step_world_live_in_session(session, settings, carry)
            presence_mutated = False
        stepped = session.info.pop(_STEPPED_INFO, False)
        if stepped or presence_mutated:
            session.commit()
        return result


async def run_tick_loop(settings, session_factory) -> None:
    """Tick, then sleep — forever. Never raises except on cancellation."""
    interval = settings.world.live_tick_interval_s
    carry = 0.0
    logger.info(
        "live tick driver started: world=%s interval_s=%s",
        settings.world.world_id, interval,
    )
    while True:
        try:
            carry = step_world_live(session_factory, settings, carry)
        except Exception:
            # #151: a failed tick (e.g. SQLite lock contention) must not
            # kill the driver or the server — log and continue on the next
            # beat. Note: the beat's earned fraction is NOT preserved here
            # (carry keeps its pre-beat value) — under sustained contention
            # the clock runs marginally slower than time_scale; acceptable
            # drift, never double-applied.
            logger.exception("live tick failed; continuing")
        await asyncio.sleep(interval)


def _publish_runtime_generation(settings, session_factory) -> str:
    """Publish one fresh durable runtime generation (ticker owner only).

    #399 PR3 step 2: the process that owns the ticker flock is the sole
    runtime authority. In one serialized write transaction it (a) replaces
    the ``presence_runtime_state`` singleton with the new generation and
    (b) invalidates every row still carrying any prior distinct
    ``runtime_generation`` (never a hardcoded value), committing exactly
    once. ``serialized()`` rolls the whole transaction back on any error, so
    a failed publish leaves no partial rows. No presence row is required —
    an empty DB publishes the singleton alone. Idempotent per tick start:
    the singleton is a single row (id=1), so a repeat publish replaces rather
    than duplicates.
    """
    import time
    import uuid

    from app.db.models import (
        CharacterPresence,
        PresenceRuntimeState,
    )
    from app.db.models import (
        WorldClock as WorldClockModel,
    )
    from app.presence import lease as presence_lease

    new_generation = f"runtime-{uuid.uuid4().hex}"
    published_at = time.time()
    with session_factory() as session:
        with presence_lease.serialized(session):
            clock_row = (
                session.query(WorldClockModel)
                .filter_by(world_id=settings.world.world_id)
                .first()
            )
            game_timestamp = (
                int(clock_row.game_timestamp) if clock_row is not None else 0
            )
            # (a) Replace the singleton generation (insert on first publish).
            state_row = session.get(PresenceRuntimeState, 1)
            if state_row is None:
                session.add(PresenceRuntimeState(
                    id=1,
                    generation=new_generation,
                    published_at=published_at,
                ))
            else:
                state_row.generation = new_generation
                state_row.published_at = published_at
            # (b) Invalidate every prior distinct generation.
            prior_generations = [
                generation
                for (generation,) in (
                    session.query(CharacterPresence.runtime_generation)
                    .filter(CharacterPresence.runtime_generation.isnot(None))
                    .filter(
                        CharacterPresence.runtime_generation != new_generation
                    )
                    .distinct()
                    .all()
                )
            ]
            for old_generation in prior_generations:
                # The journal cursor is world-scoped: pass None so every
                # invalidated row records its OWN world's watermark. The
                # alternative -- restricting the sweep to the configured
                # world -- would leave stale-generation rows in other worlds
                # un-fenced, so the per-row cursor is the choice that keeps
                # the existing generation-fencing semantics intact.
                presence_lease.invalidate_runtime(
                    session,
                    old_generation=old_generation,
                    new_generation=new_generation,
                    game_timestamp=game_timestamp,
                    event_cursor=None,
                )
        session.commit()
    return new_generation


def start_tick_driver(settings, session_factory) -> "asyncio.Task | None":
    """Spawn the driver on the running loop (lifespan startup).

    Single-writer guard (review F1): an OS-level flock on
    ``<db>.tick.lock`` — kernel-released on process death, so a crash can
    never wedge the next start. Only the process that takes the lock ticks;
    a second worker/server on the same DB logs and stays read-only on TIME.

    #399 PR3 step 2: when ``presence_authority_enabled`` is on, only this
    flock owner publishes a new durable runtime generation — a worker that
    fails to acquire the lock never invalidates anything. Failure to
    invalidate raises (the whole transaction is already rolled back) and the
    process does not start ticking.
    """
    db_path = settings.persistence.db_path
    lock_path = f"{db_path}.tick.lock"
    fd = open(lock_path, "w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        logger.warning(
            "live tick lock held by another process (%s); "
            "live ticking disabled in this one", lock_path,
        )
        fd.close()
        return None
    # Keep fd open for the process lifetime: closing it releases the lock.
    global _TICK_LOCK_FD
    _TICK_LOCK_FD = fd
    if settings.world.presence_authority_enabled:
        try:
            _publish_runtime_generation(settings, session_factory)
        except BaseException:
            _TICK_LOCK_FD = None
            fd.close()
            raise
    return asyncio.create_task(
        run_tick_loop(settings, session_factory), name="vl1-live-tick"
    )
