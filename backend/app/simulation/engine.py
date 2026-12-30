from dataclasses import dataclass
from typing import Callable, List

# #477 PR-6: Exila concierge cat — resident creature schedule + lazy seeding.
# The creature lives in world_creatures (models.WorldCreature); its schedule is
# a stateless pure derivation from the game timestamp (no per-hour table):
# 06-10 pier_greeting, 10-16 roaming, 16-20 pier_greeting, 20-23 resting_home,
# 23-06 boat_away (location_id NULL). The phase reconciles the stored row and
# emits CREATURE_MOVED only when the derived state/location changed.
EXILA_KIND = "exila"
EXILA_NAME = "Эксила"
# Stored only (design decision 9: no generation calls in PR-6): FLUX reference
# prompt for the future generator — muzzle drawing, light paws, striped tail.
EXILA_DESCRIPTOR = (
    "Concierge cat Exila on a harbour island: ink-and-gold illustrated grey "
    "tabby, muzzle drawing, light paws, striped tail, gentle expression, "
    "flat wash with fine ink linework."
)

_CREATURE_STATE_BY_HOUR = (
    # (start_hour, end_hour, state, location_role)
    (6, 10, "pier_greeting", "pier"),
    (10, 16, "roaming", "settlement"),
    (16, 20, "pier_greeting", "pier"),
    (20, 23, "resting_home", "home"),
)


