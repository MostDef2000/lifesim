"""#472 visual memory PR-3A: reservation, render claim/finalize, staleness,
and account-deletion helpers. No routes/worker wiring in this PR (PR-3B)."""
from __future__ import annotations

import hashlib
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import case, delete, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    Character,
    Location,
    VisualObservation,
    VisualObservationRender,
    WorldClock,
    WorldCreature,
    WorldObject,
)
from app.visual.observation_snapshot import (
    CONTRACT,
    TARGET_KINDS,
    build_character_projection,
    build_creature_projection,
    build_environment_state,
    build_location_projection,
    build_object_projection,
    build_scene_state,
    canonical_json,
)

# Fixed-size process-local striped locks keyed by
# (world_id, scope_key, dedupe_key) — bounded memory, no dict growth.
_STRIPE_COUNT = 64
_STRIPE_LOCKS = tuple(threading.Lock() for _ in range(_STRIPE_COUNT))

RENDER_STATUSES = ("pending", "ready", "failed", "unavailable")
RENDER_ERROR_CODES = frozenset({
    "timeout",
    "transport_error",
    "invalid_output",
    "prompt_error",
    "storage_error",
    "too_large",
    "cancelled",
    "unknown",
})


def _now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _stripe_lock(world_id: str, scope_key: str, dedupe_key: str) -> threading.Lock:
    material = f"{world_id}\x00{scope_key}\x00{dedupe_key}".encode("utf-8")
    index = int.from_bytes(hashlib.sha256(material).digest()[:4], "big") % _STRIPE_COUNT
    return _STRIPE_LOCKS[index]


def _expunge_if_present(session: Session, obj: Any) -> None:
    try:
        if obj in session:
            session.expunge(obj)
    except Exception:  # pragma: no cover - defensive identity-map cleanup
        pass


def _load_observer(session: Session, observer: Any) -> Character:
    if isinstance(observer, str):
        row = session.get(Character, observer)
        if row is None:
            raise LookupError("observer not found")
        return row
    if isinstance(observer, Character):
        row = session.get(Character, observer.id)
        if row is None:
            raise LookupError("observer not found")
        return row
    raise ValueError("observer must be a Character or character id")


def _find_observation(
    session: Session, world_id: str, observer_id: str, dedupe_key: str
) -> VisualObservation | None:
    return (
        session.query(VisualObservation)
        .populate_existing()
        .filter_by(
            world_id=world_id,
            observer_character_id=observer_id,
            dedupe_key=dedupe_key,
        )
        .one_or_none()
    )


def _find_render(
    session: Session, world_id: str, scope_key: str, dedupe_key: str
) -> VisualObservationRender | None:
    return (
        session.query(VisualObservationRender)
        .populate_existing()
        .filter_by(
            world_id=world_id,
            scope_key=scope_key,
            dedupe_key=dedupe_key,
        )
        .one_or_none()
    )


def _validate_bundle(session: Session, bundle: Any, observer: Character) -> dict:
    if not isinstance(bundle, dict):
        raise ValueError("snapshot_bundle must be an object")
    required = (
        "world_id", "dedupe_key", "scope_key", "snapshot",
        "visible_state_hash", "target", "area", "camera",
        "captured_game_ts",
    )
    for key in required:
        if key not in bundle:
            raise ValueError(f"snapshot_bundle missing {key}")
    if bundle["world_id"] != observer.world_id:
        raise ValueError("snapshot_bundle world mismatch")
    bundle_observer = bundle.get("observer_character_id")
    if bundle_observer is not None and bundle_observer != observer.id:
        raise ValueError("snapshot_bundle observer mismatch")
    dedupe_key = bundle["dedupe_key"]
    if not isinstance(dedupe_key, str) or len(dedupe_key) != 64:
        raise ValueError("snapshot_bundle dedupe_key must be 64 chars")
    scope_key = bundle["scope_key"]
    if not isinstance(scope_key, str) or not scope_key:
        raise ValueError("snapshot_bundle scope_key is required")
    target = bundle["target"]
    if not isinstance(target, dict) or target.get("kind") not in TARGET_KINDS:
        raise ValueError("snapshot_bundle target is invalid")
    if not isinstance(bundle["snapshot"], dict):
        raise ValueError("snapshot_bundle snapshot must be an object")
    if not isinstance(bundle["area"], dict) or not isinstance(bundle["camera"], dict):
        raise ValueError("snapshot_bundle area/camera must be objects")
    if not isinstance(bundle["captured_game_ts"], int):
        raise ValueError("snapshot_bundle captured_game_ts must be an int")
    return bundle


