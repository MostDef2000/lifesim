"""#472 visual memory PR-3B: bounded off-loop observation render consumer.

Mirrors the planning consumer (app/ai/worker.py): one daemon thread started
in the app lifespan ONLY when visual.observations_enabled, own sessions per
step, never called from the tick loop. The worker writes ONLY the
observation subsystem (visual_observation_renders / visual_observations
files) — never simulation state, never a public WorldEvent.

Loop: claim pending render with a claim window -> release the transaction ->
resolve prompt (frozen on retry, else template/optional Qwen with budget
reservation) -> prepare reference (parent crop > source crop > target
canonical ref > none) -> FLUX via transports -> validate PNG -> atomic
store -> finalize_render CAS with provenance. No DB transaction spans a
network wait.
"""
from __future__ import annotations

import base64
import hashlib
import inspect
import io
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone

from PIL import Image
from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from app.db.models import (
    VisualAsset,
    VisualObservation,
    VisualObservationRender,
)
from app.visual.observation_prompt import (
    PROMPT_SOURCES,
    compose_observation_negative,
    is_timeout_error,
    reserve_prompt_attempt,
    run_prompt,
)
from app.visual.observation_snapshot import seed_from_dedupe
from app.visual.observations import (
    RENDER_ERROR_CODES,
    claim_render,
    fail_render,
    finalize_render,
)
from app.visual.store import AssetStore

logger = logging.getLogger("vl1.visual")

OBSERVATION_WAKE = threading.Event()
OBSERVATION_CONSUMER_POLL_SECONDS = 2.0

# PR-3B extends the 3A render error vocabulary with two worker-only terminal
# codes (reference_missing: a required reference file was unreadable;
# interrupted: startup recovery of a claim-window-expired claim). observations.py is
# outside this PR's allowed paths, so the worker keeps the closed extended
# enum locally and writes those two codes through its own claim-fenced CAS
# helper; the 3A service still validates its original RENDER_ERROR_CODES.
WORKER_ERROR_CODES = frozenset(RENDER_ERROR_CODES | {
    "reference_missing",
    "interrupted",
})

_REFERENCE_MAX_SIDE = 1024
_REFERENCE_MAX_PIXELS = 24_000_000
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class _ReferenceMissing(Exception):
    """A required reference (parent/source/canonical) could not be read."""


def _now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def wake_observation_consumer() -> None:
    """Post-commit wakeup hook (routes call after reserving a pending render)."""
    OBSERVATION_WAKE.set()


def observation_visual_config(visual_settings):
    """Copied VisualConfig for observation renders (never portrait LoRA)."""
    return visual_settings.model_copy(update={
        "model": visual_settings.observation_model,
        "lora": visual_settings.observation_lora,
        "image_size": visual_settings.observation_image_size,
        "timeout_sec": float(visual_settings.observation_timeout_sec),
    })


def _merge_provenance(current, patch) -> dict:
    merged = dict(current) if isinstance(current, dict) else {}
    if patch:
        merged.update(patch)
    return merged


def _mark_unavailable_ext(
    session: Session,
    render_id: int,
    claim_token: str | None,
    error_code: str,
    provenance_patch: dict | None = None,
) -> bool:
    """Claim-fenced unavailable transition with the extended closed enum.

    Mirrors observations.mark_unavailable (which validates only the 3A
    RENDER_ERROR_CODES and therefore cannot carry reference_missing /
    interrupted without touching observations.py).
    """
    if error_code not in WORKER_ERROR_CODES:
        raise ValueError(f"unknown observation error_code: {error_code!r}")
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


def _merge_provenance_under_claim(
    session: Session, render_id: int, claim_token: str, patch: dict
) -> bool:
    row = (
        session.query(VisualObservationRender)
        .populate_existing()
        .filter(
            VisualObservationRender.id == render_id,
            VisualObservationRender.status == "pending",
            VisualObservationRender.claim_token == claim_token,
        )
        .one_or_none()
    )
    if row is None:
        session.rollback()
        return False
    merged = _merge_provenance(row.provenance, patch)
    now = _now_utc()
    result = session.execute(
        update(VisualObservationRender)
        .where(
            VisualObservationRender.id == render_id,
            VisualObservationRender.status == "pending",
            VisualObservationRender.claim_token == claim_token,
        )
        .values(provenance=merged, updated_at=now)
    )
    ok = result.rowcount == 1
    if ok:
        session.commit()
    else:
        session.rollback()
    return ok


