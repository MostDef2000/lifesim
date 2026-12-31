"""#472 visual memory PR-3A: deterministic observation snapshot + hashing.

Server-side only: every field is derived from committed world state (plus the
observer's explicit target/area/camera input). Visibility rules:

- ``location``: the observer's current location only;
- ``world_object``: same world AND (unowned and at the observer's location OR
  owned by the observer);
- ``character``: same world, alive, co-located; the observer's own character
  is allowed; foreign players' canonical portrait references are excluded;
- ``region``: only from an authorized parent observation/source (the service
  layer owns authorization in PR-3B; the snapshot accepts the parent lineage).

Unknown/inaccessible targets raise ``LookupError`` (routes map to 404 in
PR-3B). Malformed geometry/camera/input raises ``ValueError`` (422).

Privacy/scope contract: ``scope_key`` is ``world:<id>`` only when every input
is public (no clarification, no player-specific inventory/appearance, no
private/unknown source, public parent lineage). Otherwise it is
``character:<observer_id>``. Parent privacy is inherited and can never
become weaker.

NEVER included in the snapshot or hashes: raw ``object_metadata`` JSON,
character traits, memories, private messages, hidden inventory, request ids,
absolute timestamps (only the descriptor lighting bucket), queue/generation
timestamps, seeds or model settings.
"""
from __future__ import annotations

import hashlib
import json
import math
import unicodedata
from typing import Any

from sqlalchemy.orm import Session

from app.db.models import (
    Character,
    CharacterAppearance,
    Location,
    VisualAsset,
    WeatherState,
    WorldClock,
    WorldCreature,
    WorldObject,
)
from app.simulation.weather import describe_weather
from app.social.clothing import worn_items
from app.visual.descriptor import decode_stored_appearance

CONTRACT = "visual-memory-v1"
SEED_PREFIX = "visual-memory-seed-v1:"

TARGET_KINDS = ("world_object", "character", "location", "region", "creature")
CAMERA_VIEWS = ("scene", "detail", "macro", "inventory")
AREA_KINDS = ("full", "point", "rect")

# #491 lens<->3D visibility tiers. The server validates envelope + frustum +
# reach + co-location + tier, never ray-cast occlusion (no server 3D
# geometry); the client crop is the exact pixels. Honest limit documented.
TIER_NEAR = "near"
TIER_EXTERIOR = "exterior"
TIER_BACKGROUND = "background"
TIER_LEGACY = "legacy"
SURFACE_KINDS = (
    "terrain", "water", "deck", "piling", "structure",
    "object_part", "creature_part", "sky",
)
BACKGROUND_SURFACE_KINDS = ("sky", "water", "terrain")
ALLOWED_SURFACE_PARTS = frozenset({
    "terrain", "water", "sky", "deck", "piling", "house", "roof", "cluster",
    "paw_key", "paw", "head", "ear", "body", "tail",
})
REACH_LOCAL = 12.0
ENTITY_ENV = 8.0
DISTANT_ENV = 80.0
PIER_ENV = 12.0


class VisibilityRefusal(LookupError):
    """Generic visibility refusal with a closed reason code (D3).

    MINOR-4: one generic message shape for every refusal — the reason
    code is the only distinction; internal detail strings never echo."""

    def __init__(self, reason: str, message: str = ""):
        self.reason = reason
        super().__init__(f"{reason}: unavailable")

MAX_COORD = 10000
QUANTUM = 10
POINT_CROP = 2000  # 20% of MAX_COORD
MAX_CLARIFICATION_CHARS = 200

_OUTFIT_MODES = ("auto", "casual", "formal", "nude")


# ---------------------------------------------------------------- canonical JSON

def normalize_text(value: str | None) -> str | None:
    """NFC-normalize a text field (None passes through)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("text value must be a string")
    return unicodedata.normalize("NFC", value)


def _nfc_deep(value: Any) -> Any:
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, dict):
        return {
            (unicodedata.normalize("NFC", key) if isinstance(key, str) else key):
            _nfc_deep(val)
            for key, val in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_nfc_deep(item) for item in value]
    return value


def canonical_json(value: Any) -> str:
    """Canonical UTF-8 JSON: sorted keys, compact separators, NFC strings.

    Unordered collections must be sorted by their caller (see build_scene_state
    and reference_versions): lists keep their order in JSON.
    """
    normalized = _nfc_deep(value)
    return json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_clarification(value: Any) -> str | None:
    """Trim, NFC-normalize, collapse whitespace, max 200 chars."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("clarification must be a string")
    text = unicodedata.normalize("NFC", value)
    text = " ".join(text.split())
    if len(text) > MAX_CLARIFICATION_CHARS:
        raise ValueError(
            f"clarification must be at most {MAX_CLARIFICATION_CHARS} chars")
    return text or None


# ---------------------------------------------------------------- normalization

def _as_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _quantize(value: float) -> int:
    """Nearest 10 units (half up), integer."""
    return int(math.floor(value / QUANTUM + 0.5)) * QUANTUM


def _clamp_quantize(value: float) -> int:
    return max(0, min(MAX_COORD, _quantize(value)))