def _initial_provenance(bundle: dict, observer: Character) -> dict:
    target = bundle["target"]
    return {
        "contract": CONTRACT,
        "observer_character_id": observer.id,
        "seed": int(bundle.get("seed", 0) or 0),
        "target": {
            "kind": target.get("kind"),
            "id": target.get("id"),
            "instance_id": target.get("instance_id"),
            "appearance_version": target.get("appearance_version"),
        },
        "parent_observation_id": bundle.get("parent_observation_id"),
    }


def _reserve_observation_impl(
    session: Session,
    snapshot_bundle: dict,
    observer: Any,
    *,
    commit: bool,
) -> tuple[VisualObservation, VisualObservationRender, bool]:
    """Shared insert-or-fetch implementation (public wrappers own commit)."""
    observer_row = _load_observer(session, observer)
    bundle = _validate_bundle(session, snapshot_bundle, observer_row)
    world_id = bundle["world_id"]
    scope_key = bundle["scope_key"]
    dedupe_key = bundle["dedupe_key"]
    access_scope = bundle.get("access_scope") or (
        "public" if scope_key.startswith("world:") else "private"
    )
    target = bundle["target"]

    lock = _stripe_lock(world_id, scope_key, dedupe_key)
    with lock:
        existing = _find_observation(
            session, world_id, observer_row.id, dedupe_key)
        if existing is not None:
            render = session.get(VisualObservationRender, existing.asset_id)
            if render is None:
                raise LookupError("render not found for existing observation")
            return existing, render, True

        now = _now_utc()
        render = _find_render(session, world_id, scope_key, dedupe_key)
        if render is None:
            candidate = VisualObservationRender(
                world_id=world_id,
                dedupe_key=dedupe_key,
                scope_key=scope_key,
                status="pending",
                snapshot=bundle["snapshot"],
                visible_state_hash=bundle["visible_state_hash"],
                provenance=_initial_provenance(bundle, observer_row),
                storage_path=None,
                content_sha256=None,
                size_bytes=None,
                claim_token=None,
                claimed_at=None,
                attempt=1,
                prompt_attempted_at=None,
                error_code=None,
                created_at=now,
                updated_at=now,
                completed_at=None,
            )
            try:
                with session.begin_nested():
                    session.add(candidate)
                    session.flush()
                render = candidate
            except IntegrityError as exc:
                _expunge_if_present(session, candidate)
                render = _find_render(session, world_id, scope_key, dedupe_key)
                if render is None:
                    raise exc

        observation = VisualObservation(
            world_id=world_id,
            observer_character_id=observer_row.id,
            dedupe_key=dedupe_key,
            target_kind=target["kind"],
            target_id=(
                None if target.get("id") is None else str(target.get("id"))),
            target_instance_id=(
                None if target.get("instance_id") is None
                else str(target.get("instance_id"))),
            appearance_version=(
                None if target.get("appearance_version") is None
                else str(target.get("appearance_version"))),
            parent_observation_id=bundle.get("parent_observation_id"),
            area=bundle["area"],
            camera=bundle["camera"],
            snapshot=bundle["snapshot"],
            visible_state_hash=bundle["visible_state_hash"],
            asset_id=render.id,
            access_scope=access_scope,
            fragment_path=None,
            captured_game_ts=bundle["captured_game_ts"],
            created_at=now,
            stale_at=None,
            stale_reason=None,
        )
        try:
            with session.begin_nested():
                session.add(observation)
                session.flush()
            created = True
        except IntegrityError as exc:
            _expunge_if_present(session, observation)
            winner = _find_observation(
                session, world_id, observer_row.id, dedupe_key)
            if winner is None:
                raise exc
            render = session.get(VisualObservationRender, winner.asset_id)
            if render is None:
                raise LookupError("render not found for existing observation")
            if commit:
                session.commit()
            return winner, render, True

        if commit:
            session.commit()
        return observation, render, not created