# ---------------------------------------------------------------- transport

def _call_transport(transport, prompt: str, seed: int, size: str,
                    negative: str, reference_b64: str | None):
    """Call generate_with_metadata when present, else legacy generate.

    Compat discipline mirrors visual_routes._transport_generate: each
    trailing keyword rides only when the target signature declares it.
    """
    method = getattr(transport, "generate_with_metadata", None)
    fn = method if callable(method) else transport.generate
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        params = {}
    kwargs: dict = {}
    if "negative" in params:
        kwargs["negative"] = negative
    if "reference_b64" in params:
        kwargs["reference_b64"] = reference_b64
    result = fn(prompt, seed, size, **kwargs)
    if callable(method) and isinstance(result, tuple) and len(result) == 2:
        body, metadata = result
        return body, metadata if isinstance(metadata, dict) else {}
    return result, {}


# ---------------------------------------------------------------- references

def _legacy_source_asset_id(snapshot: dict) -> int | None:
    refs = snapshot.get("references") if isinstance(snapshot, dict) else None
    if not isinstance(refs, list):
        return None
    for entry in refs:
        if not isinstance(entry, dict):
            continue
        if entry.get("kind") != "legacy_source":
            continue
        raw = entry.get("asset_id")
        if isinstance(raw, bool):
            continue
        if isinstance(raw, int):
            return raw
        if isinstance(raw, str) and raw.strip().isdigit():
            return int(raw.strip())
    return None


def _open_image(data: bytes) -> Image.Image:
    if not isinstance(data, (bytes, bytearray)) or not bytes(data).strip():
        raise ValueError("empty reference")
    with Image.open(io.BytesIO(data)) as img:
        img.verify()
    with Image.open(io.BytesIO(data)) as img:
        if img.width <= 0 or img.height <= 0:
            raise ValueError("invalid reference dimensions")
        if img.width * img.height > _REFERENCE_MAX_PIXELS:
            raise ValueError("reference too large")
        img.load()
        return img.convert("RGB")


def _area_box(area, width: int, height: int) -> tuple[int, int, int, int]:
    if not isinstance(area, dict) or area.get("kind", "full") == "full":
        return (0, 0, width, height)
    if area.get("kind") == "point" and isinstance(area.get("crop"), dict):
        rect = area["crop"]
    else:
        rect = area

    def _coord(value, total: int) -> int:
        number = float(value)
        return max(0, min(total, int(round(number * total / 10000.0))))

    x = _coord(rect.get("x", 0), width)
    y = _coord(rect.get("y", 0), height)
    raw_w = float(rect.get("w", 10000))
    raw_h = float(rect.get("h", 10000))
    x2 = _coord(float(rect.get("x", 0)) + raw_w, width)
    y2 = _coord(float(rect.get("y", 0)) + raw_h, height)
    if x2 <= x:
        x2 = min(width, x + 1)
    if y2 <= y:
        y2 = min(height, y + 1)
    if x >= x2 or y >= y2:
        raise ValueError("empty crop")
    return (x, y, x2, y2)


