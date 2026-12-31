import hashlib
import re
import uuid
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

# #480 PR-8a: NPC offers provisioning (Anna + offer crate). Idempotent and
# race-safe (savepoint insert + re-read verification); nothing here commits.
OFFER_ANNA_PREFIX = "npc_anna_"
OFFER_ANNA_FIRST_NAME = "Анна"
OFFER_ANNA_LAST_NAME = "Ким"
OFFER_ANNA_BIRTH_DATE = "1995-01-01"
OFFER_ANNA_AGE = 31
OFFER_ANNA_SEX = "F"
OFFER_CRATE_METADATA_KEY = "offer_crate"


def sanitize_world_id_token(world_id: str) -> str:
    """Keep [A-Za-z0-9_-]; collapse everything else to '_'. When any
    character was replaced, append sha256(world_id)[:8] so distinct world
    ids differing only by punctuation can never collapse to one token."""
    raw = str(world_id)
    base = re.sub(r"[^A-Za-z0-9_-]", "_", raw)
    if base != raw:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        return f"{base}_{digest}"
    return base


def offer_anna_character_id(world_id: str) -> str:
    return f"{OFFER_ANNA_PREFIX}{sanitize_world_id_token(world_id)}"


def offer_crate_visual_instance_id(world_id: str, pier_location_id: int) -> str:
    return str(uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"{world_id}:offer-crate:{int(pier_location_id)}",
    ))


def _offer_metadata(raw) -> dict:
    import json as _json
    if isinstance(raw, dict):
        return raw
    try:
        data = _json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _is_offer_crate(obj) -> bool:
    return _offer_metadata(getattr(obj, "object_metadata", None)).get(
        OFFER_CRATE_METADATA_KEY) is True


def find_offer_pier(session, world_id: str):
    from app.db.models import Location

    return (
        session.query(Location)
        .filter_by(world_id=world_id, type="pier")
        .order_by(Location.id)
        .first()
    )


def find_offer_crate(session, world_id: str, pier_location_id=None):
    from app.db.models import WorldObject

    if pier_location_id is None:
        pier = find_offer_pier(session, world_id)
        if pier is None:
            return None
        pier_location_id = pier.id
    expected = offer_crate_visual_instance_id(world_id, pier_location_id)
    row = (
        session.query(WorldObject)
        .filter_by(world_id=world_id, visual_instance_id=expected)
        .first()
    )
    if row is not None:
        return row
    rows = (
        session.query(WorldObject)
        .filter_by(world_id=world_id, location_id=pier_location_id)
        .order_by(WorldObject.id)
        .all()
    )
    for candidate in rows:
        if _is_offer_crate(candidate):
            return candidate
    return None


def find_offer_anna(session, world_id: str):
    from app.db.models import Character

    return session.get(Character, offer_anna_character_id(world_id))


def _anna_identity_ok(row, world_id: str) -> bool:
    return bool(
        row is not None
        and row.world_id == world_id
        and row.id == offer_anna_character_id(world_id)
        and row.type == "npc"
        and row.user_id is None
        and row.first_name == OFFER_ANNA_FIRST_NAME
        and row.last_name == OFFER_ANNA_LAST_NAME
        and row.alive is True
    )


def _crate_identity_ok(row, world_id: str, pier_id: int) -> bool:
    return bool(
        row is not None
        and row.world_id == world_id
        and row.location_id == pier_id
        and _is_offer_crate(row)
    )