def reserve_observation(
    session: Session,
    snapshot_bundle: dict,
    observer: Any,
) -> tuple[VisualObservation, VisualObservationRender, bool]:
    """Transactional insert-or-fetch of the shared render + observer row.

    - The render is unique per (world_id, scope_key, dedupe_key) and can be
      shared across observers for public scopes.
    - The observation is unique per (world_id, observer_character_id,
      dedupe_key); a conflict re-reads the winning row and returns it with
      ``reused=True``.
    - In-process races are serialized by a fixed stripe lock; cross-process
      races fall back to SQLite unique-constraint conflict handling.
    """
    return _reserve_observation_impl(
        session, snapshot_bundle, observer, commit=True)


def reserve_observation_no_commit(
    session: Session,
    snapshot_bundle: dict,
    observer: Any,
) -> tuple[VisualObservation, VisualObservationRender, bool]:
    """Same insert-or-fetch without committing (caller owns the transaction).

    Used by offer completion: reservation joins the caller's outer
    transaction/savepoint so a later rollback leaves neither gameplay nor
    reservation rows.
    """
    return _reserve_observation_impl(
        session, snapshot_bundle, observer, commit=False)

def _merge_provenance(
    current: Any, patch: Any
) -> dict:
    merged = dict(current) if isinstance(current, dict) else {}
    if patch is not None:
        if not isinstance(patch, dict):
            raise ValueError("provenance_patch must be an object")
        merged.update(patch)
    return merged


def claim_render(
    session: Session,
    render_id: int,
    lease_sec: int,
) -> str | None:
    """Claim a pending render with an opaque token.

    Conditional UPDATE: only a pending row whose claim is absent or expired
    (claimed_at <= now - lease_sec) can be claimed. A previous live claim is
    never stolen. Returns the new claim token, or None if the row was not
    claimable.
    """
    if isinstance(lease_sec, bool) or not isinstance(lease_sec, int) or lease_sec <= 0:
        raise ValueError("lease_sec must be a positive integer")
    now = _now_utc()
    cutoff = now - timedelta(seconds=lease_sec)
    token = uuid.uuid4().hex
    attempt_expr = case(
        (VisualObservationRender.claim_token.isnot(None),
         VisualObservationRender.attempt + 1),
        else_=VisualObservationRender.attempt,
    )
    result = session.execute(
        update(VisualObservationRender)
        .where(
            VisualObservationRender.id == render_id,
            VisualObservationRender.status == "pending",
            or_(
                VisualObservationRender.claim_token.is_(None),
                VisualObservationRender.claimed_at.is_(None),
                VisualObservationRender.claimed_at <= cutoff,
            ),
        )
        .values(
            claim_token=token,
            claimed_at=now,
            attempt=attempt_expr,
            updated_at=now,
        )
    )
    claimed = result.rowcount == 1
    session.commit()
    return token if claimed else None