def _bounded_png(img: Image.Image) -> bytes:
    width, height = img.size
    longest = max(width, height)
    if longest > _REFERENCE_MAX_SIDE:
        scale = _REFERENCE_MAX_SIDE / float(longest)
        new_size = (max(1, int(round(width * scale))),
                    max(1, int(round(height * scale))))
        img = img.resize(new_size, Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _decode_png(data: bytes) -> tuple[int, int]:
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("empty image")
    raw = bytes(data)
    if not raw.startswith(_PNG_MAGIC):
        raise ValueError("not a PNG")
    with Image.open(io.BytesIO(raw)) as img:
        img.verify()
    with Image.open(io.BytesIO(raw)) as img:
        if img.width <= 0 or img.height <= 0:
            raise ValueError("invalid dimensions")
        if img.width * img.height > _REFERENCE_MAX_PIXELS:
            raise ValueError("image too large")
        img.load()
        return img.width, img.height


# ---------------------------------------------------------------- consumer

class ObservationConsumer:
    """Bounded off-loop observation render consumer (lifespan-owned).

    Single-process assumptions: the in-process wake event and the consumer
    thread are process-local; the DB claim-token CAS in observations.py
    keeps multi-process/multi-worker safe (a stale claim is fenced).
    """

    def __init__(self, settings, session_factory, *,
                 flux_transport_factory=None, llm_transport_factory=None):
        self._settings = settings
        self._session_factory = session_factory
        self._world_id = settings.world.world_id
        self._store = AssetStore(settings.visual)
        self._flux_transport_factory = flux_transport_factory
        self._llm_transport_factory = llm_transport_factory
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="vl1-observation-consumer", daemon=True,
        )

    def start(self) -> "ObservationConsumer":
        self._thread.start()
        return self

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        OBSERVATION_WAKE.set()
        if self._thread.is_alive():
            self._thread.join(timeout)

    # ---- loop
    def _run(self) -> None:
        try:
            self._recover_interrupted_claims()
        except Exception:
            logger.exception("observation consumer startup recovery failed")
        while not self._stop.is_set():
            OBSERVATION_WAKE.clear()
            worked = False
            try:
                worked = self._step()
            except Exception:
                logger.exception("observation consumer step failed; continuing")
            if self._stop.is_set():
                break
            if not worked:
                OBSERVATION_WAKE.wait(timeout=OBSERVATION_CONSUMER_POLL_SECONDS)

    def _recover_interrupted_claims(self) -> None:
        claim_window = int(
            self._settings.visual.observation_claim_window_sec)
        cutoff = _now_utc() - timedelta(seconds=claim_window)
        with self._session_factory() as session:
            rows = (
                session.query(VisualObservationRender)
                .filter(
                    VisualObservationRender.world_id == self._world_id,
                    VisualObservationRender.status == "pending",
                    VisualObservationRender.claim_token.isnot(None),
                    VisualObservationRender.claimed_at.isnot(None),
                    VisualObservationRender.claimed_at <= cutoff,
                )
                .all()
            )
            for row in rows:
                _mark_unavailable_ext(
                    session, row.id, row.claim_token, "interrupted",
                    {"completed_at": _now_utc().isoformat()},
                )

    def _claim_next(self) -> tuple[int, str] | None:
        claim_window = int(
            self._settings.visual.observation_claim_window_sec)
        with self._session_factory() as session:
            cutoff = _now_utc() - timedelta(seconds=claim_window)
            row = (
                session.query(VisualObservationRender.id)
                .filter(
                    VisualObservationRender.world_id == self._world_id,
                    VisualObservationRender.status == "pending",
                    or_(
                        VisualObservationRender.claim_token.is_(None),
                        VisualObservationRender.claimed_at.is_(None),
                        VisualObservationRender.claimed_at <= cutoff,
                    ),
                )
                .order_by(VisualObservationRender.id.asc())
                .first()
            )
            if row is None:
                return None
            render_id = int(row[0])
            token = claim_render(session, render_id, claim_window)
            if not token:
                return None
            return render_id, token

    def _step(self) -> bool:
        claimed = self._claim_next()
        if claimed is None:
            return False
        render_id, token = claimed
        try:
            self._process_claimed(render_id, token)
        except Exception:
            logger.exception(
                "observation worker render %s failed unexpectedly", render_id)
            self._fail_safely(render_id, token)
        return True

    def _fail_safely(self, render_id: int, token: str) -> None:
        try:
            with self._session_factory() as session:
                fail_render(
                    session, render_id, token, "unknown",
                    {"completed_at": _now_utc().isoformat()},
                )
        except Exception:
            logger.exception(
                "observation worker could not fail render %s", render_id)

    # ---- processing
    def _resolve_flux_transport(self):
        if self._flux_transport_factory is not None:
            return self._flux_transport_factory()
        from app.visual.transports import build_transport

        return build_transport(observation_visual_config(self._settings.visual))

    def _process_claimed(self, render_id: int, token: str) -> None:
        started_at = _now_utc()
        with self._session_factory() as session:
            render = session.get(VisualObservationRender, render_id)
            if (
                render is None
                or render.status != "pending"
                or render.claim_token != token
            ):
                return
            snapshot = dict(render.snapshot or {})
            provenance = dict(render.provenance or {})
            world_id = render.world_id
            dedupe_key = render.dedupe_key
            visible_state_hash = render.visible_state_hash

        visual = self._settings.visual
        seed_raw = provenance.get("seed")
        if isinstance(seed_raw, bool) or not isinstance(seed_raw, int):
            seed = seed_from_dedupe(dedupe_key)
        else:
            seed = seed_raw

        frozen = provenance.get("prompt")
        has_frozen = isinstance(frozen, str) and bool(frozen.strip())

        if has_frozen:
            prompt = frozen
            negative_raw = provenance.get("negative")
            negative = (
                negative_raw if isinstance(negative_raw, str)
                else compose_observation_negative()
            )
            source_raw = provenance.get("prompt_source")
            source = (
                source_raw if source_raw in PROMPT_SOURCES
                else "template_disabled"
            )
            prompt_model = provenance.get("prompt_model")
        else:
            with self._session_factory() as session:
                decision = reserve_prompt_attempt(
                    session, render_id, token, self._settings)
            if decision.get("claim_lost"):
                return
            prompt, negative, source, prompt_model = run_prompt(
                snapshot,
                self._settings,
                allow_qwen=bool(decision.get("allow_qwen")),
                deny_source=decision.get("prompt_source"),
                llm_transport_factory=self._llm_transport_factory,
            )

        target = snapshot.get("target") if isinstance(
            snapshot.get("target"), dict) else {}
        description = {
            "contract": snapshot.get("contract"),
            "world_id": world_id,
            "dedupe_key": dedupe_key,
            "visible_state_hash": visible_state_hash,
            "target": {
                "kind": target.get("kind"),
                "id": target.get("id"),
            },
        }
        # Persist the final prompt + negative (and static provenance) BEFORE
        # any reference work / FLUX call so an explicit retry reuses them and
        # never calls Qwen a second time.
        static_patch = {
            "schema": 1,
            "description": description,
            "prompt_source": source,
            "prompt_model": prompt_model,
            "prompt": prompt,
            "negative": negative,
            "seed": seed,
            "requested_model": visual.observation_model,
            "requested_size": visual.observation_image_size,
            "started_at": started_at.isoformat(),
        }
        with self._session_factory() as session:
            if not _merge_provenance_under_claim(
                session, render_id, token, static_patch
            ):
                return

        # Reference selection (parent crop > source crop > canonical > none).
        try:
            reference_b64, references = self._prepare_reference(
                snapshot, provenance)
        except _ReferenceMissing:
            with self._session_factory() as session:
                _mark_unavailable_ext(
                    session, render_id, token, "reference_missing",
                    {"completed_at": _now_utc().isoformat()},
                )
            return
        with self._session_factory() as session:
            if not _merge_provenance_under_claim(
                session, render_id, token, {"references": references}
            ):
                return

        # FLUX call with NO open DB transaction around the network wait.
        try:
            transport = self._resolve_flux_transport()
            body, metadata = _call_transport(
                transport, prompt, seed, visual.observation_image_size,
                negative, reference_b64,
            )
        except Exception as exc:
            code = "timeout" if is_timeout_error(exc) else "transport_error"
            self._finish_failed(render_id, token, code)
            return

        max_bytes = int(visual.observation_max_result_bytes)
        if not isinstance(body, (bytes, bytearray)):
            self._finish_failed(render_id, token, "invalid_output")
            return
        body = bytes(body)
        if len(body) > max_bytes:
            self._finish_failed(render_id, token, "too_large")
            return
        try:
            width, height = _decode_png(body)
        except Exception:
            self._finish_failed(render_id, token, "invalid_output")
            return

        file_token = uuid.uuid4().hex
        try:
            relative = self._store.save_observation_png(file_token, body)
        except (OSError, ValueError):
            self._finish_failed(render_id, token, "storage_error")
            return

        digest = hashlib.sha256(body).hexdigest()
        completed_at = _now_utc().isoformat()
        if not isinstance(metadata, dict):
            metadata = {}
        workflow_reported = bool(metadata)
        workflow_version = metadata.get("workflow_version") or "unknown"
        workflow_kind = metadata.get("workflow_kind") or None
        effective_model = metadata.get("effective_model") or None
        if metadata.get("lora") is not None:
            lora = metadata.get("lora")
        else:
            lora = visual.observation_lora or None
        final_patch = {
            "effective_model": effective_model,
            "lora": lora,
            "workflow_kind": workflow_kind,
            "workflow_version": workflow_version,
            "workflow_reported": workflow_reported,
            "completed_at": completed_at,
            "result": {
                "sha256": digest,
                "width": width,
                "height": height,
                "size_bytes": len(body),
            },
        }
        with self._session_factory() as session:
            ok = finalize_render(
                session, render_id, token, relative, digest, len(body),
                final_patch,
            )
        if not ok:
            try:
                self._store.remove(relative)
            except (OSError, ValueError):
                pass

    def _finish_failed(self, render_id: int, token: str, error_code: str) -> None:
        with self._session_factory() as session:
            fail_render(
                session, render_id, token, error_code,
                {"completed_at": _now_utc().isoformat()},
            )

    def _prepare_reference(self, snapshot: dict, provenance: dict):
        area = snapshot.get("area") if isinstance(
            snapshot.get("area"), dict) else {}
        target = snapshot.get("target") if isinstance(
            snapshot.get("target"), dict) else {}

        parent_id = provenance.get("parent_observation_id")
        if parent_id is None:
            lineage = snapshot.get("lineage")
            if isinstance(lineage, dict):
                parent_id = lineage.get("parent_observation_id")
        if isinstance(parent_id, str) and parent_id.strip().isdigit():
            parent_id = int(parent_id.strip())
        if isinstance(parent_id, bool) or not isinstance(parent_id, int):
            parent_id = None

        source_asset_id = _legacy_source_asset_id(snapshot)
        canonical_id = None
        if target.get("kind") == "character":
            raw_canonical = target.get("canonical_asset_id")
            if isinstance(raw_canonical, bool):
                raw_canonical = None
            if isinstance(raw_canonical, str) and raw_canonical.strip().isdigit():
                raw_canonical = int(raw_canonical.strip())
            if isinstance(raw_canonical, int):
                canonical_id = raw_canonical

        candidates: list[tuple[str, str]] = []
        with self._session_factory() as session:
            if parent_id is not None:
                parent = session.get(VisualObservation, parent_id)
                if parent is None:
                    raise _ReferenceMissing
                parent_render = session.get(
                    VisualObservationRender, parent.asset_id)
                if (
                    parent_render is None
                    or parent_render.status != "ready"
                    or not parent_render.storage_path
                ):
                    raise _ReferenceMissing
                candidates.append(("parent_crop", parent_render.storage_path))
            if source_asset_id is not None:
                asset = session.get(VisualAsset, source_asset_id)
                if asset is None:
                    raise _ReferenceMissing
                # Review fix (TOCTOU): re-verify legacy source ownership at
                # processing time. Scene assets carry character_id NULL; an
                # own canonical portrait carries the observer character id.
                # Any other character link is rejected before reading bytes.
                observer_id = provenance.get("observer_character_id")
                if asset.character_id is not None and (
                    not isinstance(observer_id, str)
                    or asset.character_id != observer_id
                ):
                    raise _ReferenceMissing
                candidates.append(("legacy_source", asset.storage_path))
            if canonical_id is not None:
                asset = session.get(VisualAsset, canonical_id)
                if asset is None:
                    raise _ReferenceMissing
                candidates.append(("canonical_portrait", asset.storage_path))

        if not candidates:
            return None, []

        chosen_kind, chosen_path = candidates[0]
        try:
            source_bytes = self._store.read(chosen_path)
        except (OSError, ValueError):
            raise _ReferenceMissing
        version = hashlib.sha256(source_bytes).hexdigest()
        try:
            img = _open_image(source_bytes)
            if chosen_kind == "canonical_portrait":
                processed = _bounded_png(img)
            else:
                box = _area_box(area, img.width, img.height)
                processed = _bounded_png(img.crop(box))
        except Exception:
            raise _ReferenceMissing
        reference_b64 = base64.b64encode(processed).decode("ascii")
        references = [{
            "kind": chosen_kind,
            "version": version,
            "consumed": True,
        }]
        for kind, path in candidates[1:]:
            try:
                other_bytes = self._store.read(path)
            except (OSError, ValueError):
                continue
            references.append({
                "kind": kind,
                "version": hashlib.sha256(other_bytes).hexdigest(),
                "consumed": False,
            })
        return reference_b64, references


def start_observation_consumer(
    settings, session_factory, *,
    flux_transport_factory=None, llm_transport_factory=None,
) -> ObservationConsumer:
    """Spawn the bounded off-loop observation consumer (lifespan startup)."""
    return ObservationConsumer(
        settings, session_factory,
        flux_transport_factory=flux_transport_factory,
        llm_transport_factory=llm_transport_factory,
    ).start()