def ensure_offer_facts(session, world, timestamp: int | None = None):
    """Idempotently provision Anna and the offer crate for a world.

    Returns ``(anna, crate)``. Uses savepoint inserts with IntegrityError
    re-read + identity verification; unrelated database errors propagate.
    The caller owns the transaction/commit.
    """
    from sqlalchemy.exc import IntegrityError

    from app.db.models import Character, WorldObject

    world_id = getattr(world, "id", world)
    if not isinstance(world_id, str) or not world_id:
        raise ValueError("world id is required")
    ts = int(timestamp) if timestamp is not None else _creature_timestamp(
        session, world_id)
    pier = find_offer_pier(session, world_id)
    if pier is None:
        return None, None

    anna_id = offer_anna_character_id(world_id)
    anna = session.get(Character, anna_id)
    if anna is not None:
        if not _anna_identity_ok(anna, world_id):
            raise RuntimeError(
                f"offer anna id collision for world {world_id}")
    else:
        candidate = Character(
            id=anna_id,
            world_id=world_id,
            user_id=None,
            type="npc",
            first_name=OFFER_ANNA_FIRST_NAME,
            last_name=OFFER_ANNA_LAST_NAME,
            birth_date=OFFER_ANNA_BIRTH_DATE,
            age=OFFER_ANNA_AGE,
            sex=OFFER_ANNA_SEX,
            alive=True,
            location_id=pier.id,
            control_mode="DIRECT",
            created_at=ts,
            updated_at=ts,
        )
        try:
            with session.begin_nested():
                session.add(candidate)
                session.flush()
            anna = candidate
        except IntegrityError as exc:
            if candidate in session:
                session.expunge(candidate)
            anna = session.get(Character, anna_id)
            if anna is None or not _anna_identity_ok(anna, world_id):
                raise exc

    # Anna needs her needs/health rows: the needs phase requires them for
    # every alive character and a fresh Anna must never crash the tick.
    from app.db.models import CharacterHealth, CharacterNeeds

    if session.get(CharacterNeeds, anna.id) is None:
        session.add(CharacterNeeds(
            character_id=anna.id,
            hunger=50.0, thirst=50.0, energy=50.0, hygiene=50.0,
            comfort=50.0, social=50.0, safety=50.0,
            entertainment=50.0, privacy=50.0, updated_at=ts,
        ))
    if session.get(CharacterHealth, anna.id) is None:
        session.add(CharacterHealth(
            character_id=anna.id, health=100.0,
            body_temperature=36.6, stress=0.0,
        ))

    crate_visual = offer_crate_visual_instance_id(world_id, pier.id)
    crate = (
        session.query(WorldObject)
        .filter_by(world_id=world_id, visual_instance_id=crate_visual)
        .first()
    )
    if crate is not None:
        if not _crate_identity_ok(crate, world_id, pier.id):
            raise RuntimeError(
                f"offer crate identity collision for world {world_id}")
    else:
        existing = None
        for row in (
            session.query(WorldObject)
            .filter_by(world_id=world_id, location_id=pier.id)
            .order_by(WorldObject.id)
            .all()
        ):
            if _is_offer_crate(row):
                existing = row
                break
        if existing is not None:
            if existing.world_id == world_id and existing.location_id == pier.id:
                if not existing.visual_instance_id:
                    existing.visual_instance_id = crate_visual
                    session.add(existing)
                    session.flush()
                crate = existing
            else:
                raise RuntimeError(
                    f"offer crate metadata collision for world {world_id}")
        else:
            candidate = WorldObject(
                world_id=world_id,
                object_type="crate",
                subtype="offer",
                owner_character_id=None,
                owner_organization_id=None,
                location_id=pier.id,
                condition=100,
                quantity=1,
                object_metadata='{"offer_crate": true}',
                visual_instance_id=crate_visual,
                appearance_version=1,
            )
            try:
                with session.begin_nested():
                    session.add(candidate)
                    session.flush()
                crate = candidate
            except IntegrityError as exc:
                if candidate in session:
                    session.expunge(candidate)
                crate = (
                    session.query(WorldObject)
                    .filter_by(
                        world_id=world_id, visual_instance_id=crate_visual)
                    .first()
                )
                if crate is None or not _crate_identity_ok(
                    crate, world_id, pier.id
                ):
                    raise exc
    return anna, crate


def ensure_offer_facts_locked(session, world, timestamp: int | None = None):
    """Standalone ensure under the common BEGIN IMMEDIATE writer lock.

    Requires a fresh session; caller owns the commit.
    """
    from app.api import command_receipts

    with command_receipts.writer_txn(session):
        return ensure_offer_facts(session, world, timestamp)


def run_offers_phase(session, world_id: str, timestamp: int, settings=None):
    """Engine offers phase: ensure fixtures + persist offered expiries and
    reconcile accepted offers whose task already ended failed/cancelled."""
    from app.db.models import Character, CharacterTask, NpcOffer

    # Headless simulations have no user-owned living character: offers are a
    # player feature and must not alter their character/object invariants.
    has_player = (
        session.query(Character.id)
        .filter(
            Character.world_id == world_id,
            Character.user_id.isnot(None),
            Character.alive.is_(True),
        )
        .first()
        is not None
    )
    if not has_player:
        return
    ensure_offer_facts(session, world_id, timestamp=timestamp)
    now = int(timestamp)
    changed = False
    for row in (
        session.query(NpcOffer)
        .filter(
            NpcOffer.world_id == world_id,
            NpcOffer.state == "offered",
            NpcOffer.expires_game_ts <= now,
        )
        .all()
    ):
        row.state = "expired"
        row.updated_at = now
        session.add(row)
        changed = True
    for row in (
        session.query(NpcOffer)
        .filter(
            NpcOffer.world_id == world_id,
            NpcOffer.state == "accepted",
            NpcOffer.task_id.isnot(None),
        )
        .all()
    ):
        task = session.get(CharacterTask, row.task_id)
        if task is None:
            continue
        if task.status == "failed":
            row.state = "failed"
            row.updated_at = now
            session.add(row)
            changed = True
        elif task.status == "cancelled":
            row.state = "cancelled"
            row.updated_at = now
            session.add(row)
            changed = True
    if changed:
        session.flush()


