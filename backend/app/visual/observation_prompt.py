"""#472 visual memory PR-3B: observation prompt builder.

Deterministic English template derived ONLY from the committed snapshot
facts (target projection, focus/area, camera, weather, lighting bucket,
action) plus the existing descriptor guardrail negative (compose_negative).
Optional Qwen/Gateway rewrite is strictly bounded:

- enabled only when llm.visual_prompt_enabled AND llm.enabled;
- budget counted from persisted prompt attempts (renders with
  prompt_attempted_at set) per UTC day, global + per requesting user
  (attributed through the render's observation observer);
- the attempt is reserved transactionally (prompt_attempted_at set under
  the claim) BEFORE the network call — no DB transaction spans the wait;
- strict parse of a single non-empty prompt <= 1600 chars, else template.

prompt_source closed enum:
qwen | template_disabled | template_budget | template_timeout |
template_invalid | template_transport_error.
"""
from __future__ import annotations

import inspect
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, update
from sqlalchemy.orm import Session

from app.db.models import Character, VisualObservation, VisualObservationRender

PROMPT_SOURCES = (
    "qwen",
    "template_disabled",
    "template_budget",
    "template_timeout",
    "template_invalid",
    "template_transport_error",
)

MAX_PROMPT_CHARS = 1600
QWEN_MAX_RESPONSE_CHARS = 2400
QWEN_SCHEMA_HINT = '{"prompt":"English visual description"}'

_VIEW_PHRASES = {
    "scene": "wide scene view",
    "detail": "medium detail view",
    "macro": "close-up macro view",
    "inventory": "inventory still-life view",
}


def _unwrap_snapshot(snapshot_or_bundle) -> dict:
    if isinstance(snapshot_or_bundle, dict):
        inner = snapshot_or_bundle.get("snapshot")
        if isinstance(inner, dict):
            return inner
        return snapshot_or_bundle
    return {}


def _target_phrase(target: dict) -> str:
    if not isinstance(target, dict):
        return "an unspecified subject"
    kind = target.get("kind")
    if kind == "world_object":
        parts = ["a", str(target.get("type") or "object")]
        if target.get("subtype"):
            parts.append(str(target["subtype"]))
        phrase = " ".join(parts)
        extras = []
        condition = target.get("condition")
        if isinstance(condition, int):
            extras.append(f"condition {condition} percent")
        quantity = target.get("quantity")
        if isinstance(quantity, int) and quantity > 1:
            extras.append(f"quantity {quantity}")
        visual = target.get("visual") if isinstance(target.get("visual"), dict) else {}
        if visual.get("worn"):
            extras.append("worn item")
        if visual.get("slot"):
            extras.append(f"slot {visual['slot']}")
        if target.get("ownership") == "observer":
            extras.append("owned by the observer")
        if extras:
            phrase += " (" + ", ".join(extras) + ")"
        return phrase
    if kind == "character":
        name = target.get("name") or "a character"
        extras = []
        if target.get("sex"):
            extras.append(str(target["sex"]))
        if isinstance(target.get("age"), int):
            extras.append(f"age {target['age']}")
        phrase = f"{name}"
        if extras:
            phrase += " (" + ", ".join(extras) + ")"
        looks = target.get("looks")
        if isinstance(looks, str) and looks.strip():
            phrase += f", {looks.strip()}"
        outfit = target.get("outfit")
        if isinstance(outfit, str) and outfit and outfit != "auto":
            phrase += f", outfit {outfit}"
        worn = target.get("worn")
        if isinstance(worn, list) and worn:
            worn_types = [
                str(entry.get("type")) for entry in worn
                if isinstance(entry, dict) and entry.get("type")
            ]
            if worn_types:
                phrase += ", wearing " + ", ".join(worn_types)
        return phrase
    if kind == "location":
        loc_type = target.get("type") or "location"
        loc_name = target.get("name") or ""
        return f"{loc_type} {loc_name}".strip()
    if kind == "creature":
        name = target.get("name") or "a creature"
        phrase = str(name)
        if target.get("role") == "exila" or target.get("creature_kind") == "exila":
            phrase += ", a cat concierge"
        part = target.get("surface_part")
        if part == "paw_key":
            phrase += ", with a key by its front paws"
        elif part:
            phrase += f", focusing on its {part}"
        return phrase
    if kind == "region":
        surface = target.get("surface_kind")
        if surface == "terrain":
            return "the terrain of the place"
        if surface == "water":
            return "the water"
        if surface == "sky":
            return "the sky"
        region_id = target.get("id")
        return f"a region of the scene ({region_id})" if region_id else "a region of the scene"
    return "an unspecified subject"