def _validate_content_sha256(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("content_sha256 must be a string")
    digest = value.strip().lower()
    if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
        raise ValueError("content_sha256 must be a 64-char hex sha256")
    return digest


def _validate_size_bytes(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("size_bytes must be a non-negative integer")
    return value


def finalize_render(
    session: Session,
    render_id: int,
    claim_token: str,
    storage_path: str,
    content_sha256: str | None,
    size_bytes: int | None,
    provenance_patch: dict | None = None,
) -> bool:
    """Mark a claimed pending render ready, fenced by claim_token CAS.

    A stale token (reclaimed worker) matches no row and is a silent False.
    Returns True only when this caller's claim won and the row is ready.
    """
    if not isinstance(claim_token, str) or not claim_token:
        raise ValueError("claim_token is required")
    if not isinstance(storage_path, str) or not storage_path.strip():
        raise ValueError("storage_path is required for a ready render")
    content_sha256 = _validate_content_sha256(content_sha256)
    size_bytes = _validate_size_bytes(size_bytes)
    if provenance_patch is not None and not isinstance(provenance_patch, dict):
        raise ValueError("provenance_patch must be an object")
    row = (
        session.query(VisualObservationRender)
        .populate_existing()
        .filter_by(id=render_id)
        .one_or_none()
    )
    if row is None or row.claim_token != claim_token or row.status != "pending":
        session.rollback()
        return False
    merged = _merge_provenance(row.provenance, provenance_patch)
    now = _now_utc()
    result = session.execute(
        update(VisualObservationRender)
        .where(
            VisualObservationRender.id == render_id,
            VisualObservationRender.status == "pending",
            VisualObservationRender.claim_token == claim_token,
        )
        .values(
            status="ready",
            storage_path=storage_path,
            content_sha256=content_sha256,
            size_bytes=size_bytes,
            provenance=merged,
            claim_token=None,
            error_code=None,
            updated_at=now,
            completed_at=now,
        )
    )
    ok = result.rowcount == 1
    session.commit()
    return ok


def _validate_error_code(error_code: Any) -> str:
    if not isinstance(error_code, str) or error_code not in RENDER_ERROR_CODES:
        raise ValueError(
            "error_code must be one of: " + ", ".join(sorted(RENDER_ERROR_CODES)))
    return error_code


def fail_render(
    session: Session,
    render_id: int,
    claim_token: str,
    error_code: str,
    provenance_patch: dict | None = None,
) -> bool:
    """Mark a claimed pending render failed (closed error_code enum),
    fenced by claim_token CAS. A stale token is a silent False."""
    if not isinstance(claim_token, str) or not claim_token:
        raise ValueError("claim_token is required")
    error_code = _validate_error_code(error_code)
    if provenance_patch is not None and not isinstance(provenance_patch, dict):
        raise ValueError("provenance_patch must be an object")
    row = (
        session.query(VisualObservationRender)
        .populate_existing()
        .filter_by(id=render_id)
        .one_or_none()
    )
    if row is None or row.claim_token != claim_token or row.status != "pending":
        session.rollback()
        return False
    merged = _merge_provenance(row.provenance, provenance_patch)
    now = _now_utc()
    result = session.execute(
        update(VisualObservationRender)
        .where(
            VisualObservationRender.id == render_id,
            VisualObservationRender.status == "pending",
            VisualObservationRender.claim_token == claim_token,
        )
        .values(
            status="failed",
            error_code=error_code,
            provenance=merged,
            claim_token=None,
            updated_at=now,
            completed_at=now,
        )
    )
    ok = result.rowcount == 1
    session.commit()
    return ok


def mark_unavailable(
    session: Session,
    render_id: int,
    error_code: str = "unknown",
    claim_token: str | None = None,
    provenance_patch: dict | None = None,
) -> bool:
    """Mark a pending render unavailable (honest non-renderable outcome).

    When claim_token is given the write is fenced on that claim; without a
    token the row must simply still be pending. Closed error_code enum.
    Returns True when the conditional update matched a row.
    """
    error_code = _validate_error_code(error_code)
    if claim_token is not None and (
        not isinstance(claim_token, str) or not claim_token
    ):
        raise ValueError("claim_token must be a non-empty string")
    if provenance_patch is not None and not isinstance(provenance_patch, dict):
        raise ValueError("provenance_patch must be an object")
    row = (
        session.query(VisualObservationRender)
        .populate_existing()
        .filter_by(id=render_id)
        .one_or_none()
    )
    if row is None or row.status != "pending":
        session.rollback()
        return False
    if claim_token is not None and row.claim_token != claim_token:
        session.rollback()
        return False
    merged = _merge_provenance(row.provenance, provenance_patch)
    now = _now_utc()
    conditions = [
        VisualObservationRender.id == render_id,
        VisualObservationRender.status == "pending",
    ]
    if claim_token is not None:
        conditions.append(VisualObservationRender.claim_token == claim_token)
    result = session.execute(
        update(VisualObservationRender)
        .where(*conditions)
        .values(
            status="unavailable",
            error_code=error_code,
            provenance=merged,
            claim_token=None,
            updated_at=now,
            completed_at=now,
        )
    )
    ok = result.rowcount == 1
    session.commit()
    return ok


# ---------------------------------------------------------------- staleness

def _as_int_id(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _clock_timestamp(session: Session, world_id: str) -> int:
    clock = session.get(WorldClock, world_id)
    return int(clock.game_timestamp) if clock is not None else 0


def _find_stale_reason(
    session: Session, obs: VisualObservation, seen: set[int]
) -> str | None:
    """Staleness precedence table (first match wins):

    1. target_missing   — target entity deleted / dead / missing;
    2. observer_moved   — observer gone or no longer at the stored location;
    3. target_moved     — target left the stored location or changed
                          ownership/accessibility;
    4. appearance_changed — target visible state / appearance version differs;
    5. historical_parent — parent lineage observation is missing or stale;
    6. scene_changed    — lighting, weather or co-located scene changed.
    """
    if obs.id in seen:
        return None
    seen = set(seen)
    seen.add(obs.id)

    snapshot = obs.snapshot if isinstance(obs.snapshot, dict) else {}
    environment = (
        snapshot.get("environment")
        if isinstance(snapshot.get("environment"), dict) else {}
    )
    stored_location = (
        environment.get("location")
        if isinstance(environment.get("location"), dict) else {}
    )
    stored_location_id = _as_int_id(stored_location.get("id"))
    target = (
        snapshot.get("target")
        if isinstance(snapshot.get("target"), dict) else {}
    )
    kind = obs.target_kind
    observer = session.get(Character, obs.observer_character_id)
    _vis = snapshot.get("visibility") if isinstance(
        snapshot.get("visibility"), dict) else {}
    tier = _vis.get("tier")
    distant_tier = tier in ("exterior", "background")

    # 1. target_missing
    obj_row = None
    char_row = None
    loc_row = None
    creature_row = None
    if kind == "world_object":
        obj_id = _as_int_id(obs.target_id)
        obj_row = session.get(WorldObject, obj_id) if obj_id is not None else None
        if obj_row is None or obj_row.world_id != obs.world_id:
            return "target_missing"
    elif kind == "character":
        char_row = session.get(Character, obs.target_id) if obs.target_id else None
        if (
            char_row is None
            or char_row.world_id != obs.world_id
            or not char_row.alive
        ):
            return "target_missing"
    elif kind == "location":
        loc_id = _as_int_id(obs.target_id)
        loc_row = session.get(Location, loc_id) if loc_id is not None else None
        if loc_row is None or loc_row.world_id != obs.world_id:
            return "target_missing"
    elif kind == "creature":
        creature_row = (
            session.get(WorldCreature, obs.target_id) if obs.target_id else None
        )
        if (
            creature_row is None
            or creature_row.world_id != obs.world_id
            or creature_row.location_id is None
            or creature_row.state == "boat_away"
        ):
            return "target_missing"

    # 2. observer_moved (distant tiers are framed from elsewhere by design)
    if observer is None or observer.world_id != obs.world_id:
        return "observer_moved"
    if (
        not distant_tier
        and stored_location_id is not None
        and int(observer.location_id) != stored_location_id
    ):
        return "observer_moved"

    # 3. target_moved
    if kind == "world_object":
        if (
            stored_location_id is not None
            and obj_row.location_id != stored_location_id
        ):
            return "target_moved"
        current_projection = build_object_projection(obj_row, observer)
        if current_projection.get("ownership") != target.get("ownership"):
            return "target_moved"
        if current_projection.get("ownership") == "foreign":
            return "target_moved"
    elif kind == "character":
        if (
            stored_location_id is not None
            and char_row.location_id != stored_location_id
        ):
            return "target_moved"
    elif kind == "creature":
        if (
            stored_location_id is not None
            and creature_row.location_id != stored_location_id
        ):
            return "target_moved"

    # 4. appearance_changed
    if kind == "world_object":
        current_projection = build_object_projection(obj_row, observer)
        current_cmp = dict(current_projection)
        expected_cmp = dict(target)
        # The request may address a sub-instance of the object; instance
        # identity is already checked via target_moved/ownership above.
        current_cmp.pop("instance_id", None)
        expected_cmp.pop("instance_id", None)
        if canonical_json(current_cmp) != canonical_json(expected_cmp):
            return "appearance_changed"
    elif kind == "character":
        current_projection, fingerprint, _canonical = build_character_projection(
            session, observer, char_row)
        if obs.appearance_version and str(obs.appearance_version) != fingerprint:
            return "appearance_changed"
        current_cmp = dict(current_projection)
        expected_cmp = dict(target)
        current_cmp.pop("instance_id", None)
        expected_cmp.pop("instance_id", None)
        if canonical_json(current_cmp) != canonical_json(expected_cmp):
            return "appearance_changed"
    elif kind == "location" and target.get("kind") == "location":
        current_projection = build_location_projection(loc_row)
        expected = {
            "id": target.get("id"),
            "type": target.get("type"),
            "name": target.get("name"),
        }
        if canonical_json(current_projection) != canonical_json(expected):
            return "appearance_changed"
    elif kind == "creature":
        current_projection = build_creature_projection(
            creature_row, target.get("surface_part"))
        for field in ("name", "creature_kind", "state"):
            if current_projection.get(field) != target.get(field):
                return "appearance_changed"

    # 5. historical_parent
    if obs.parent_observation_id is not None:
        parent = session.get(VisualObservation, obs.parent_observation_id)
        if parent is None or parent.stale_at is not None:
            return "historical_parent"
        if parent.id not in seen:
            parent_reason = _find_stale_reason(session, parent, seen)
            if parent_reason is not None:
                return "historical_parent"

    # 6. scene_changed
    if stored_location_id is None:
        return "scene_changed"
    current_location = session.get(Location, stored_location_id)
    if current_location is None:
        return "scene_changed"
    game_ts = _clock_timestamp(session, obs.world_id)
    current_environment = build_environment_state(
        session, observer, current_location, game_ts)
    current_scene = build_scene_state(session, observer, current_location)
    if canonical_json(current_environment) != canonical_json(environment):
        return "scene_changed"
    if distant_tier:
        return None  # exterior/background snapshots carry no scene by design
    if canonical_json(current_scene) != canonical_json(
        snapshot.get("scene") or {}
    ):
        return "scene_changed"
    return None


def compute_staleness(
    session: Session, observation: VisualObservation
) -> tuple[bool, str | None, datetime | None]:
    """Return (is_current, stale_reason, stale_at).

    Staleness is sticky: the first transition persists stale_at + stale_reason
    on the row and later calls return the stored values unchanged.
    """
    if observation is None:
        raise ValueError("observation is required")
    if observation.stale_at is not None:
        return False, observation.stale_reason, observation.stale_at
    reason = _find_stale_reason(session, observation, set())
    if reason is None:
        return True, None, None
    stale_at = _now_utc()
    observation.stale_at = stale_at
    observation.stale_reason = reason
    session.commit()
    return False, reason, stale_at


# ---------------------------------------------------------------- deletion

def _observation_depth(
    row: VisualObservation, all_rows: dict[int, VisualObservation]
) -> int:
    depth = 0
    cur = row
    seen = {row.id}
    while cur.parent_observation_id is not None:
        parent = all_rows.get(cur.parent_observation_id)
        if parent is None or parent.id in seen:
            break
        seen.add(parent.id)
        depth += 1
        cur = parent
    return depth


def delete_observer_observations(
    session: Session, character_id: str
) -> list[str]:
    """Delete one observer's observations (plus dependent descendants),
    child-first, then delete renders left with zero observations.

    Does NOT commit: the caller commits and unlinks the returned relative
    file paths (fragment files + orphaned render files) afterwards.
    """
    rows = (
        session.query(VisualObservation)
        .filter(VisualObservation.observer_character_id == character_id)
        .all()
    )
    ids = {row.id for row in rows}
    if not ids:
        return []

    # Include descendants whose parent chain contains any doomed observation.
    changed = True
    while changed:
        changed = False
        children = (
            session.query(VisualObservation.id)
            .filter(VisualObservation.parent_observation_id.in_(ids))
            .all()
        )
        for (child_id,) in children:
            if child_id not in ids:
                ids.add(child_id)
                changed = True

    all_rows = {
        row.id: row
        for row in session.query(VisualObservation)
        .filter(VisualObservation.id.in_(ids))
        .all()
    }
    ordered = sorted(
        all_rows.values(),
        key=lambda row: (
            -_observation_depth(row, all_rows),
            -row.id,
        ),
    )
    paths: list[str] = []
    for row in sorted(all_rows.values(), key=lambda r: r.id):
        if row.fragment_path and row.fragment_path not in paths:
            paths.append(row.fragment_path)
    render_ids = sorted({row.asset_id for row in all_rows.values()})

    for row in ordered:
        session.execute(
            delete(VisualObservation).where(VisualObservation.id == row.id))
        _expunge_if_present(session, row)
    session.flush()

    for render_id in render_ids:
        remaining = (
            session.query(VisualObservation.id)
            .filter(VisualObservation.asset_id == render_id)
            .first()
        )
        if remaining is not None:
            continue
        render = session.get(VisualObservationRender, render_id)
        if render is None:
            continue
        if render.storage_path and render.storage_path not in paths:
            paths.append(render.storage_path)
        session.execute(
            delete(VisualObservationRender)
            .where(VisualObservationRender.id == render_id))
        _expunge_if_present(session, render)
    session.flush()
    return paths