# ---------- #488 demo entry: entry route segment + next-event projection ----------

# Stable entry-segment types (identity is (world_id, type), NEVER the display
# name of a random location) and the settlement->pier chain insert order.
ENTRY_SEGMENT_ANCHOR_TYPES = ("settlement", "pier")
ENTRY_SEGMENT_SPECS = (
    # (stable type, display name, capacity, axis fraction settlement->pier)
    ("garden", "Огород", 12, 0.30),
    ("trail", "Тропа", 12, 0.55),
    ("station", "Станция", 12, 0.78),
)
ENTRY_SEGMENT_DEFAULT_SHORTCUT_MINUTES = 10
# Anna's help offer cutoff (18:00 game time) — the existing #480 rule; the
# entry projection derives availability from it, no new NPC/schedule.
ANNA_HELP_CUTOFF_MINUTE = 1080
EXILA_STATE_LABELS = {
    "pier_greeting": "у причала",
    "roaming": "на острове",
    "resting_home": "дома",
    "boat_away": "ушла на катере",
}


def _entry_anchor(session, world_id: str, loc_type: str):
    """Resolve a segment anchor by (world, stable type). More than one row of
    the same type is an ambiguous collision — fail visibly, never guess."""
    from app.db.models import Location

    rows = (
        session.query(Location)
        .filter_by(world_id=world_id, type=loc_type)
        .order_by(Location.id)
        .all()
    )
    if len(rows) > 1:
        raise RuntimeError(
            f"ambiguous {loc_type} locations for world {world_id}: "
            f"ids={[row.id for row in rows]}"
        )
    return rows[0] if rows else None


def _entry_segment_location(session, world_id, loc_type, *, name, capacity,
                            x, y, parent_id):
    """Existing segment location for (world, stable type) or a savepoint
    insert. A single same-type row with a foreign name is an identity
    collision (visible failure); never silently reused."""
    from sqlalchemy.exc import IntegrityError

    from app.db.models import Location

    rows = (
        session.query(Location)
        .filter_by(world_id=world_id, type=loc_type)
        .order_by(Location.id)
        .all()
    )
    if len(rows) > 1:
        raise RuntimeError(
            f"ambiguous {loc_type} locations for world {world_id}: "
            f"ids={[row.id for row in rows]}"
        )
    if rows:
        row = rows[0]
        if row.name != name:
            raise RuntimeError(
                f"{loc_type} location identity collision for world {world_id}: "
                f"id={row.id} name={row.name!r} expected={name!r}"
            )
        return row, False
    candidate = Location(
        world_id=world_id, type=loc_type, name=name, parent_id=parent_id,
        capacity=capacity, x=x, y=y, access_level="public",
    )
    try:
        with session.begin_nested():
            session.add(candidate)
            session.flush()
        return candidate, True
    except IntegrityError:
        if candidate in session:
            session.expunge(candidate)
        again = (
            session.query(Location)
            .filter_by(world_id=world_id, type=loc_type)
            .order_by(Location.id)
            .all()
        )
        if len(again) != 1 or again[0].name != name:
            raise
        return again[0], False


def _entry_link_added(session, world_id, from_id, to_id, travel_minutes):
    """Insert one directed LocationLink when absent (idempotent)."""
    from app.db.models import LocationLink

    existing = (
        session.query(LocationLink)
        .filter_by(world_id=world_id, from_location_id=from_id,
                   to_location_id=to_id)
        .first()
    )
    if existing is not None:
        return False
    session.add(LocationLink(
        world_id=world_id, from_location_id=from_id, to_location_id=to_id,
        travel_minutes=int(travel_minutes),
    ))
    return True