def derived_state(ts: int, seed: int = 0) -> tuple[str, str | None]:
    """Stateless schedule: (state, location_role) for a game timestamp.

    Deterministic by design; `seed` is accepted for the caller's schedule_seed
    contract and intentionally does not alter windows in v1."""
    hour = (int(ts) // 60) % 24
    for start, end, state, role in _CREATURE_STATE_BY_HOUR:
        if start <= hour < end:
            return state, role
    return "boat_away", None


def resolve_creature_location(session, world_id: str, role: str | None):
    """Location id for a schedule role: pier → settlement → first location;
    home → first house → settlement → first; settlement → settlement → first;
    None (away) → None."""
    from app.db.models import Location

    if role is None:
        return None
    order = {
        "pier": ("pier", "settlement"),
        "settlement": ("settlement",),
        "home": ("house", "settlement"),
    }.get(role, ())
    for loc_type in order:
        loc = (
            session.query(Location)
            .filter_by(world_id=world_id, type=loc_type)
            .order_by(Location.id)
            .first()
        )
        if loc is not None:
            return loc.id
    loc = (
        session.query(Location)
        .filter_by(world_id=world_id)
        .order_by(Location.id)
        .first()
    )
    return loc.id if loc is not None else None


def _find_exila(session, world_id: str):
    from app.db.models import WorldCreature

    return (
        session.query(WorldCreature)
        .filter_by(world_id=world_id, kind=EXILA_KIND)
        .first()
    )


def _creature_timestamp(session, world_id: str) -> int:
    from app.db.models import WorldClock

    clock = session.query(WorldClock).filter_by(world_id=world_id).first()
    return int(clock.game_timestamp) if clock is not None else 0


SCHEDULE_BOUNDARY_HOURS = (6, 10, 16, 20, 23)
PET_COOLDOWN_MINUTES = 30


def schedule_window_start(ts: int) -> int:
    """Game timestamp where the schedule window containing `ts` began."""
    ts = int(ts)
    day_start = (ts // 1440) * 1440
    minute = ts % 1440
    first_hour = SCHEDULE_BOUNDARY_HOURS[0]
    if minute < first_hour * 60:
        # 00:00-06:00 belongs to the 23:00 window of the previous day.
        return day_start - 1440 + SCHEDULE_BOUNDARY_HOURS[-1] * 60
    start = day_start
    for hour in SCHEDULE_BOUNDARY_HOURS:
        if minute >= hour * 60:
            start = day_start + hour * 60
        else:
            break
    return start


def _schedule_boundaries(last_ts: int, now_ts: int) -> list[int]:
    """Chronological schedule boundary timestamps in (last_ts, now_ts]."""
    out: list[int] = []
    if now_ts <= last_ts:
        return out
    first_day = last_ts // 1440
    last_day = now_ts // 1440
    for day in range(first_day, last_day + 1):
        for hour in SCHEDULE_BOUNDARY_HOURS:
            boundary = day * 1440 + hour * 60
            if last_ts < boundary <= now_ts:
                out.append(boundary)
    return out


def ensure_exila(session, world_id: str, timestamp: int | None = None):
    """Singleton Exila row for a world — idempotent and race-safe: the partial
    unique index (world_id WHERE kind='exila') backs a savepoint insert with
    IntegrityError → savepoint-only rollback and re-read (the caller's outer
    transaction and pending writes are never rolled back). Caller owns the
    commit."""
    from sqlalchemy.exc import IntegrityError

    from app.db.models import World, WorldCreature

    existing = _find_exila(session, world_id)
    if existing is not None:
        return existing
    world = session.get(World, world_id)
    seed = int(world.seed) if world is not None else 0
    ts = int(timestamp) if timestamp is not None else _creature_timestamp(session, world_id)
    state, role = derived_state(ts, seed)
    row = WorldCreature(
        id=f"exila_{world_id}",
        world_id=world_id,
        kind=EXILA_KIND,
        name=EXILA_NAME,
        location_id=resolve_creature_location(session, world_id, role),
        state=state,
        schedule_seed=seed,
        descriptor_text=EXILA_DESCRIPTOR,
        interactions_count=0,
        last_interaction_ts=None,
        last_reconciled_ts=ts,
        approach_window_key=None,
        created_at=ts,
        updated_at=ts,
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
        return row
    except IntegrityError:
        # Another writer won the singleton race: the nested savepoint was
        # rolled back only — pending outer-transaction work stays intact.
        if row in session:
            session.expunge(row)
        existing = _find_exila(session, world_id)
        if existing is not None:
            return existing
        raise


def _emit_creature_moved(session, world_id, row, timestamp, state, location_id):
    from app.events.events import EventType, log_event

    previous_location = row.location_id
    row.state = state
    row.location_id = location_id
    row.updated_at = timestamp
    session.add(row)
    log_event(
        session,
        world_id,
        timestamp,
        EventType.CREATURE_MOVED,
        actor_id=row.id,
        location_id=location_id,
        payload={
            "creature_kind": row.kind,
            "name": row.name,
            "from_location": previous_location,
            "to_location": location_id,
            "state": state,
        },
    )


def _maybe_creature_approach(session, world_id, row, now):
    """Autonomous voluntary approach (D2): once per schedule window, when the
    cat is sufficiently familiar (interactions_count >= 3), present at a
    greeting/roaming window, and an owned player character stands at the same
    location with no active/planned task."""
    from app.db.models import Character, CharacterTask
    from app.events.events import EventType, log_event

    if int(row.interactions_count or 0) < 3:
        return
    if row.location_id is None or row.state not in ("pier_greeting", "roaming"):
        return
    window_key = f"{row.state}:{schedule_window_start(now)}"
    if row.approach_window_key == window_key:
        return
    players = (
        session.query(Character)
        .filter(
            Character.world_id == world_id,
            Character.alive.is_(True),
            Character.user_id.isnot(None),
            Character.location_id == row.location_id,
        )
        .order_by(Character.id)
        .all()
    )
    for player in players:
        busy = (
            session.query(CharacterTask.id)
            .filter(
                CharacterTask.character_id == player.id,
                CharacterTask.status.in_(("active", "planned")),
            )
            .first()
        )
        if busy is not None:
            continue
        row.approach_window_key = window_key
        row.updated_at = now
        session.add(row)
        log_event(
            session,
            world_id,
            now,
            EventType.CREATURE_INTERACTED,
            actor_id=player.id,
            target_id=row.id,
            location_id=row.location_id,
            payload={
                "action": "approach",
                "name": row.name,
                "creature_kind": row.kind,
                "creature_id": row.id,
            },
        )
        return


def run_creatures_phase(session, world_id: str, timestamp: int, settings=None):
    """Engine phase: reconcile the stored Exila row against the derived
    schedule across ALL crossed boundaries chronologically (last_reconciled_ts
    → timestamp): each crossing emits one CREATURE_MOVED at its boundary
    timestamp, so a bulk jump 22:00→07:00 emits departure (23:00) and return
    (06:00) in order, identical to minute-by-minute stepping. Final state is
    always derived(timestamp). Then the optional autonomous approach event
    (once per schedule window)."""
    row = ensure_exila(session, world_id, timestamp=timestamp)
    now = int(timestamp)
    last = row.last_reconciled_ts
    if last is None or now < int(last):
        last = now
    last = int(last)
    for boundary in _schedule_boundaries(last, now):
        state, role = derived_state(boundary, row.schedule_seed)
        location_id = resolve_creature_location(session, world_id, role)
        if (state, location_id) != (row.state, row.location_id):
            _emit_creature_moved(
                session, world_id, row, boundary, state, location_id)
    state, role = derived_state(now, row.schedule_seed)
    location_id = resolve_creature_location(session, world_id, role)
    if (state, location_id) != (row.state, row.location_id):
        _emit_creature_moved(session, world_id, row, now, state, location_id)
    if row.last_reconciled_ts != now:
        row.last_reconciled_ts = now
        session.add(row)
    _maybe_creature_approach(session, world_id, row, now)
    return row

@dataclass
class WorldClockState:
    game_timestamp: int
    is_paused: bool
    hour: int
    day: int

class WorldClock:
    def __init__(self, initial_timestamp: int = 0, is_paused: bool = False):
        self.timestamp = initial_timestamp
        self.is_paused = is_paused

    def tick(self, minutes: int = 1):
        if not self.is_paused:
            self.timestamp += minutes
        return self.timestamp

    def get_state(self) -> WorldClockState:
        # 1440 mins per day, 60 per hour
        day = self.timestamp // 1440
        remaining = self.timestamp % 1440
        hour = remaining // 60
        return WorldClockState(
            game_timestamp=self.timestamp,
            is_paused=self.is_paused,
            hour=hour,
            day=day
        )

class TickScheduler:
    def __init__(self):
        self.phases: List[str] = ["needs", "character", "economy", "daily"]
        self.history: List[str] = []

    def run_phase(self, phase_name: str, callback: Callable):
        self.history.append(phase_name)
        callback()

class Engine:
    def __init__(self, clock: WorldClock, scheduler: TickScheduler):
        self.clock = clock
        self.scheduler = scheduler

    def step(self, minutes: int = 1, session=None, world_id=None, settings=None,
             *, commit_interval: bool = True):
        # Bulk step: needs decay is linear over the window and the action
        # system's progress_tick uses catch-up semantics (bulk restore +
        # task-boundary processing), so one call per step is equivalent to
        # per-minute ticking while staying within the runtime budget.
        self.clock.tick(minutes)
        timestamp = self.clock.timestamp


        # Persist the clock so reports and snapshots see the real time
        if session is not None and world_id is not None:
            from app.db.models import WorldClock as WorldClockModel
            db_clock = (
                session.query(WorldClockModel)
                .filter_by(world_id=world_id)
                .first()
            )
            if db_clock is not None:
                db_clock.game_timestamp = timestamp

        # 0. Weather ensure (010 §71): one row per crossed day
        if session is not None and world_id is not None and settings is not None:
            from app.simulation.weather import get_or_create_weather

            day = timestamp // 1440
            self.scheduler.run_phase(
                "weather",
                lambda: get_or_create_weather(session, world_id, day, settings)
            )
            # 011 (§72): daily fire phase (spread/damage/burnout/spontaneous)
            from app.simulation.fire import run_fire_phase

            self.scheduler.run_phase(
                "fire",
                lambda: run_fire_phase(session, world_id, day, settings)
            )
            # 013: NPC utility trips + supply/demand multipliers (flag-gated)
            from app.external.npc_trips import (
                run_npc_trip_phase,
                update_service_multipliers,
            )

            self.scheduler.run_phase(
                "external_followups",
                lambda: (
                    update_service_multipliers(session, world_id, day, settings),
                    run_npc_trip_phase(session, world_id, day, settings),
                )
            )
            # 016 (§32-35): crime commit/witness + police resolution
            from app.crime.crime import run_crime_phase, run_police_phase

            self.scheduler.run_phase(
                "crime",
                lambda: run_crime_phase(
                    session, world_id, day, timestamp, settings)
            )
            self.scheduler.run_phase(
                "police",
                lambda: run_police_phase(
                    session, world_id, day, timestamp, settings)
            )
            # 017 (§26): house electricity supply/demand (flag-gated)
            from app.simulation.electricity import run_electricity_phase

            self.scheduler.run_phase(
                "electricity",
                lambda: run_electricity_phase(
                    session, world_id, day, timestamp, settings)
            )
            # #477 PR-6: resident creature schedule (session-gated only —
            # session=None history pins stay untouched).
            self.scheduler.run_phase(
                "creatures",
                lambda: run_creatures_phase(session, world_id, timestamp, settings)
            )

        # 1. Needs tick: apply decay for the whole window
        self.scheduler.run_phase(
            "needs",
            lambda: self._phase_needs(session, world_id, timestamp, minutes, settings)
        )

        # 2. Character tick: progress tasks (catch-up to `timestamp`)
        self.scheduler.run_phase(
            "character",
            lambda: self._phase_character(session, world_id, timestamp, settings)
        )

        # 2.5 Health decay (R4): critical thresholds drain health; health
        # <= 0 -> death path. Evaluated ONCE per step on the END-of-step
        # needs state (after catch-up restores) — a documented M1 bulk
        # checkpoint: same-day recoveries (eat/sleep before day end) do not
        # drain health, sustained multi-step starvation does.
        self.scheduler.run_phase(
            "health",
            lambda: self._phase_health(session, world_id, timestamp, minutes, settings)
        )

        # 3. Boundary detection
        # Hour rollover
        if timestamp % 60 == 0:
            self.scheduler.run_phase(
                "economy",
                lambda: self._phase_economy(session, world_id, timestamp)
            )

        # Day rollover
        if timestamp % 1440 == 0:
            day = timestamp // 1440
            self.scheduler.run_phase(
                "daily",
                lambda: self._phase_daily(session, world_id, day, timestamp, settings)
            )

        # Persistence commit interval (skipped when the caller owns commit)
        if (
            commit_interval
            and settings and session
            and timestamp % settings.ticks.persistence_commit_interval_game_minutes == 0
        ):
            session.commit()

    def _phase_needs(self, session, world_id, timestamp, minutes, settings):
        if session is None:
            return
        from app.characters.needs import apply_needs_decay
        apply_needs_decay(session, world_id, timestamp, minutes, settings)

    def _phase_character(self, session, world_id, timestamp, settings):
        if session is None:
            return
        # Logic for character tasks (M1 already has lifecycle.progress_tick)
        from app.actions.lifecycle import progress_tick
        progress_tick(session, world_id, timestamp, settings)

    def _phase_health(self, session, world_id, timestamp, minutes, settings):
        if session is None:
            return
        from app.characters.health import apply_health_decay
        apply_health_decay(session, world_id, timestamp, minutes, settings)

    def _phase_economy(self, session, world_id, timestamp):
        # M2: hourly economy tick reserved (no-op in M1).
        pass

    def _phase_daily(self, session, world_id, day, timestamp, settings):
        if session is None:
            return
        from app.simulation.daily import run_daily_handlers
        from app.simulation.snapshots import take_snapshot

        # Run daily handlers (salary, supply)
        run_daily_handlers(session, world_id, day, timestamp, settings)

        # Take snapshot if it's the interval
        if settings and day % settings.ticks.snapshot_interval_game_days == 0:
            # Path is derived from settings or a default runs/ directory
            snapshot_dir = (
                settings.persistence.snapshot_dir
                if settings.persistence else f"runs/{world_id}/snapshots"
            )
            # We pass the engine from the session (simplified)
            take_snapshot(session.get_bind(), session, world_id, timestamp, snapshot_dir)