def _area_phrase(area: dict) -> str:
    if not isinstance(area, dict):
        return "full frame"
    kind = area.get("kind", "full")
    if kind == "full":
        return "full frame"
    if kind == "point":
        crop = area.get("crop") if isinstance(area.get("crop"), dict) else area
        cx = _pct(crop.get("x"), crop.get("w"))
        cy = _pct(crop.get("y"), crop.get("h"))
        return f"detail focus centered near {cx} percent across, {cy} percent down"
    if kind == "rect":
        x = _pct(area.get("x"), area.get("w"))
        y = _pct(area.get("y"), area.get("h"))
        return f"rectangular focus near {x} percent across, {y} percent down"
    return "full frame"


def _pct(offset, size) -> int:
    try:
        start = float(offset) if offset is not None else 0.0
        span = float(size) if size is not None else 0.0
        return int(round(max(0.0, min(10000.0, start + span / 2.0)) / 100.0))
    except (TypeError, ValueError):
        return 50


def _camera_phrase(camera: dict) -> str:
    if not isinstance(camera, dict):
        return "scene view"
    view = str(camera.get("view", "scene"))
    phrase = _VIEW_PHRASES.get(view, f"{view} view")
    yaw = camera.get("yaw")
    pitch = camera.get("pitch")
    zoom = camera.get("zoom")
    pieces = [phrase]
    if isinstance(yaw, int):
        pieces.append(f"yaw {yaw} degrees")
    if isinstance(pitch, int):
        pieces.append(f"pitch {pitch} degrees")
    if isinstance(zoom, int):
        pieces.append(f"zoom {zoom}x")
    return ", ".join(pieces)


def _action_phrase(target: dict, action: str | None) -> str:
    if isinstance(action, str) and action.strip():
        return action.strip()
    kind = target.get("kind") if isinstance(target, dict) else None
    if kind == "character":
        return "standing naturally in idle pose"
    if kind == "creature":
        return "sitting naturally in idle pose"
    if kind == "world_object":
        return "resting in place"
    return "quiet ambient moment"


def _scene_phrase(scene: dict) -> str:
    if not isinstance(scene, dict):
        return ""
    names = []
    for entry in scene.get("characters", []) or []:
        if isinstance(entry, dict) and entry.get("name"):
            names.append(str(entry["name"]))
    object_types = []
    for entry in scene.get("objects", []) or []:
        if isinstance(entry, dict) and entry.get("type"):
            object_types.append(str(entry["type"]))
    parts = []
    if names:
        parts.append("other people present: " + ", ".join(names))
    if object_types:
        parts.append("surrounding objects: " + ", ".join(object_types))
    return "; ".join(parts)


def build_template_prompt(snapshot_or_bundle, action: str | None = None) -> str:
    """Deterministic English prompt from committed snapshot facts only."""
    snapshot = _unwrap_snapshot(snapshot_or_bundle)
    environment = snapshot.get("environment") if isinstance(
        snapshot.get("environment"), dict) else {}
    target = snapshot.get("target") if isinstance(
        snapshot.get("target"), dict) else {}
    area = snapshot.get("area") if isinstance(snapshot.get("area"), dict) else {}
    camera = snapshot.get("camera") if isinstance(snapshot.get("camera"), dict) else {}
    scene = snapshot.get("scene") if isinstance(snapshot.get("scene"), dict) else {}
    lighting = environment.get("lighting") or "natural"
    weather = environment.get("weather") or "clear"
    location = environment.get("location") if isinstance(
        environment.get("location"), dict) else {}
    location_phrase = f"{location.get('type', 'location')} {location.get('name', '')}".strip()
    scene_text = _scene_phrase(scene)
    parts = [
        f"Visual observation of {_target_phrase(target)} in {location_phrase}",
        f"Focus: {_area_phrase(area)}",
        f"Camera: {_camera_phrase(camera)}",
        f"Weather: {weather}",
        f"Lighting: {lighting}",
        f"Action: {_action_phrase(target, action)}",
    ]
    if scene_text:
        parts.append(f"Scene context: {scene_text}")
    parts.append("Detailed digital illustration, natural colors, clear composition")
    return ". ".join(parts) + "."


def compose_observation_negative() -> str:
    """Guardrail negative via the existing descriptor.compose_negative."""
    from app.visual.descriptor import _PROFILE_CANONICAL_NEGATIVE, compose_negative

    return compose_negative(_PROFILE_CANONICAL_NEGATIVE)


def build_qwen_brief(snapshot_or_bundle, template_prompt: str) -> str:
    """Confirmed brief sent to Qwen: facts only, no invented details."""
    return (
        "Rewrite the confirmed visual observation facts below into ONE concise, "
        "vivid English image-generation prompt. Do not invent people, objects, "
        "locations, actions, or text. Reply with JSON exactly matching "
        '{"prompt":"English visual description"}.\n'
        f"Confirmed facts: {template_prompt}"
    )