def normalize_area(area: Any) -> dict:
    """Integer [0,10000] coords quantized to 10 units; kinds full|point|rect.

    - full  -> the whole frame;
    - point -> 20% crop centered on the quantized point, clamped in frame;
    - rect  -> explicit rectangle; non-positive / out-of-frame rects raise
      ValueError. Positive dimensions never collapse to zero under
      quantization (minimum 10).
    """
    if area is None:
        area = {"kind": "full"}
    if not isinstance(area, dict):
        raise ValueError("area must be an object")
    kind = area.get("kind", "full")
    if kind not in AREA_KINDS:
        raise ValueError(f"area kind must be one of {AREA_KINDS}")
    if kind == "full":
        return {
            "kind": "full",
            "x": 0, "y": 0, "w": MAX_COORD, "h": MAX_COORD,
        }
    if kind == "point":
        x = _as_number(area.get("x"), "area.x")
        y = _as_number(area.get("y"), "area.y")
        if not (0 <= x <= MAX_COORD and 0 <= y <= MAX_COORD):
            raise ValueError("point coordinates must be within [0, 10000]")
        qx = _clamp_quantize(x)
        qy = _clamp_quantize(y)
        cx = min(max(qx - POINT_CROP // 2, 0), MAX_COORD - POINT_CROP)
        cy = min(max(qy - POINT_CROP // 2, 0), MAX_COORD - POINT_CROP)
        return {
            "kind": "point",
            "x": qx, "y": qy, "w": POINT_CROP, "h": POINT_CROP,
            "crop": {"x": cx, "y": cy, "w": POINT_CROP, "h": POINT_CROP},
        }
    # rect
    x = _as_number(area.get("x"), "area.x")
    y = _as_number(area.get("y"), "area.y")
    w = _as_number(area.get("w"), "area.w")
    h = _as_number(area.get("h"), "area.h")
    if x < 0 or y < 0 or w <= 0 or h <= 0:
        raise ValueError("rect needs x,y >= 0 and w,h > 0")
    if x > MAX_COORD or y > MAX_COORD:
        raise ValueError("rect origin must be within [0, 10000]")
    if x + w > MAX_COORD or y + h > MAX_COORD:
        raise ValueError("rect must stay within [0, 10000]")
    qx = _clamp_quantize(x)
    qy = _clamp_quantize(y)
    qw = min(MAX_COORD, max(QUANTUM, _quantize(w)))
    qh = min(MAX_COORD, max(QUANTUM, _quantize(h)))
    if qx + qw > MAX_COORD:
        qx = max(0, MAX_COORD - qw)
    if qy + qh > MAX_COORD:
        qy = max(0, MAX_COORD - qh)
    return {"kind": "rect", "x": qx, "y": qy, "w": qw, "h": qh}


def _nearest(value: float, step: int) -> int:
    return int(math.floor(value / step + 0.5)) * step


def normalize_camera(camera: Any) -> dict:
    """view scene|detail|macro|inventory; yaw mod360 nearest15;
    pitch clamped [-90,90] nearest15; zoom integer clamped 1..8."""
    if camera is None:
        camera = {}
    if not isinstance(camera, dict):
        raise ValueError("camera must be an object")
    view = camera.get("view", "scene")
    if not isinstance(view, str) or view not in CAMERA_VIEWS:
        raise ValueError(f"camera view must be one of {CAMERA_VIEWS}")
    yaw = _as_number(camera.get("yaw", 0), "camera.yaw")
    yaw_bucket = _nearest(yaw % 360.0, 15) % 360
    pitch = max(-90.0, min(90.0, _as_number(
        camera.get("pitch", 0), "camera.pitch")))
    pitch_bucket = max(-90, min(90, _nearest(pitch, 15)))
    zoom_raw = _as_number(camera.get("zoom", 1), "camera.zoom")
    zoom_bucket = max(1, min(8, int(math.floor(zoom_raw + 0.5))))
    return {
        "view": view,
        "yaw": int(yaw_bucket),
        "pitch": int(pitch_bucket),
        "zoom": int(zoom_bucket),
    }


def _normalize_sha256_opt(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    digest = value.strip().lower()
    if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
        raise ValueError(f"{name} must be a 64-char hex sha256")
    return digest


def _normalize_explicit_refs(value: Any) -> list:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError("reference_versions must be a list")
    out: list = []
    for item in value:
        if not isinstance(item, (dict, list, str, int)):
            raise ValueError("reference_versions entries must be JSON-like")
        normalized = _nfc_deep(item)
        canonical_json(normalized)  # validates serializability finiteness
        out.append(normalized)
    return out


def _sorted_unique_refs(refs: list) -> list:
    by_key = {canonical_json(ref): ref for ref in refs}
    return [by_key[key] for key in sorted(by_key)]


def seed_from_dedupe(dedupe_key: str) -> int:
    """Deterministic 63-bit seed from the dedupe key."""
    digest = hashlib.sha256(
        (SEED_PREFIX + dedupe_key).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") & (2**63 - 1)


# ---------------------------------------------------------------- world state

def lighting_bucket(game_ts: int) -> str:
    """Lighting bucket — same buckets as the existing descriptor time buckets
    (descriptor.py _time_of_day: morning 5-12, afternoon 12-18, evening
    18-22, night otherwise). Kept local to avoid importing a private helper."""
    hour = (int(game_ts) % 1440) // 60
    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 18:
        return "afternoon"
    if 18 <= hour < 22:
        return "evening"
    return "night"


def weather_bucket(session: Session, world_id: str, game_ts: int) -> str:
    day = int(game_ts) // 1440
    row = (
        session.query(WeatherState)
        .filter_by(world_id=world_id, day=day)
        .first()
    )
    if row is None:
        return "clear"
    return unicodedata.normalize("NFC", describe_weather(row).strip())


def build_location_projection(location: Location) -> dict:
    return {
        "id": int(location.id),
        "type": normalize_text(location.type),
        "name": normalize_text(location.name),
    }


# ---------------------------------------------------------------- #491 anchors
# Server anchor table mirroring client terrain.js/layout.js exactly:
# locationToTerrain (x/y percent -> MAP_BOUNDS), TYPE_OFFSETS, pier shore
# projection via eastShoreX over the same heightfield H. Parity is pinned by
# tests/m492 (node layoutPosition vs location_anchor, tol 0.01).
_MAP_MIN_X, _MAP_MAX_X = -40.0, 10.0
_MAP_MIN_Z, _MAP_MAX_Z = -24.0, 24.0
_TYPE_OFFSETS = {
    "island": (0.0, 0.0), "settlement": (0.0, 0.0), "shop": (-1.6, 1.1),
    "workshop": (1.5, -1.3), "kitchen": (1.2, 1.4), "storage": (-1.9, -1.0),
    "well": (0.8, -1.7), "house": (0.0, 0.0),
}


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _terrain_h(x: float, z: float) -> float:
    rad = (
        0.112 * math.exp(-((z - 2) ** 2) / 41) * _clamp((x + 1) / 7, 0, 1)
        + math.hypot((x + 33) / 47, z / 53)
        + 0.037 * math.sin(z * 0.29)
        + 0.026 * math.sin(x * 0.37 + z * 0.13)
        + 0.014 * math.cos(x + z * 0.5)
    )
    e = 1 - rad
    return min(
        0.84 + max(0, -x - 21) * 0.017 * (5 + math.sin(x * 0.15) * 3 + math.cos(z * 0.34))
        + max(0, abs(z) - 22) * 0.16,
        e * 13 + 0.17,
    )


def _east_shore_x(x: float, z: float) -> float:
    east_limit = -33 + 118 / 2
    step = 0.25
    while x > _MAP_MIN_X and _terrain_h(x, z) < 0.2:
        x = max(_MAP_MIN_X, x - step)
    while x < east_limit and _terrain_h(x + step, z) >= 0.2:
        x += step
    water = x + step
    for _ in range(6):
        mid = (x + water) / 2
        if _terrain_h(mid, z) >= 0.2:
            x = mid
        else:
            water = mid
    return x


def location_anchor(location: Location) -> tuple[float, float] | None:
    """Island-plane anchor (x, z) for a server location, or None without coords."""
    if location is None or location.x is None or location.y is None:
        return None
    try:
        px = _clamp(float(location.x), 0, 100) / 100
        py = _clamp(float(location.y), 0, 100) / 100
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(px) and math.isfinite(py)):
        return None
    base_x = _MAP_MIN_X + px * (_MAP_MAX_X - _MAP_MIN_X)
    base_z = _MAP_MIN_Z + py * (_MAP_MAX_Z - _MAP_MIN_Z)
    dx, dz = _TYPE_OFFSETS.get(str(location.type), (0.0, 0.0))
    z = _clamp(base_z + dz, _MAP_MIN_Z, _MAP_MAX_Z)
    x = _clamp(base_x + dx, _MAP_MIN_X, _MAP_MAX_X)
    if location.type == "pier":
        x = _clamp(_east_shore_x(x, z) - 0.3, _MAP_MIN_X, _MAP_MAX_X)
    return (x, z)


def build_creature_projection(creature: WorldCreature, surface_part=None) -> dict:
    return {
        "kind": "creature",
        "id": creature.id,
        "name": normalize_text(creature.name),
        "creature_kind": normalize_text(creature.kind),
        "role": "exila" if creature.kind == "exila" else normalize_text(creature.kind),
        "state": normalize_text(creature.state),
        "surface_part": normalize_text(surface_part) if surface_part else None,
        "instance_id": None,
        "appearance_version": None,
    }


def build_environment_state(
    session: Session,
    observer: Character,
    location: Location,
    game_ts: int,
) -> dict:
    return {
        "location": build_location_projection(location),
        "lighting": lighting_bucket(game_ts),
        "weather": weather_bucket(session, observer.world_id, game_ts),
    }


def _metadata_visual_flags(obj: WorldObject) -> dict:
    """Whitelisted visual flags (worn/slot) — never the raw object_metadata."""
    flags: dict = {}
    raw = obj.object_metadata
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict):
        if "worn" in parsed:
            flags["worn"] = bool(parsed.get("worn"))
        if isinstance(parsed.get("slot"), str):
            flags["slot"] = normalize_text(parsed.get("slot"))
    return flags


def _object_instance_id(obj: WorldObject) -> str:
    token = getattr(obj, "visual_instance_id", None)
    if token:
        return str(token)
    # Legacy row before heal: deterministic fallback (heal backfills uuid4).
    return f"legacy-world-object-{obj.id}"


def build_object_projection(obj: WorldObject, observer: Character) -> dict:
    """Normalized visible object projection.

    ``ownership`` is relative to the observer: ``observer`` (owned by the
    observer), ``public`` (unowned), or ``foreign`` (owned by someone else /
    an organization — never accessible as a target, excluded from scenes)."""
    if obj.owner_character_id == observer.id:
        ownership = "observer"
    elif obj.owner_character_id is None and obj.owner_organization_id is None:
        ownership = "public"
    else:
        ownership = "foreign"
    return {
        "kind": "world_object",
        "id": int(obj.id),
        "instance_id": _object_instance_id(obj),
        "appearance_version": str(obj.appearance_version or 1),
        "type": normalize_text(obj.object_type),
        "subtype": normalize_text(obj.subtype) if obj.subtype is not None else None,
        "condition": int(obj.condition),
        "quantity": int(obj.quantity),
        "ownership": ownership,
        "visual": _metadata_visual_flags(obj),
    }


def _effective_outfit_mode(character: Character) -> str:
    mode = (getattr(character, "outfit", None) or "auto").strip().lower()
    if mode not in _OUTFIT_MODES:
        return "auto"
    return mode


def _character_visual_presentation(
    session: Session, character_id: str
) -> tuple[dict | None, str | None]:
    row = session.get(CharacterAppearance, character_id)
    if row is None or not isinstance(row.appearance, dict) or not row.appearance:
        return None, None
    anatomy, presentation = decode_stored_appearance(row.appearance)
    custom = presentation.get("custom_clothing")
    custom_text = (
        custom.strip() if isinstance(custom, str) and custom.strip() else None
    )
    return (
        _nfc_deep(anatomy) if anatomy else None,
        normalize_text(custom_text) if custom_text else None,
    )


def _worn_projection(
    session: Session, world_id: str, character_id: str
) -> list[dict]:
    entries = []
    for item in worn_items(session, world_id, character_id):
        flags = _metadata_visual_flags(item)
        entries.append({
            "instance_id": _object_instance_id(item),
            "type": normalize_text(item.object_type),
            "subtype": normalize_text(item.subtype) if item.subtype is not None else None,
            "slot": flags.get("slot"),
            "condition": int(item.condition),
            "quantity": int(item.quantity),
        })
    entries.sort(key=lambda e: (
        str(e.get("instance_id") or ""),
        str(e.get("type") or ""),
        str(e.get("slot") or ""),
    ))
    return entries


def permitted_canonical_asset(
    session: Session, observer: Character, character: Character
) -> VisualAsset | None:
    """Canonical portrait allowed as reference for this observer.

    Privacy rule (#219 mirrored): canonical refs are permitted for NPCs
    (user_id IS NULL) and the observer's own character; a foreign player's
    canonical reference is never permitted."""
    if character.user_id is not None and character.id != observer.id:
        return None
    return (
        session.query(VisualAsset)
        .filter_by(
            world_id=observer.world_id,
            asset_type="portrait",
            character_id=character.id,
            canonical=True,
        )
        .order_by(VisualAsset.id.asc())
        .first()
    )


def build_character_projection(
    session: Session,
    observer: Character,
    character: Character,
) -> tuple[dict, str, VisualAsset | None]:
    """Normalized visible character projection + appearance fingerprint.

    The fingerprint is a deterministic hash of the confirmed visual
    presentation (looks, structured appearance fields, custom clothing,
    effective outfit mode), worn items, and permitted canonical asset id.
    Traits, memories, biography and private fields are never read.
    """
    anatomy, custom_clothing = _character_visual_presentation(
        session, character.id)
    worn = _worn_projection(session, observer.world_id, character.id)
    canonical = permitted_canonical_asset(session, observer, character)
    canonical_id = int(canonical.id) if canonical is not None else None
    projection = {
        "kind": "character",
        "id": character.id,
        "name": normalize_text(
            f"{character.first_name} {character.last_name}".strip()),
        "sex": normalize_text(character.sex) if character.sex is not None else None,
        "age": int(character.age) if character.age is not None else None,
        "looks": (
            normalize_text(character.looks.strip())
            if isinstance(character.looks, str) and character.looks.strip()
            else None
        ),
        "appearance": anatomy,
        "custom_clothing": custom_clothing,
        "outfit": _effective_outfit_mode(character),
        "worn": worn,
        "alive": bool(character.alive),
        "canonical_asset_id": canonical_id,
        "instance_id": None,
    }
    fingerprint_material = {
        "id": projection["id"],
        "name": projection["name"],
        "sex": projection["sex"],
        "age": projection["age"],
        "looks": projection["looks"],
        "appearance": projection["appearance"],
        "custom_clothing": projection["custom_clothing"],
        "outfit": projection["outfit"],
        "worn": projection["worn"],
        "canonical_asset_id": projection["canonical_asset_id"],
    }
    fingerprint = _sha256_hex(canonical_json(fingerprint_material))
    projection["appearance_version"] = fingerprint
    return projection, fingerprint, canonical


def build_scene_state(
    session: Session, observer: Character, location: Location
) -> dict:
    """Co-located visible scene, deterministic order by stable identity.

    Observers never appear in their own scene (first-person frame). Foreign
    player characters are visible in public appearance only (their canonical
    reference is excluded by permitted_canonical_asset); owned world objects
    are excluded from the public object list (hidden inventory never leaks).
    """
    characters_rows = (
        session.query(Character)
        .filter(
            Character.world_id == observer.world_id,
            Character.location_id == location.id,
            Character.alive.is_(True),
            Character.id != observer.id,
        )
        .order_by(Character.id.asc())
        .all()
    )
    characters = []
    for c in characters_rows:
        projection, _fingerprint, _canonical = build_character_projection(
            session, observer, c)
        characters.append(projection)
    characters.sort(key=lambda e: str(e.get("id")))

    object_rows = (
        session.query(WorldObject)
        .filter(
            WorldObject.world_id == observer.world_id,
            WorldObject.location_id == location.id,
            WorldObject.owner_character_id.is_(None),
            WorldObject.owner_organization_id.is_(None),
        )
        .order_by(WorldObject.id.asc())
        .all()
    )
    objects = [build_object_projection(obj, observer) for obj in object_rows]
    objects.sort(key=lambda e: (
        str(e.get("instance_id") or ""), int(e.get("id") or 0)))
    return {"characters": characters, "objects": objects}


# ---------------------------------------------------------------- parent lineage

def _parent_context(parent_observation: Any, observer: Character) -> dict | None:
    if parent_observation is None:
        return None
    if isinstance(parent_observation, dict):
        if "snapshot" in parent_observation:
            snapshot = parent_observation.get("snapshot")
            if not isinstance(snapshot, dict):
                raise ValueError("parent snapshot must be an object")
            world_id = parent_observation.get("world_id") or snapshot.get("world_id")
            access = parent_observation.get("access_scope")
            scope = parent_observation.get("scope_key")
            dedupe = parent_observation.get("dedupe_key")
            visible_hash = parent_observation.get("visible_state_hash")
            parent_id = parent_observation.get(
                "observation_id", parent_observation.get("id"))
            captured = parent_observation.get("captured_game_ts")
            target_meta = parent_observation.get("target")
            parent_observer_id = parent_observation.get("observer_character_id")
            if parent_observer_id is None and isinstance(snapshot, dict):
                parent_observer_id = snapshot.get("observer_character_id")
        else:
            snapshot = parent_observation
            world_id = snapshot.get("world_id")
            access = snapshot.get("access_scope")
            scope = snapshot.get("scope_key")
            dedupe = None
            visible_hash = None
            parent_id = None
            captured = None
            target_meta = snapshot.get("target")
            parent_observer_id = snapshot.get("observer_character_id")
    else:
        snapshot = getattr(parent_observation, "snapshot", None)
        if not isinstance(snapshot, dict):
            raise ValueError("parent observation snapshot must be an object")
        world_id = getattr(parent_observation, "world_id", None) or snapshot.get("world_id")
        access = getattr(parent_observation, "access_scope", None)
        scope = None
        dedupe = getattr(parent_observation, "dedupe_key", None)
        visible_hash = getattr(parent_observation, "visible_state_hash", None)
        parent_id = getattr(parent_observation, "id", None)
        captured = getattr(parent_observation, "captured_game_ts", None)
        parent_observer_id = getattr(
            parent_observation, "observer_character_id", None)
        target_meta = {
            "kind": getattr(parent_observation, "target_kind", None),
            "id": getattr(parent_observation, "target_id", None),
            "instance_id": getattr(parent_observation, "target_instance_id", None),
            "appearance_version": getattr(
                parent_observation, "appearance_version", None),
        }
    if not world_id or world_id != observer.world_id:
        raise LookupError("parent observation is not in the observer world")
    # PR-3 review fix: parent lineage is observer-private. Service layer
    # enforces ownership (fail-closed when the parent observer id is absent);
    # routes must not be the only guard.
    if parent_observer_id != observer.id:
        raise LookupError("parent observation is not owned by the observer")
    # Privacy is fail-closed: only explicit public + world scope inherits
    # public. Anything unknown stays private (never weaker).
    is_public = (
        access == "public"
        and (scope is None or scope == f"world:{world_id}")
    )
    if visible_hash is None:
        visible_hash = _sha256_hex(canonical_json(snapshot))
    if not isinstance(target_meta, dict) and isinstance(
        snapshot.get("target"), dict
    ):
        target_meta = snapshot["target"]
    if isinstance(target_meta, dict):
        target_meta = {
            "kind": target_meta.get("kind"),
            "id": target_meta.get("id"),
            "instance_id": target_meta.get("instance_id"),
            "appearance_version": target_meta.get("appearance_version"),
        }
    else:
        target_meta = None
    if not isinstance(scope, str):
        scope = (
            f"world:{world_id}" if is_public
            else f"character:{observer.id}"
        )
    return {
        "snapshot": snapshot,
        "world_id": world_id,
        "is_public": is_public,
        "scope_key": scope,
        "parent_observation_id": parent_id,
        "dedupe_key": dedupe,
        "visible_state_hash": visible_hash,
        "captured_game_ts": captured,
        "target_meta": target_meta,
    }


def _find_parent_target(
    parent_snapshot: dict, kind: str, target_id: str | None
) -> dict | None:
    if target_id is None:
        return None
    snap_target = parent_snapshot.get("target")
    if (
        isinstance(snap_target, dict)
        and snap_target.get("kind") == kind
        and str(snap_target.get("id")) == target_id
    ):
        return dict(snap_target)
    if kind == "location":
        env_loc = (parent_snapshot.get("environment") or {}).get("location")
        if isinstance(env_loc, dict) and str(env_loc.get("id")) == target_id:
            entry = dict(env_loc)
            entry["kind"] = "location"
            return entry
    if kind == "character":
        for entry in (parent_snapshot.get("scene") or {}).get("characters", []):
            if isinstance(entry, dict) and str(entry.get("id")) == target_id:
                return dict(entry)
    if kind == "world_object":
        for entry in (parent_snapshot.get("scene") or {}).get("objects", []):
            if isinstance(entry, dict) and str(entry.get("id")) == target_id:
                return dict(entry)
    return None


# ---------------------------------------------------------------- target helpers

def _resolve_observer(session: Session, observer: Any) -> Character:
    if isinstance(observer, Character):
        if session.get(Character, observer.id) is None:
            raise LookupError("observer not found")
        return observer
    if isinstance(observer, str):
        row = session.get(Character, observer)
        if row is None:
            raise LookupError("observer not found")
        return row
    raise ValueError("observer must be a Character or character id")


def _require_character_id(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        raise ValueError("character target id is required")
    if not isinstance(value, (str, int)):
        raise ValueError("character target id must be a string")
    text = str(value).strip()
    if not text:
        raise ValueError("character target id is required")
    return text


def _require_int_id(value: Any, name: str) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} is required")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    raise ValueError(f"{name} must be an integer id")


def _optional_instance_id(target_spec: dict) -> str | None:
    value = target_spec.get("instance_id")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("target instance_id must be a string")
    text = str(value).strip()
    return text or None


def _scene_canonical_refs(scene: dict) -> list[dict]:
    refs = []
    for entry in scene.get("characters", []):
        if not isinstance(entry, dict):
            continue
        asset_id = entry.get("canonical_asset_id")
        if asset_id is not None:
            refs.append({
                "character_id": entry.get("id"),
                "asset_id": int(asset_id),
            })
    return refs


def _metadata_dict(obj: WorldObject) -> dict:
    try:
        parsed = json.loads(obj.object_metadata or "{}")
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _frustum_contains(camera3d: dict, viewport: dict, point: tuple) -> bool:
    pos = camera3d["position"]
    tgt = camera3d["target"]
    fov = camera3d.get("fov")
    if fov is None:
        fov = 42.0
    fx, fy, fz = tgt[0] - pos[0], tgt[1] - pos[1], tgt[2] - pos[2]
    px, py, pz = point[0] - pos[0], point[1] - pos[1], point[2] - pos[2]
    fl = math.hypot(fx, fy, fz)
    pl = math.hypot(px, py, pz)
    if fl <= 0 or pl <= 0:
        return False
    dot = (fx * px + fy * py + fz * pz) / (fl * pl)
    if dot <= 0:
        return False
    angle = math.acos(max(-1.0, min(1.0, dot)))
    vfov = math.radians(fov)
    aspect = viewport["w"] / viewport["h"]
    tan_h = math.tan(vfov / 2) * aspect
    half = math.atan(math.sqrt(math.tan(vfov / 2) ** 2 + tan_h ** 2))
    return angle <= half + 0.05


def _validate_geometry(geometry: dict) -> dict:
    """Normalize client geometry; malformed shapes raise ValueError (422)."""
    out = {
        "anchor_offset": None, "surface_kind": None, "surface_part": None,
        "depth": None, "camera3d": None, "viewport": None,
        "parent_location_id": None, "entity_version": None,
    }
    if not isinstance(geometry, dict):
        raise ValueError("geometry must be an object")
    offset = geometry.get("anchor_offset")
    if offset is not None:
        if not isinstance(offset, dict):
            raise ValueError("anchor_offset must be an object")
        out["anchor_offset"] = tuple(
            round(_as_number(offset.get(k), f"anchor_offset.{k}"), 3)
            for k in ("dx", "dy", "dz")
        )
    surface_kind = geometry.get("surface_kind")
    if surface_kind is not None:
        if surface_kind not in SURFACE_KINDS:
            raise ValueError("surface_kind is invalid")
        out["surface_kind"] = surface_kind
    surface_part = geometry.get("surface_part")
    if surface_part is not None:
        # MINOR-6: closed enumeration of client surface parts.
        if surface_part not in ALLOWED_SURFACE_PARTS:
            raise ValueError("surface_part is invalid")
        out["surface_part"] = surface_part
    depth = geometry.get("depth")
    if depth is not None:
        depth = _as_number(depth, "depth")
        if depth < 0:
            raise ValueError("depth must be >= 0")
        out["depth"] = depth
    camera3d = geometry.get("camera3d")
    if camera3d is not None:
        if not isinstance(camera3d, dict):
            raise ValueError("camera3d must be an object")
        parsed = {}
        for key in ("position", "target"):
            vec = camera3d.get(key)
            if not isinstance(vec, dict):
                raise ValueError(f"camera3d.{key} must be an object")
            parsed[key] = tuple(
                _as_number(vec.get(axis), f"camera3d.{key}.{axis}")
                for axis in ("x", "y", "z")
            )
        fov = camera3d.get("fov")
        if fov is not None:
            fov = _as_number(fov, "camera3d.fov")
            if not (5 <= fov <= 120):
                raise ValueError("camera3d.fov out of range")
        parsed["fov"] = fov
        out["camera3d"] = parsed
    viewport = geometry.get("viewport")
    if viewport is not None:
        if not isinstance(viewport, dict):
            raise ValueError("viewport must be an object")
        w = viewport.get("w")
        h = viewport.get("h")
        if (isinstance(w, bool) or isinstance(h, bool)
                or not isinstance(w, (int, float)) or not isinstance(h, (int, float))
                or not math.isfinite(float(w)) or not math.isfinite(float(h))
                or not (0 < float(w) <= 8000) or not (0 < float(h) <= 8000)):
            raise ValueError("viewport dimensions are invalid")
        out["viewport"] = {"w": float(w), "h": float(h)}
    parent_location_id = geometry.get("parent_location_id")
    if parent_location_id is not None:
        out["parent_location_id"] = _require_int_id(
            parent_location_id, "parent_location_id")
    entity_version = geometry.get("entity_version")
    if entity_version is not None:
        if isinstance(entity_version, bool) or not isinstance(entity_version, (str, int)):
            raise ValueError("entity_version must be a string")
        out["entity_version"] = str(entity_version)
    return out


def resolve_visibility(
    session: Session, observer: Character, kind: str,
    target_id_str: str | None, geometry: dict,
) -> dict:
    """#491 D2/D3 visibility resolver (fresh roots only; frozen descendants
    inherit their parent tier and never reach here).

    Returns {tier, surface_kind, surface_part, anchor_offset,
    parent_location_id, claimed_location_id}. Raises VisibilityRefusal with
    a generic reason (OUT_OF_REACH/NOT_VISIBLE/CLOSED/UNAVAILABLE) or
    ValueError for malformed geometry. Legacy requests (no geometry) keep
    the historical co-location rules and tier ``legacy``.
    """
    geo = _validate_geometry(geometry or {})
    has_geometry = any(geo[k] is not None for k in (
        "anchor_offset", "surface_kind", "camera3d", "viewport",
        "parent_location_id"))
    result = {
        "tier": TIER_LEGACY, "surface_kind": geo["surface_kind"],
        "surface_part": geo["surface_part"], "anchor_offset": geo["anchor_offset"],
        "parent_location_id": geo["parent_location_id"],
        "claimed_location_id": None,
    }
    if not has_geometry and kind != "creature":
        return result
    world_id = observer.world_id
    offset = geo["anchor_offset"]
    offset_len = math.hypot(*offset) if offset else 0.0

    def claimed_anchor(location_id):
        if location_id is None:
            return None
        loc = session.get(Location, location_id)
        if loc is None or loc.world_id != world_id:
            return None
        return location_anchor(loc)

    def check_frustum(location_id):
        if geo["camera3d"] is None or geo["viewport"] is None or offset is None:
            return
        if geo["surface_kind"] == "sky":
            return  # sky carries no depth; envelope only (documented limit)
        anchor = claimed_anchor(location_id)
        if anchor is None:
            return
        point = (anchor[0] + offset[0], offset[1], anchor[1] + offset[2])
        if not _frustum_contains(geo["camera3d"], geo["viewport"], point):
            raise VisibilityRefusal(
                "NOT_VISIBLE", "selection is outside the camera view")

    def check_closed(loc):
        if loc is not None and str(getattr(loc, "access_level", "public")) != "public":
            raise VisibilityRefusal("CLOSED", "location is closed")

    # Branch C: background ray (sky/water/terrain, no entity target).
    if geo["surface_kind"] in BACKGROUND_SURFACE_KINDS and kind in ("region", "location"):
        loc_id = geo["parent_location_id"]
        if kind == "location" and target_id_str is not None:
            loc_id = int(target_id_str)
        loc = session.get(Location, loc_id) if loc_id is not None else None
        if loc is None or loc.world_id != world_id:
            raise VisibilityRefusal(
                "NOT_VISIBLE", "background selection has no valid location")
        check_closed(loc)
        if geo["surface_kind"] != "sky" and offset is not None and offset_len > DISTANT_ENV:
            raise VisibilityRefusal(
                "OUT_OF_REACH", "background selection is too far from its location")
        check_frustum(loc.id)
        result.update(tier=TIER_BACKGROUND, claimed_location_id=int(loc.id))
        return result

    if kind == "location":
        loc_id = _require_int_id(target_id_str, "target id")
        loc = session.get(Location, loc_id)
        if loc is None or loc.world_id != world_id:
            raise LookupError(f"location not found: {loc_id}")
        result["claimed_location_id"] = int(loc.id)
        if int(loc.id) == int(observer.location_id):
            if has_geometry and offset is not None:
                if geo["surface_kind"] in ("piling", "deck"):
                    if loc.type != "pier":
                        raise VisibilityRefusal(
                            "NOT_VISIBLE", "pier surface claimed at a non-pier location")
                    if offset_len > PIER_ENV:
                        raise VisibilityRefusal(
                            "OUT_OF_REACH", "pier surface is outside the pier envelope")
                elif geo["surface_kind"] == "structure":
                    if offset_len > ENTITY_ENV:
                        raise VisibilityRefusal(
                            "OUT_OF_REACH", "structure is outside its location envelope")
                elif offset_len > REACH_LOCAL:
                    raise VisibilityRefusal(
                        "OUT_OF_REACH", "selection is outside reach of this location")
            check_frustum(loc.id)
            result["tier"] = TIER_NEAR if has_geometry else TIER_LEGACY
            return result
        # Branch B: distant public exterior (validated geometry required).
        if not has_geometry:
            raise LookupError(f"location not accessible: {loc_id}")
        check_closed(loc)
        if offset is not None and offset_len > DISTANT_ENV:
            raise VisibilityRefusal(
                "OUT_OF_REACH", "distant selection is implausible for its location")
        check_frustum(loc.id)
        result["tier"] = TIER_EXTERIOR
        return result

    if kind == "region":
        # Root region without a validated background pick stays refused by
        # the caller (parent requirement preserved outside Branch C).
        return result

    # Entity targets: world_object / character / creature.
    entity_location_id = None
    held = False
    if kind == "world_object":
        obj_id = _require_int_id(target_id_str, "target id")
        obj = session.get(WorldObject, obj_id)
        if obj is None or obj.world_id != world_id:
            raise LookupError(f"world object not found: {obj_id}")
        entity_location_id = obj.location_id
        meta = _metadata_dict(obj)
        # Carried crates are unowned voyage objects: the carrying phase +
        # holder id is the envelope, independent of ownership (D5).
        carried = (
            meta.get("offer_crate") is True
            and meta.get("phase") == "carrying"
            and meta.get("executor_id") == observer.id
        )
        if obj.owner_character_id == observer.id:
            # MINOR-5: worn means worn === true (strict), matching D5.
            held = meta.get("worn") is True or carried
        else:
            held = carried
        if (geo["entity_version"] is not None
                and str(obj.appearance_version or 1) != geo["entity_version"]):
            raise VisibilityRefusal(
                "NOT_VISIBLE", "entity version changed since selection")
    elif kind == "character":
        char = session.get(Character, target_id_str) if target_id_str else None
        if char is None or char.world_id != world_id or not char.alive:
            raise LookupError(f"character not accessible: {target_id_str}")
        entity_location_id = char.location_id
    else:  # creature
        creature = session.get(WorldCreature, target_id_str) if target_id_str else None
        if (creature is None or creature.world_id != world_id
                or creature.location_id is None or creature.state == "boat_away"):
            raise LookupError(f"creature not accessible: {target_id_str}")
        entity_location_id = creature.location_id

    result["claimed_location_id"] = (
        int(entity_location_id) if entity_location_id is not None else None)
    if held:
        # Worn/carried by the observer: ownership is the envelope; the
        # anchor offset is relative to the object's home location anchor
        # and may legitimately be large while carried.
        check_frustum(entity_location_id)
        result["tier"] = TIER_NEAR
        return result
    if entity_location_id is None or int(entity_location_id) != int(observer.location_id):
        raise VisibilityRefusal(
            "NOT_VISIBLE", "target is not at the observer location")
    if has_geometry and offset is not None:
        if geo["surface_kind"] in ("creature_part", "object_part") and offset_len > ENTITY_ENV:
            raise VisibilityRefusal(
                "OUT_OF_REACH", "detail is outside its entity envelope")
        elif offset_len > REACH_LOCAL:
            raise VisibilityRefusal(
                "OUT_OF_REACH", "selection is outside reach of this location")
    check_frustum(entity_location_id)
    result["tier"] = TIER_NEAR if has_geometry else TIER_LEGACY
    return result


def build_snapshot(
    session: Session,
    observer_character: Any,
    target_spec: Any,
    area: Any,
    camera: Any,
    parent_observation: Any = None,
) -> dict:
    """Build the normalized snapshot bundle for one observation request.

    Returns a dict with: snapshot (normalized visible projection),
    visible_state_hash, dedupe_key, scope_key, access_scope, seed, target
    {kind,id,instance_id,appearance_version}, area, camera, clarification,
    source_frame_sha256, reference_versions, captured_game_ts,
    parent_observation_id, observer_character_id, world_id.
    """
    observer = _resolve_observer(session, observer_character)
    world_id = observer.world_id
    location = session.get(Location, observer.location_id)
    if location is None or location.world_id != world_id:
        raise LookupError("observer location not found")
    clock = session.get(WorldClock, world_id)
    current_game_ts = int(clock.game_timestamp) if clock is not None else 0

    if not isinstance(target_spec, dict):
        raise ValueError("target_spec must be an object")
    kind = target_spec.get("kind")
    if kind not in TARGET_KINDS:
        raise ValueError(f"target kind must be one of {TARGET_KINDS}")

    area_norm = normalize_area(area)
    camera_norm = normalize_camera(camera)
    clarification = normalize_clarification(target_spec.get("clarification"))
    source_frame_sha256 = _normalize_sha256_opt(
        target_spec.get("source_frame_sha256"), "source_frame_sha256")
    explicit_refs = _normalize_explicit_refs(
        target_spec.get("reference_versions"))
    instance_override = _optional_instance_id(target_spec)

    parent_ctx = _parent_context(parent_observation, observer)
    if kind == "region" and parent_ctx is None:
        # #491 Branch C: a validated background pick (surface + claimed
        # location) may root a region; anything else keeps the parent rule.
        _bg_peek = (
            target_spec.get("surface_kind") in BACKGROUND_SURFACE_KINDS
            and target_spec.get("parent_location_id") is not None
        )
        if not _bg_peek:
            raise LookupError("region observation requires an authorized parent")

    # Environment + scene: inherited from a parent observation when present
    # (conditions of the original observation are inherited), otherwise a
    # fresh snapshot of the current committed world state.
    parent_snapshot = parent_ctx["snapshot"] if parent_ctx else None
    if parent_snapshot is not None and isinstance(
        parent_snapshot.get("environment"), dict
    ):
        environment = _nfc_deep(parent_snapshot["environment"])
    else:
        environment = build_environment_state(
            session, observer, location, current_game_ts)
    if parent_snapshot is not None and isinstance(
        parent_snapshot.get("scene"), dict
    ):
        scene = _nfc_deep(parent_snapshot["scene"])
    else:
        scene = build_scene_state(session, observer, location)

    captured_game_ts = (
        int(parent_ctx["captured_game_ts"])
        if parent_ctx is not None
        and isinstance(parent_ctx.get("captured_game_ts"), int)
        else current_game_ts
    )

    is_private = bool(
        clarification
        or explicit_refs
        or source_frame_sha256
        or (parent_ctx is not None and not parent_ctx["is_public"])
    )

    target_raw_id = target_spec.get("id")
    target_id_str: str | None = None
    if kind == "world_object":
        target_id_str = str(_require_int_id(target_raw_id, "target id"))
    elif kind == "location":
        target_id_str = str(_require_int_id(target_raw_id, "target id"))
    elif kind == "character":
        target_id_str = _require_character_id(target_raw_id)
    elif kind == "creature":
        target_id_str = _require_character_id(target_raw_id)
    elif kind == "region":
        if target_raw_id is not None:
            target_id_str = _require_character_id(target_raw_id)

    target_refs: list[dict] = []
    parent_entry = (
        _find_parent_target(parent_snapshot, kind, target_id_str)
        if parent_snapshot is not None
        else None
    )

    # #491 D3: visibility resolution BEFORE cache hashing (the filtered
    # projection below is what gets hashed and prompted). Frozen
    # descendants inherit the parent tier/context and are never re-resolved
    # against today's world.
    _geometry = {
        k: target_spec.get(k) for k in (
            "anchor_offset", "surface_kind", "surface_part", "depth",
            "camera3d", "viewport", "parent_location_id", "entity_version",
        )
    }
    if parent_ctx is not None:
        _parent_vis = (
            parent_snapshot.get("visibility")
            if isinstance(parent_snapshot, dict) else None
        ) or {}
        _offset = _parent_vis.get("anchor_offset")
        visibility = {
            "tier": _parent_vis.get("tier") or TIER_LEGACY,
            "surface_kind": _parent_vis.get("surface_kind") or _geometry.get("surface_kind"),
            "surface_part": _parent_vis.get("surface_part") or _geometry.get("surface_part"),
            "anchor_offset": tuple(_offset) if isinstance(_offset, (list, tuple)) else None,
            "parent_location_id": _parent_vis.get("parent_location_id"),
            "claimed_location_id": _parent_vis.get("claimed_location_id"),
        }
    else:
        visibility = resolve_visibility(
            session, observer, kind, target_id_str, _geometry)

    if kind == "region":
        target_projection = {
            "kind": "region",
            "id": target_id_str,
            "instance_id": instance_override,
            "appearance_version": None,
        }
        target_instance_id = instance_override
        appearance_version = None
    elif parent_entry is not None:
        target_projection = _nfc_deep(parent_entry)
        target_projection["kind"] = kind
        target_instance_id = (
            instance_override
            if instance_override is not None
            else target_projection.get("instance_id")
        )
        if target_instance_id is not None:
            target_instance_id = str(target_instance_id)
        target_projection["instance_id"] = target_instance_id
        appearance_version = target_projection.get("appearance_version")
        if appearance_version is not None:
            appearance_version = str(appearance_version)
        target_projection["appearance_version"] = appearance_version
        canonical_id = target_projection.get("canonical_asset_id")
        if canonical_id is not None and kind == "character":
            target_refs.append({
                "character_id": target_projection.get("id"),
                "asset_id": int(canonical_id),
            })
        if kind == "world_object" and target_projection.get(
            "ownership"
        ) == "observer":
            is_private = True
        if kind == "character":
            if target_id_str == observer.id:
                is_private = True
            else:
                row = session.get(Character, target_id_str)
                if row is not None and row.user_id is not None:
                    is_private = True
        if kind == "world_object":
            # Only observer-owned objects can carry ownership != public.
            if target_projection.get("ownership") != "public":
                is_private = True
    elif parent_ctx is not None and kind in (
        "world_object", "character", "creature", "location",
    ):
        # Frozen descendants never resolve a missing historical target
        # from today's world (D3).
        raise LookupError("parent target not in frozen snapshot")
    elif kind == "location":
        loc_id = _require_int_id(target_raw_id, "target id")
        target_loc = session.get(Location, loc_id)
        if target_loc is None or target_loc.world_id != world_id:
            raise LookupError(f"location not found: {loc_id}")
        if target_loc.id != observer.location_id and visibility["tier"] not in (
            TIER_EXTERIOR, TIER_BACKGROUND,
        ):
            raise LookupError(f"location not accessible: {loc_id}")
        target_projection = build_location_projection(target_loc)
        target_projection["kind"] = "location"
        target_projection["instance_id"] = instance_override
        target_projection["appearance_version"] = None
        target_instance_id = instance_override
        appearance_version = None
    elif kind == "world_object":
        obj_id = _require_int_id(target_raw_id, "target id")
        obj = session.get(WorldObject, obj_id)
        if obj is None or obj.world_id != world_id:
            raise LookupError(f"world object not found: {obj_id}")
        _meta = _metadata_dict(obj)
        _carried_by_observer = (
            _meta.get("offer_crate") is True
            and _meta.get("phase") == "carrying"
            and _meta.get("executor_id") == observer.id
        )
        if obj.owner_character_id == observer.id:
            ownership = "observer"
        elif (
            obj.owner_character_id is None
            and obj.owner_organization_id is None
            and (obj.location_id == observer.location_id or _carried_by_observer)
        ):
            ownership = "public"
        else:
            raise LookupError(f"world object not accessible: {obj_id}")
        target_projection = build_object_projection(obj, observer)
        target_projection["ownership"] = ownership
        target_instance_id = (
            instance_override
            if instance_override is not None
            else target_projection["instance_id"]
        )
        target_projection["instance_id"] = target_instance_id
        appearance_version = target_projection["appearance_version"]
        if ownership != "public":
            is_private = True
    elif kind == "creature":
        creature = session.get(WorldCreature, target_id_str)
        if (
            creature is None
            or creature.world_id != world_id
            or creature.location_id is None
            or creature.state == "boat_away"
            or creature.location_id != observer.location_id
        ):
            raise LookupError(f"creature not accessible: {target_id_str}")
        target_projection = build_creature_projection(
            creature,
            visibility.get("surface_part") or target_spec.get("surface_part"),
        )
        target_projection["instance_id"] = instance_override
        target_instance_id = instance_override
        appearance_version = None
    else:  # character
        character = session.get(Character, target_id_str)
        if (
            character is None
            or character.world_id != world_id
            or not character.alive
            or character.location_id != observer.location_id
        ):
            raise LookupError(f"character not accessible: {target_id_str}")
        target_projection, fingerprint, canonical = build_character_projection(
            session, observer, character)
        target_projection["instance_id"] = instance_override
        target_instance_id = instance_override
        appearance_version = fingerprint
        if canonical is not None:
            target_refs.append({
                "character_id": character.id,
                "asset_id": int(canonical.id),
            })
        if character.id == observer.id or character.user_id is not None:
            is_private = True

    # #491 D3 tier projection (fresh roots): exterior/background expose
    # only the claimed location's public environment — no occupants,
    # contents or private references. Applied before hashing/prompt.
    if parent_ctx is None and visibility["tier"] in (TIER_EXTERIOR, TIER_BACKGROUND):
        _claimed_id = visibility.get("claimed_location_id")
        _claimed_loc = (
            session.get(Location, _claimed_id) if _claimed_id is not None else None
        )
        if _claimed_loc is not None and _claimed_loc.world_id == world_id:
            environment = build_environment_state(
                session, observer, _claimed_loc, current_game_ts)
        scene = {"characters": [], "objects": []}
        target_refs = []
        if visibility["tier"] == TIER_BACKGROUND:
            target_projection = {
                "kind": "region",
                "id": target_id_str,
                "instance_id": instance_override,
                "appearance_version": None,
                "surface_kind": visibility.get("surface_kind"),
                "surface_part": visibility.get("surface_part"),
            }
            target_instance_id = instance_override
            appearance_version = None

    # Scene privacy: any visible player character (other than the excluded
    # observer) makes the snapshot observer-specific. Own canonical refs
    # likewise never enter a public scope.
    for entry in scene.get("characters", []):
        if not isinstance(entry, dict):
            continue
        row = session.get(Character, entry.get("id"))
        if row is not None and row.user_id is not None:
            is_private = True
            break
    for ref in target_refs:
        row = session.get(Character, ref.get("character_id"))
        if row is not None and row.user_id is not None:
            is_private = True

    computed_refs = _scene_canonical_refs(scene) + target_refs
    reference_versions = _sorted_unique_refs(computed_refs + explicit_refs)

    lineage = None
    if parent_ctx is not None:
        lineage = {
            "parent_observation_id": parent_ctx["parent_observation_id"],
            "parent_dedupe_key": parent_ctx["dedupe_key"],
            "parent_visible_state_hash": parent_ctx["visible_state_hash"],
            "parent_access_scope": (
                "public" if parent_ctx["is_public"] else "private"),
            "parent_target": parent_ctx["target_meta"],
        }

    _vis_offset = visibility.get("anchor_offset")
    visibility_public = {
        "tier": visibility.get("tier") or TIER_LEGACY,
        "surface_kind": visibility.get("surface_kind"),
        "surface_part": visibility.get("surface_part"),
        "anchor_offset": (
            [round(float(v), 3) for v in _vis_offset]
            if isinstance(_vis_offset, (list, tuple)) else None
        ),
        "parent_location_id": visibility.get("parent_location_id"),
        "claimed_location_id": visibility.get("claimed_location_id"),
    }

    snapshot = {
        "contract": CONTRACT,
        "world_id": world_id,
        "environment": environment,
        "camera": camera_norm,
        "area": area_norm,
        "target": target_projection,
        "scene": scene,
        "references": reference_versions,
        "lineage": lineage,
        "visibility": visibility_public,
    }

    visible_state_hash = _sha256_hex(canonical_json(snapshot))
    dedupe_material = {
        "contract": CONTRACT,
        "world_id": world_id,
        "target": {
            "kind": kind,
            "instance": target_instance_id,
            "appearance_version": appearance_version,
        },
        "visible_state_hash": visible_state_hash,
        "camera": camera_norm,
        "area": area_norm,
        "source_frame_sha256": source_frame_sha256,
        "reference_versions": reference_versions,
        "clarification": clarification,
    }
    dedupe_key = _sha256_hex(canonical_json(dedupe_material))
    seed = seed_from_dedupe(dedupe_key)

    if is_private:
        scope_key = f"character:{observer.id}"
        access_scope = "private"
    else:
        scope_key = f"world:{world_id}"
        access_scope = "public"

    return {
        "snapshot": snapshot,
        "visible_state_hash": visible_state_hash,
        "dedupe_key": dedupe_key,
        "scope_key": scope_key,
        "access_scope": access_scope,
        "seed": seed,
        "target": {
            "kind": kind,
            "id": target_id_str,
            "instance_id": target_instance_id,
            "appearance_version": appearance_version,
        },
        "area": area_norm,
        "camera": camera_norm,
        "clarification": clarification,
        "source_frame_sha256": source_frame_sha256,
        "reference_versions": reference_versions,
        "captured_game_ts": captured_game_ts,
        "parent_observation_id": (
            parent_ctx["parent_observation_id"] if parent_ctx else None),
        "observer_character_id": observer.id,
        "world_id": world_id,
        "visibility": visibility_public,
    }