def ensure_entry_segment(session, world, timestamp=None):
    """Idempotently ensure the entry route segment for a world.

    Chain: settlement -> garden -> trail -> station -> pier, bidirectional,
    with the settlement <-> pier shortcut retained (created only when absent).
    Locations resolve by (world, stable type); an ambiguous collision raises.
    Coordinates lie on the settlement-pier axis when both anchors carry
    coordinates. Houses, house links and the BFS router are untouched.
    Returns a summary dict, or None when settlement/pier are missing (nothing
    written). Caller owns the transaction/commit.
    """
    from app.db.models import LocationLink

    world_id = getattr(world, "id", world)
    if not isinstance(world_id, str) or not world_id:
        raise ValueError("world id is required")
    settlement = _entry_anchor(session, world_id, "settlement")
    pier = _entry_anchor(session, world_id, "pier")
    if settlement is None or pier is None:
        return None

    # Shortcut travel minutes: existing settlement<->pier link value when
    # present, else the documented default. The shortcut itself is never
    # modified when present; it is only created when entirely absent.
    shortcut_links = (
        session.query(LocationLink)
        .filter_by(world_id=world_id)
        .filter(
            ((LocationLink.from_location_id == settlement.id)
             & (LocationLink.to_location_id == pier.id))
            | ((LocationLink.from_location_id == pier.id)
               & (LocationLink.to_location_id == settlement.id))
        )
        .all()
    )
    if shortcut_links:
        total_minutes = max(1, int(shortcut_links[0].travel_minutes))
    else:
        total_minutes = ENTRY_SEGMENT_DEFAULT_SHORTCUT_MINUTES

    has_coords = (
        settlement.x is not None and settlement.y is not None
        and pier.x is not None and pier.y is not None
    )
    nodes = [settlement]
    created = []
    for loc_type, name, capacity, fraction in ENTRY_SEGMENT_SPECS:
        x = y = None
        if has_coords:
            x = round(settlement.x + (pier.x - settlement.x) * fraction, 2)
            y = round(settlement.y + (pier.y - settlement.y) * fraction, 2)
        row, was_created = _entry_segment_location(
            session, world_id, loc_type, name=name, capacity=capacity,
            x=x, y=y, parent_id=settlement.id,
        )
        if was_created:
            created.append(loc_type)
        nodes.append(row)
    nodes.append(pier)

    # Leg travel minutes: proportional to the axis distance, at least 1 each.
    fractions = [0.0] + [spec[3] for spec in ENTRY_SEGMENT_SPECS] + [1.0]
    links_added = 0
    for idx in range(len(nodes) - 1):
        leg = max(1, round(total_minutes * (fractions[idx + 1] - fractions[idx])))
        a, b = nodes[idx], nodes[idx + 1]
        if _entry_link_added(session, world_id, a.id, b.id, leg):
            links_added += 1
        if _entry_link_added(session, world_id, b.id, a.id, leg):
            links_added += 1
    session.flush()

    shortcut_retained = bool(shortcut_links)
    if not shortcut_links:
        if _entry_link_added(session, world_id, settlement.id, pier.id,
                             total_minutes):
            links_added += 1
        if _entry_link_added(session, world_id, pier.id, settlement.id,
                             total_minutes):
            links_added += 1
        session.flush()

    return {
        "settlement_id": settlement.id,
        "garden_id": nodes[1].id,
        "trail_id": nodes[2].id,
        "station_id": nodes[3].id,
        "pier_id": pier.id,
        "created": created,
        "links_added": links_added,
        "shortcut_retained": shortcut_retained,
    }


def ensure_entry_segment_locked(session, world, timestamp=None):
    """Standalone ensure under the common BEGIN IMMEDIATE writer lock.

    Requires a fresh session; caller owns the commit.
    """
    from app.api import command_receipts

    with command_receipts.writer_txn(session):
        return ensure_entry_segment(session, world, timestamp)


def next_entry_event(now_ts):
    """Additive next-event projection from game time only.

    Candidates: Anna's help-offer cutoff (18:00 = minute 1080; before the
    cutoff today, else tomorrow) and the next Exila schedule boundary —
    whichever comes first (Anna wins an exact tie). Returns
    ``{"kind", "at_game_ts", "label"}`` or None for an unusable timestamp.
    """
    try:
        ts = int(now_ts)
    except (TypeError, ValueError):
        return None
    if ts < 0:
        return None
    day_start = (ts // 1440) * 1440
    minute = ts % 1440
    if minute < ANNA_HELP_CUTOFF_MINUTE:
        anna_at = day_start + ANNA_HELP_CUTOFF_MINUTE
    else:
        anna_at = day_start + 1440 + ANNA_HELP_CUTOFF_MINUTE
    candidates = [(
        anna_at, 0, "anna_cutoff", "Анна: помощь до 18:00",
    )]
    today = ts // 1440
    exila_boundaries = sorted(
        day * 1440 + hour * 60
        for day in (today, today + 1)
        for hour in SCHEDULE_BOUNDARY_HOURS
    )
    exila_at = next((b for b in exila_boundaries if b > ts), None)
    if exila_at is not None:
        state, _role = derived_state(exila_at)
        label = f"Эксила: {EXILA_STATE_LABELS.get(state, state)}"
        candidates.append((exila_at, 1, "exila_schedule", label))
    at, _order, kind, label = min(candidates)
    return {"kind": kind, "at_game_ts": at, "label": label}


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
            # #480 PR-8a: NPC offers provisioning/expiry (session-gated only).
            self.scheduler.run_phase(
                "offers",
                lambda: run_offers_phase(session, world_id, timestamp, settings)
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