def chosen_prompt_model(llm_config) -> str:
    configured = getattr(llm_config, "visual_prompt_model", None)
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    return str(getattr(llm_config, "model_tier2", "") or "")


def qwen_prompt_config(llm_config):
    """Copied LlmConfig for the visual-prompt call (model + timeout only)."""
    model = chosen_prompt_model(llm_config)
    return llm_config.model_copy(update={
        "model_tier1": model,
        "model_tier2": model,
        "timeout_sec": int(getattr(llm_config, "visual_prompt_timeout_sec", 20)),
    })


def parse_qwen_prompt(raw: str) -> str:
    """Strict parse: JSON object with exactly one non-empty prompt <= 1600."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("empty response")
    if len(raw) > QWEN_MAX_RESPONSE_CHARS:
        raise ValueError("response exceeds max chars")
    data = json.loads(raw)
    if not isinstance(data, dict) or set(data.keys()) != {"prompt"}:
        raise ValueError("expected a single prompt field")
    prompt = data.get("prompt")
    if not isinstance(prompt, str):
        raise ValueError("prompt must be a string")
    prompt = prompt.strip()
    if not prompt or len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError("prompt empty or too long")
    return prompt


def is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, TimeoutError):
        return True
    return "timed out" in str(exc).lower() or "timeout" in str(exc).lower()


# ---------------------------------------------------------------- budget

def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_day_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    now = now or _utc_now()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=1)


def _render_requester_user_id(
    session: Session, render_id: int
) -> int | None:
    """Attribute a render to its requesting user via the observation observer
    (earliest observation linked to the render -> observer character owner)."""
    row = (
        session.query(VisualObservation)
        .filter(VisualObservation.asset_id == render_id)
        .order_by(VisualObservation.id.asc())
        .first()
    )
    if row is None:
        return None
    observer = session.get(Character, row.observer_character_id)
    if observer is None:
        return None
    return observer.user_id


def count_prompt_attempts_global(
    session: Session, world_id: str, start: datetime, end: datetime
) -> int:
    return (
        session.query(VisualObservationRender)
        .filter(
            VisualObservationRender.world_id == world_id,
            VisualObservationRender.prompt_attempted_at.isnot(None),
            VisualObservationRender.prompt_attempted_at >= start,
            VisualObservationRender.prompt_attempted_at < end,
        )
        .count()
    )


def count_prompt_attempts_for_user(
    session: Session, world_id: str, user_id: int | None,
    start: datetime, end: datetime,
) -> int:
    if user_id is None:
        return 0
    view = (
        session.query(func.count(func.distinct(VisualObservationRender.id)))
        .select_from(VisualObservationRender)
        .join(
            VisualObservation,
            VisualObservation.asset_id == VisualObservationRender.id,
        )
        .join(
            Character,
            Character.id == VisualObservation.observer_character_id,
        )
        .filter(
            VisualObservationRender.world_id == world_id,
            VisualObservationRender.prompt_attempted_at.isnot(None),
            VisualObservationRender.prompt_attempted_at >= start,
            VisualObservationRender.prompt_attempted_at < end,
            Character.user_id == user_id,
        )
    )
    return int(view.scalar() or 0)


def reserve_prompt_attempt(
    session: Session,
    render_id: int,
    claim_token: str,
    settings,
    *,
    now: datetime | None = None,
) -> dict:
    """Prompt-attempt reservation (no network here).

    Returns {"eligible", "allow_qwen", "prompt_source", "model", "claim_lost"}.

    Single-consumer assumption: writers are serialized by the observation
    consumer's claim loop, not by a cross-process lock. Setting
    prompt_attempted_at happens under the claim token; immediately after the
    conditional UPDATE the UTC-day global + per-user counts are re-read in
    the same transaction and, if the limit was exceeded by a concurrent
    attempt, this attempt is cleared under the same claim guard and the
    caller falls back to template_budget. The surviving write is committed
    before the caller makes the Qwen network call.
    """
    llm = settings.llm
    if not (getattr(llm, "visual_prompt_enabled", False)
            and getattr(llm, "enabled", False)):
        return {
            "eligible": False,
            "allow_qwen": False,
            "prompt_source": "template_disabled",
            "model": None,
            "claim_lost": False,
        }
    row = (
        session.query(VisualObservationRender)
        .populate_existing()
        .filter_by(id=render_id)
        .one_or_none()
    )
    if (
        row is None
        or row.status != "pending"
        or not claim_token
        or row.claim_token != claim_token
    ):
        return {
            "eligible": True,
            "allow_qwen": False,
            "prompt_source": None,
            "model": None,
            "claim_lost": True,
        }
    model = chosen_prompt_model(llm)
    if row.prompt_attempted_at is not None:
        # Attempt already persisted earlier (retry path): budget counted.
        return {
            "eligible": True,
            "allow_qwen": True,
            "prompt_source": None,
            "model": model,
            "claim_lost": False,
        }
    now = now or _utc_now()
    start, end = utc_day_bounds(now)
    world_id = row.world_id
    user_id = _render_requester_user_id(session, render_id)
    global_count = count_prompt_attempts_global(session, world_id, start, end)
    user_count = count_prompt_attempts_for_user(
        session, world_id, user_id, start, end)
    global_limit = int(getattr(llm, "visual_prompt_max_per_day", 0))
    user_limit = int(getattr(llm, "visual_prompt_max_per_user_per_day", 0))
    if global_count >= global_limit or user_count >= user_limit:
        return {
            "eligible": True,
            "allow_qwen": False,
            "prompt_source": "template_budget",
            "model": None,
            "claim_lost": False,
        }
    result = session.execute(
        update(VisualObservationRender)
        .where(
            VisualObservationRender.id == render_id,
            VisualObservationRender.status == "pending",
            VisualObservationRender.claim_token == claim_token,
            VisualObservationRender.prompt_attempted_at.is_(None),
        )
        .values(prompt_attempted_at=now, updated_at=now)
    )
    if result.rowcount != 1:
        session.rollback()
        return {
            "eligible": True,
            "allow_qwen": False,
            "prompt_source": None,
            "model": None,
            "claim_lost": True,
        }
    # Re-check after the write (same transaction): a concurrent attempt may
    # have crossed the day limit between the pre-count and our UPDATE. The
    # post-count includes our own row; over-limit clears it under the same
    # claim guard and falls back to the deterministic template.
    global_after = count_prompt_attempts_global(
        session, world_id, start, end)
    user_after = count_prompt_attempts_for_user(
        session, world_id, user_id, start, end)
    if global_after > global_limit or user_after > user_limit:
        session.execute(
            update(VisualObservationRender)
            .where(
                VisualObservationRender.id == render_id,
                VisualObservationRender.status == "pending",
                VisualObservationRender.claim_token == claim_token,
                VisualObservationRender.prompt_attempted_at == now,
            )
            .values(prompt_attempted_at=None, updated_at=now)
        )
        session.commit()
        return {
            "eligible": True,
            "allow_qwen": False,
            "prompt_source": "template_budget",
            "model": None,
            "claim_lost": False,
        }
    session.commit()
    return {
        "eligible": True,
        "allow_qwen": True,
        "prompt_source": None,
        "model": model,
        "claim_lost": False,
    }


# ---------------------------------------------------------------- qwen call

def _complete_with_bound(transport, prompt: str, schema_hint: str,
                         max_chars: int) -> str:
    try:
        params = inspect.signature(transport.complete).parameters
    except (TypeError, ValueError):
        params = {}
    if "max_chars" in params:
        return transport.complete(prompt, schema_hint, max_chars=max_chars)
    return transport.complete(prompt, schema_hint)


def run_prompt(
    snapshot_or_bundle,
    settings,
    *,
    allow_qwen: bool,
    deny_source: str | None,
    llm_transport_factory=None,
) -> tuple[str, str, str, str | None]:
    """Return (prompt, negative, prompt_source, prompt_model).

    Pure network-call helper: the caller has already reserved the budget.
    No DB access; transport errors map to closed prompt_source values.
    """
    template_prompt = build_template_prompt(snapshot_or_bundle)
    negative = compose_observation_negative()
    if not allow_qwen:
        source = deny_source if deny_source in PROMPT_SOURCES else "template_disabled"
        return template_prompt, negative, source, None

    llm_config = qwen_prompt_config(settings.llm)
    if llm_transport_factory is not None:
        transport = llm_transport_factory(llm_config)
    else:
        from app.ai.transports import build_transport

        transport = build_transport(llm_config)
    model = chosen_prompt_model(settings.llm)
    brief = build_qwen_brief(snapshot_or_bundle, template_prompt)
    try:
        raw = _complete_with_bound(
            transport, brief, QWEN_SCHEMA_HINT, QWEN_MAX_RESPONSE_CHARS)
    except Exception as exc:  # closed classification only, never raw error
        source = (
            "template_timeout" if is_timeout_error(exc)
            else "template_transport_error"
        )
        return template_prompt, negative, source, None
    try:
        prompt = parse_qwen_prompt(raw)
    except (ValueError, TypeError, json.JSONDecodeError):
        return template_prompt, negative, "template_invalid", None
    return prompt, negative, "qwen", model
