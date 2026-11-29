"""#398 / 031 — structured personality: constants, validation, description,
legacy trait projection, snapshot creation and legacy backfill.

Pure helpers (constants, validation, description, derivation) have no I/O.
DB helpers accept a SQLAlchemy ``Session`` and never commit — the caller owns
the transaction (character creation writes the snapshot in the same commit).

Canonical source is ``CharacterPersonality``; legacy ``CharacterTrait`` rows
are a derived projection updated only where the trait key is already
configured. LLM/API layers are out of this module.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Iterable, Mapping

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import (
    Character,
    CharacterPersonality,
    CharacterPersonalityPreset,
    CharacterTrait,
)

# --- constants (026 §2 / 031 R2–R4) -----------------------------------------

AXIS_KEYS = ("sociability", "openness", "organization", "ambition")
AXIS_MIN = 0
AXIS_MAX = 100
NEUTRAL_AXES = {
    "sociability": 50,
    "openness": 50,
    "organization": 50,
    "ambition": 50,
}

# Six immutable system presets. Axis order: sociability/openness/
# organization/ambition. Code constants only — never stored in the DB.
SYSTEM_PRESETS = {
    "socialite": {
        "axes": {"sociability": 90, "openness": 85, "organization": 20, "ambition": 40},
        "interests": ["communication", "entertainment", "music"],
    },
    "creator": {
        "axes": {"sociability": 20, "openness": 80, "organization": 45, "ambition": 65},
        "interests": ["creativity", "music", "learning"],
    },
    "entrepreneur": {
        "axes": {"sociability": 70, "openness": 65, "organization": 90, "ambition": 95},
        "interests": ["business", "learning", "communication"],
    },
    "homebody": {
        "axes": {"sociability": 30, "openness": 20, "organization": 65, "ambition": 25},
        "interests": ["home", "nature", "relationships"],
    },
    "explorer": {
        "axes": {"sociability": 55, "openness": 95, "organization": 25, "ambition": 60},
        "interests": ["travel", "nature", "learning"],
    },
    "romantic": {
        "axes": {"sociability": 80, "openness": 60, "organization": 35, "ambition": 40},
        "interests": ["relationships", "communication", "creativity"],
    },
}

# Interest catalog v1: id -> Russian label (catalog order is stable and is
# the order used by the deterministic description).
INTEREST_CATALOG = {
    "communication": "Общение",
    "entertainment": "Развлечения",
    "music": "Музыка",
    "creativity": "Творчество",
    "business": "Бизнес",
    "home": "Дом и быт",
    "relationships": "Отношения",
    "nature": "Природа",
    "travel": "Путешествия",
    "learning": "Саморазвитие",
    "craft": "Ремесло",
    "sport": "Спорт",
}

MAX_INTERESTS = 3
PRESET_NAME_MAX = 40
# SQLite INTEGER is signed 64-bit: validate before any DB binding so an
# oversized id can never reach the driver (OverflowError → 500).
PRESET_ID_MAX = 2**63 - 1
SOURCES = ("preset", "custom", "biography", "import")

_log = logging.getLogger(__name__)

# Deterministic description bands: (min, max, band).
DESCRIPTION_BANDS = ((0, 30, "low"), (31, 69, "mid"), (70, 100, "high"))

_DESCRIPTION_PHRASES = {
    "sociability": {
        "low": "предпочитает уединение и редкие контакты",
        "mid": "поддерживает ровный круг общения",
        "high": "тянется к людям и активному общению",
    },
    "openness": {
        "low": "держится привычного и проверенного",
        "mid": "интересуется новым в разумных пределах",
        "high": "открыт новому опыту и переменам",
    },
    "organization": {
        "low": "действует спонтанно, без строгого плана",
        "mid": "сочетает план и импровизацию",
        "high": "предпочитает порядок и чёткий план",
    },
    "ambition": {
        "low": "довольствуется малым и не гонится за целями",
        "mid": "умеренно настойчив в своих целях",
        "high": "настойчиво стремится к большим целям",
    },
}

# Legacy trait projection (R8): personality axis -> (legacy key, formula).
# ambition is deliberately NOT projected to a legacy key.
_PROJECTED_TRAITS = (
    ("sociability", "sociability"),
    ("curiosity", "openness"),
    ("discipline", "organization"),
)
_LEGACY_AXIS_SOURCES = (
    ("sociability", "sociability"),
    ("openness", "curiosity"),
    ("organization", "discipline"),
)


# --- validation -------------------------------------------------------------


def validate_axes(axes: object) -> dict[str, int]:
    """Return a normalized copy of the four 0..100 integer axes.

    Rejects non-dicts, missing/extra keys, booleans, floats, strings and
    out-of-range values with a client-safe ``ValueError``.
    """
    if not isinstance(axes, dict):
        raise ValueError("axes must be an object")
    if set(axes) != set(AXIS_KEYS):
        raise ValueError("axes must contain exactly " + ", ".join(AXIS_KEYS))
    out: dict[str, int] = {}
    for key in AXIS_KEYS:
        value = axes[key]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{key} must be an integer 0..100")
        if not AXIS_MIN <= value <= AXIS_MAX:
            raise ValueError(f"{key} must be an integer 0..100")
        out[key] = int(value)
    return out


def validate_interests(interests: object) -> list[str]:
    """Return a validated interest id list: 0..3 unique catalog ids."""
    if not isinstance(interests, list):
        raise ValueError("interests must be a list")
    if len(interests) > MAX_INTERESTS:
        raise ValueError(f"at most {MAX_INTERESTS} interests are allowed")
    out: list[str] = []
    seen: set[str] = set()
    for interest in interests:
        if not isinstance(interest, str) or interest not in INTEREST_CATALOG:
            raise ValueError("unknown interest")
        if interest in seen:
            raise ValueError("interests must be unique")
        seen.add(interest)
        out.append(interest)
    return out


def validate_preset_name(name: object) -> str:
    """Trim and validate a preset name (1..40 characters)."""
    if not isinstance(name, str):
        raise ValueError("preset name must be a string")
    trimmed = name.strip()
    if not 1 <= len(trimmed) <= PRESET_NAME_MAX:
        raise ValueError(f"preset name must be 1..{PRESET_NAME_MAX} characters")
    return trimmed


def normalize_preset_name(name: object) -> str:
    """Canonical comparison key: trim + casefold."""
    return validate_preset_name(name).casefold()


def parse_preset_id(value: object) -> int:
    """Parse a custom-preset id: decimal digits, 1..2**63-1.

    Single choke point for every numeric preset id (path params and
    source-preset references) so oversized/non-numeric values fail here with
    a client-safe ``ValueError`` instead of reaching SQLite binding.
    Leading zeros are accepted ("007" -> 7); bools, signs, whitespace and
    non-ASCII digits are rejected. System preset string ids are handled
    separately by ``SYSTEM_PRESETS`` lookups and never parsed here.
    """
    if isinstance(value, bool):
        raise ValueError("invalid preset id")
    if isinstance(value, int):
        pid = value
    elif isinstance(value, str) and value.isascii() and value.isdigit():
        try:
            pid = int(value)
        except ValueError:  # int() digit-length guard
            raise ValueError("invalid preset id")
    else:
        raise ValueError("invalid preset id")
    if not 1 <= pid <= PRESET_ID_MAX:
        raise ValueError("invalid preset id")
    return pid


# --- biography draft token (031 R7: server-owned provenance) ----------------
# Accepting a biography draft as ``source="biography"`` requires the token the
# draft route returned WITH that draft. The token is stateless and binds the
# exact payload (user, character, revision, axes, interests) plus an expiry,
# signed with the app's own HMAC secret (same conventions as api.auth). A
# client therefore cannot mint ``source="biography"`` by sending the string.

DRAFT_TOKEN_VERSION = 1
DRAFT_TOKEN_TTL_SECONDS = 600


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _draft_binding(
    axes: object, interests: object
) -> tuple[dict[str, int], list[str]]:
    return validate_axes(dict(axes)), validate_interests(list(interests))


def sign_personality_draft(
    secret: str,
    user_id: int,
    character_id: str,
    revision: int,
    axes: Mapping[str, int],
    interests: Iterable[str],
    now: int | None = None,
    ttl_seconds: int = DRAFT_TOKEN_TTL_SECONDS,
) -> str:
    """Sign a stateless draft token: ``b64url(payload).b64url(hmac_sha256)``.

    The payload carries the version, user, character, revision, the exact
    draft axes/interests and the expiry (canonical JSON, sorted keys). The
    secret is never embedded, returned or logged.
    """
    normalized_axes, normalized_interests = _draft_binding(axes, interests)
    issued = int(time.time() if now is None else now)
    payload = {
        "v": DRAFT_TOKEN_VERSION,
        "user": int(user_id),
        "character": str(character_id),
        "revision": int(revision),
        "axes": normalized_axes,
        "interests": normalized_interests,
        "exp": issued + int(ttl_seconds),
    }
    p = _b64url(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
    sig = hmac.new(secret.encode(), p.encode(), hashlib.sha256).digest()
    return f"{p}.{_b64url(sig)}"


def verify_personality_draft(
    secret: str,
    token: object,
    user_id: int,
    character_id: str,
    revision: int,
    axes: Mapping[str, int] | None,
    interests: Iterable[str] | None,
    now: int | None = None,
) -> bool:
    """True only for a valid, unexpired token bound to exactly these values.

    Malformed tokens, a bad signature, an expired token and any binding or
    payload mismatch all return False (never raise): the caller answers 422
    with zero writes.
    """
    try:
        if not isinstance(token, str):
            return False
        p, sig = token.split(".")
        expected = hmac.new(secret.encode(), p.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _b64url_decode(sig)):
            return False
        payload = json.loads(_b64url_decode(p))
        if not isinstance(payload, dict):
            return False
        if payload.get("v") != DRAFT_TOKEN_VERSION:
            return False
        expired_at = int(payload["exp"])
        if expired_at < int(time.time() if now is None else now):
            return False
        normalized_axes, normalized_interests = _draft_binding(axes, interests)
        return (
            payload.get("user") == int(user_id)
            and payload.get("character") == str(character_id)
            and payload.get("revision") == int(revision)
            and payload.get("axes") == normalized_axes
            and payload.get("interests") == normalized_interests
        )
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


# --- deterministic description ---------------------------------------------


def axis_band(value: int) -> str:
    for low, high, band in DESCRIPTION_BANDS:
        if low <= value <= high:
            return band
    raise ValueError("axis value outside 0..100")


def describe_personality(axes: Mapping[str, int], interests: Iterable[str]) -> str:
    """Deterministic neutral description from validated axes/interests.

    Fixed band phrase per axis, then interest labels in catalog order. The
    same input always yields the same bytes; no biography facts are invented.
    """
    normalized_axes = validate_axes(dict(axes))
    normalized_interests = validate_interests(list(interests))
    axis_order = ("sociability", "openness", "organization", "ambition")
    phrases = [
        _DESCRIPTION_PHRASES[key][axis_band(normalized_axes[key])]
        for key in axis_order
    ]
    text = "; ".join(phrases) + "."
    if normalized_interests:
        labels = [
            INTEREST_CATALOG[i]
            for i in INTEREST_CATALOG
            if i in normalized_interests
        ]
        text += " Интересы: " + ", ".join(labels) + "."
    return text


# --- trait projection -------------------------------------------------------


def _clamp_trait(value: int) -> int:
    return max(-100, min(100, value))


def project_legacy_traits(axes: Mapping[str, int]) -> dict[str, int]:
    """Project axes to legacy trait values: 2*x-100, clamped to -100..100.

    Returns only the three configurable projected keys; ambition is absent.
    """
    normalized = validate_axes(dict(axes))
    return {
        legacy_key: _clamp_trait(2 * normalized[axis_key] - 100)
        for legacy_key, axis_key in _PROJECTED_TRAITS
    }


def project_traits(
    session: Session,
    character_id: str,
    axes: Mapping[str, int],
    configured_keys: Iterable[str] | None = None,
) -> dict[str, int]:
    """Update existing configured trait rows only; never create or delete.

    A key is updated when it is configured (``settings.population.trait_keys``)
    and a row already exists. Other traits (e.g. ``risk_tolerance``) are left
    untouched. Returns the projected values that were considered.
    """
    values = project_legacy_traits(axes)
    allowed = set(configured_keys) if configured_keys is not None else None
    for trait_key, value in values.items():
        if allowed is not None and trait_key not in allowed:
            continue
        row = (
            session.query(CharacterTrait)
            .filter_by(character_id=character_id, trait_key=trait_key)
            .first()
        )
        if row is not None:
            row.value = value
    session.flush()
    return values


# --- snapshot creation ------------------------------------------------------


def _find_user_preset(session: Session | None, user_id: int | None, preset_id: object):
    if session is None or user_id is None:
        return None
    try:
        pid = parse_preset_id(preset_id)
    except ValueError:
        return None
    return (
        session.query(CharacterPersonalityPreset)
        .filter_by(id=pid, user_id=user_id)
        .first()
    )


def resolve_personality(
    payload: Mapping[str, object] | None,
    session: Session | None = None,
    user_id: int | None = None,
    *,
    trusted: bool = False,
) -> dict[str, object]:
    """Resolve a raw personality payload to ``{axes, interests, source, source_preset_id}``.

    Accepted shapes:
    - ``None`` -> neutral (50/50/50/50, no interests, source ``custom``);
    - ``{"preset": "<id>"}`` -> system preset, or a custom preset owned by
      ``user_id`` when a session is provided;
    - ``{"axes": {...}, "interests": [...]}`` -> manual axes (source
      ``custom``).

    Provenance is server-owned: ``source``/``source_preset_id`` are accepted
    on manual axes ONLY when ``trusted=True``. The default (untrusted) path is
    the one used for request payloads — it rejects any attempt by a client to
    forge provenance. ``trusted=True`` is reserved for internal callers that
    pass an already-resolved payload (``create_snapshot``), never for raw
    request bodies.

    ``preset`` together with ``axes``/``interests`` is rejected. Resolution
    performs no writes.
    """
    if payload is None:
        return {
            "axes": dict(NEUTRAL_AXES),
            "interests": [],
            "source": "custom",
            "source_preset_id": None,
        }
    if not isinstance(payload, Mapping):
        raise ValueError("personality must be an object")
    unknown = set(payload) - {"preset", "axes", "interests", "source", "source_preset_id"}
    if unknown:
        raise ValueError("unknown personality fields: " + ", ".join(sorted(unknown)))
    # Provenance forgery guard: untrusted request payloads may not set source
    # or source_preset_id at all (on any branch).
    if not trusted and ("source" in payload or "source_preset_id" in payload):
        raise ValueError("source provenance is set by the server")

    if "preset" in payload:
        if "axes" in payload or "interests" in payload:
            raise ValueError("personality accepts either preset or axes+interests")
        preset_id = payload["preset"]
        if isinstance(preset_id, bool) or not isinstance(preset_id, (str, int)):
            raise ValueError("preset must be a preset id")
        if isinstance(preset_id, str) and not preset_id:
            raise ValueError("preset must be a preset id")
        preset = SYSTEM_PRESETS.get(preset_id) if isinstance(preset_id, str) else None
        if preset is None:
            row = _find_user_preset(session, user_id, preset_id)
            if row is not None:
                preset = {
                    "axes": {
                        "sociability": row.sociability,
                        "openness": row.openness,
                        "organization": row.organization,
                        "ambition": row.ambition,
                    },
                    "interests": list(row.interests or []),
                }
        if preset is None:
            raise ValueError("unknown personality preset")
        return {
            "axes": validate_axes(dict(preset["axes"])),
            "interests": validate_interests(list(preset["interests"])),
            "source": "preset",
            "source_preset_id": str(preset_id),
        }

    if "axes" not in payload:
        raise ValueError("personality requires preset or axes+interests")
    axes = validate_axes(payload["axes"])
    interests = validate_interests(payload.get("interests", []))
    source = payload.get("source", "custom")
    if source not in SOURCES:
        raise ValueError("unknown personality source")
    source_preset_id = payload.get("source_preset_id")
    if source_preset_id is not None and not isinstance(source_preset_id, str):
        raise ValueError("source_preset_id must be a string or null")
    return {
        "axes": axes,
        "interests": interests,
        "source": source,
        "source_preset_id": source_preset_id,
    }


def create_snapshot(
    session: Session,
    character_id: str,
    payload: Mapping[str, object] | None,
    *,
    replace: bool = False,
    now: int | None = None,
) -> CharacterPersonality:
    """Create the 1:1 personality snapshot (revision=1); caller commits.

    ``payload`` is an internal, already-resolved personality dict (or a
    server-built one): this helper resolves on the TRUSTED path so
    provenance fields survive. Never pass a raw request body here — request
    payloads go through ``resolve_personality`` (untrusted) first.

    ``now`` stamps ``created_at``/``updated_at``: default is the wall clock;
    callers pass the world clock (player creation, API lazy create) or their
    own ``0`` convention (NPC generation).

    Raises ``ValueError`` if a snapshot already exists for the character, so
    a retry cannot silently overwrite an existing personality. A preset
    payload resolves against the character owner's own presets only.
    ``replace=True`` is for bulk seeding routines that re-create a known
    character id (NPC generation); it is never used by request paths.
    """
    existing = session.get(CharacterPersonality, character_id)
    if existing is not None:
        if not replace:
            raise ValueError("character already has a personality snapshot")
        session.delete(existing)
        session.flush()
    character = session.get(Character, character_id)
    user_id = character.user_id if character is not None else None
    resolved = resolve_personality(
        payload, session=session, user_id=user_id, trusted=True)
    timestamp = int(time.time()) if now is None else int(now)
    axes = resolved["axes"]
    row = CharacterPersonality(
        character_id=character_id,
        schema_version=1,
        sociability=axes["sociability"],
        openness=axes["openness"],
        organization=axes["organization"],
        ambition=axes["ambition"],
        interests=list(resolved["interests"]),
        source=resolved["source"],
        source_preset_id=resolved["source_preset_id"],
        model_version=1,
        rules_version=1,
        revision=1,
        created_at=timestamp,
        updated_at=timestamp,
    )
    session.add(row)
    session.flush()
    return row


# --- legacy backfill (R9) ---------------------------------------------------


def _legacy_value(raw: object) -> int | None:
    """Valid legacy trait value (-100..100 int) or None when unusable."""
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    if not -100 <= raw <= 100:
        return None
    return raw


def _traits_mapping(rows: object) -> dict[str, object]:
    if isinstance(rows, Mapping):
        return dict(rows)
    out: dict[str, object] = {}
    for row in rows:  # CharacterTrait objects or (key, value) pairs
        if isinstance(row, tuple):
            key, value = row
        else:
            key, value = row.trait_key, row.value
        out.setdefault(key, value)
    return out


def derive_axes_from_traits(rows: object) -> dict[str, int]:
    """Derive axes from legacy traits per R9.

    ``S=round((sociability+100)/2)``, ``O=round((curiosity+100)/2)``,
    ``P=round((discipline+100)/2)``; missing/invalid/out-of-range -> 50;
    ``ambition`` is always 50. ``rows`` may be a mapping or CharacterTrait
    rows / (key, value) pairs.
    """
    traits = _traits_mapping(rows)
    axes: dict[str, int] = {}
    for axis_key, legacy_key in _LEGACY_AXIS_SOURCES:
        value = _legacy_value(traits.get(legacy_key))
        axes[axis_key] = 50 if value is None else int(round((value + 100) / 2))
    axes["ambition"] = 50
    return axes


def _ensure_backfill_schema(session: Session) -> None:
    """Create ONLY the #398 tables if absent (pre-#398 DB support, R9).

    The backfill must run against a genuine legacy database that predates
    these additive tables. ``checkfirst=True`` makes the call idempotent on an
    already-migrated DB and creates no other tables; nothing here runs at app
    startup.
    """
    bind = session.get_bind()
    CharacterPersonality.__table__.create(bind=bind, checkfirst=True)
    CharacterPersonalityPreset.__table__.create(bind=bind, checkfirst=True)
    _log.info("personality backfill: schema ready (personality tables ensured)")


def backfill_legacy_personality(session: Session, apply: bool = False) -> dict[str, int]:
    """Insert snapshots for characters that have none; never update rows.

    Reads legacy traits only; writes nothing unless ``apply``. Existing
    snapshots, traits, biography and history are left untouched, so a second
    run inserts 0 rows. Returns
    ``{"scanned", "inserted", "skipped", "invalid"}``; ``invalid`` counts
    characters whose derived traits fell back to neutral.
    """
    _ensure_backfill_schema(session)
    existing_ids = {
        row[0] for row in session.query(CharacterPersonality.character_id).all()
    }
    report = {"scanned": 0, "inserted": 0, "skipped": 0, "invalid": 0}
    character_ids = [row[0] for row in session.query(Character.id).order_by(Character.id).all()]
    for character_id in character_ids:
        if character_id in existing_ids:
            report["skipped"] += 1
            continue
        report["scanned"] += 1
        traits = session.query(CharacterTrait).filter_by(character_id=character_id).all()
        traits_map = _traits_mapping(traits)
        if any(
            _legacy_value(traits_map.get(legacy_key)) is None
            for _, legacy_key in _LEGACY_AXIS_SOURCES
        ):
            report["invalid"] += 1
        axes = derive_axes_from_traits(traits_map)
        if apply:
            session.add(
                CharacterPersonality(
                    character_id=character_id,
                    schema_version=1,
                    sociability=axes["sociability"],
                    openness=axes["openness"],
                    organization=axes["organization"],
                    ambition=axes["ambition"],
                    interests=[],
                    source="import",
                    source_preset_id=None,
                    model_version=1,
                    rules_version=1,
                    revision=1,
                    created_at=0,
                    updated_at=0,
                )
            )
            report["inserted"] += 1
    if apply:
        session.flush()
    return report


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.characters.personality",
        description="Personality maintenance (#398)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    backfill_parser = subparsers.add_parser(
        "backfill", help="insert missing personality snapshots for legacy characters"
    )
    backfill_parser.add_argument("--db", required=True, help="sqlite database path")
    mode = backfill_parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="report only (default)")
    mode.add_argument("--apply", action="store_true", help="write snapshots")
    args = parser.parse_args(argv)

    if args.command != "backfill":
        parser.error("unknown command")

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    engine = create_engine(f"sqlite:///{args.db}")
    try:
        with Session(engine) as session:
            report = backfill_legacy_personality(session, apply=args.apply)
            if args.apply:
                session.commit()
    finally:
        engine.dispose()
    print(json.dumps(report, sort_keys=True))
    print(
        f"scanned={report['scanned']} inserted={report['inserted']} "
        f"skipped={report['skipped']} invalid={report['invalid']}"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(_main())
