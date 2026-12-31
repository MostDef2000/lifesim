"""#472 visual memory PR-3B: observation API routes.

Registered from create_app alongside visual routes. Every route is gated by
settings.visual.observations_enabled (503). Owner scoping is by the observer
character's owning user; foreign observations/characters answer 404 (single)
or 403 (owned-character listing) without leaking content.

NOTE: no `from __future__ import annotations` — it breaks FastAPI resolution
of the locally-defined Pydantic models (same trap as app.py/visual_routes.py).
"""
import collections
import hashlib
import math
import re
import threading
import time
from datetime import datetime, timezone

from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.config.config import Settings

_OBSERVED_WINDOW_SEC = 60.0
_RPM_HITS: dict = {}
_RPM_GUARD = threading.Lock()


def _now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(value):
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def register_observation_routes(
    app, settings: Settings, session_factory: sessionmaker
) -> None:
    from fastapi import Depends, HTTPException, Response
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel, ConfigDict

    from app.db.models import (
        Character,
        VisualAsset,
        VisualObservation,
        VisualObservationRender,
    )
    from app.visual.observation_snapshot import VisibilityRefusal, build_snapshot
    from app.visual.observations import (
        compute_staleness,
        reserve_observation,
    )
    from app.visual.store import AssetStore

    current_user = app.state.current_user
    db = app.state.db
    visual_settings = settings.visual
    world_id = settings.world.world_id
    store = AssetStore(visual_settings)

    def gate() -> None:
        if not visual_settings.observations_enabled:
            raise HTTPException(status_code=503, detail="observations disabled")

    def consumer_available() -> bool:
        # Seam: lifespan sets app.state.observation_consumer when the worker
        # is started (observations_enabled); tests may inject any object.
        return getattr(app.state, "observation_consumer", None) is not None

    def wake_worker() -> None:
        try:
            from app.visual.observation_worker import wake_observation_consumer

            wake_observation_consumer()
        except Exception:
            pass

    # ---------------- Pydantic request models (strict + extra=forbid)
    class TargetIn(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        kind: str
        id: int | str | None = None

    class AreaIn(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        kind: str = "full"
        x: int | float | None = None
        y: int | float | None = None
        w: int | float | None = None
        h: int | float | None = None

    class CameraIn(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        view: str = "scene"
        yaw: int | float | None = None
        pitch: int | float | None = None
        zoom: int | float | None = None

    # #491 lens<->3D geometry (all optional; legacy bodies unchanged).
    class AnchorOffsetIn(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        dx: int | float
        dy: int | float
        dz: int | float

    class Vec3In(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        x: int | float
        y: int | float
        z: int | float

    class Camera3dIn(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        position: Vec3In
        target: Vec3In
        fov: int | float | None = None

    class ViewportIn(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        w: int | float
        h: int | float

    class ObservationIn(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        observer_character_id: str
        target: TargetIn
        area: AreaIn
        camera: CameraIn
        parent_observation_id: int | None = None
        source_asset_id: int | None = None
        clarification: str | None = None
        retry: bool = False
        anchor_offset: AnchorOffsetIn | None = None
        surface_kind: str | None = None
        surface_part: str | None = None
        depth: int | float | None = None
        camera3d: Camera3dIn | None = None
        viewport: ViewportIn | None = None
        parent_location_id: int | None = None
        entity_version: str | None = None

    # ---------------- validation helpers
    _TARGET_KINDS = ("world_object", "character", "location", "region", "creature")
    _DECIMAL_RE = re.compile(r"^[0-9]+$")

    def _validate_target(target: TargetIn):
        kind = target.kind
        if kind not in _TARGET_KINDS:
            raise HTTPException(status_code=422, detail="invalid target kind")
        raw_id = target.id
        if kind in ("world_object", "location"):
            if raw_id is None:
                raise HTTPException(
                    status_code=422, detail="target id is required")
            if isinstance(raw_id, bool):
                raise HTTPException(
                    status_code=422, detail="target id must be a decimal id")
            if isinstance(raw_id, int):
                if raw_id < 0:
                    raise HTTPException(
                        status_code=422, detail="target id must be a decimal id")
                return kind, raw_id
            if isinstance(raw_id, str):
                text = raw_id.strip()
                if not _DECIMAL_RE.match(text):
                    raise HTTPException(
                        status_code=422, detail="target id must be a decimal id")
                return kind, int(text)
            raise HTTPException(
                status_code=422, detail="target id must be a decimal id")
        if kind in ("character", "creature"):
            if raw_id is None:
                raise HTTPException(
                    status_code=422, detail="target id is required")
            if isinstance(raw_id, bool):
                raise HTTPException(
                    status_code=422, detail="target id must be a string id")
            if isinstance(raw_id, int):
                if raw_id < 0:
                    raise HTTPException(
                        status_code=422, detail="target id must be a string id")
                return kind, str(raw_id)
            if isinstance(raw_id, str):
                text = raw_id.strip()
                if not text:
                    raise HTTPException(
                        status_code=422, detail="target id is required")
                return kind, text
            raise HTTPException(
                status_code=422, detail="target id must be a string id")
        # region: id optional
        if raw_id is None:
            return kind, None
        if isinstance(raw_id, bool):
            raise HTTPException(
                status_code=422, detail="target id must be a string id")
        if isinstance(raw_id, int):
            if raw_id < 0:
                raise HTTPException(
                    status_code=422, detail="target id must be a string id")
            return kind, str(raw_id)
        if isinstance(raw_id, str):
            text = raw_id.strip()
            if not text:
                raise HTTPException(
                    status_code=422, detail="target id must not be empty")
            return kind, text
        raise HTTPException(
            status_code=422, detail="target id must be a string id")

    def _observer_or_error(session: Session, request_user, observer_id: str):
        if not isinstance(observer_id, str) or not observer_id.strip():
            raise HTTPException(
                status_code=422, detail="observer_character_id is required")
        observer = session.get(Character, observer_id)
        if observer is None or observer.world_id != world_id:
            raise HTTPException(status_code=404, detail="observer not found")
        if observer.user_id != request_user.id:
            raise HTTPException(status_code=403, detail="not your character")
        return observer

    def _resolve_parent_observation(
        session: Session, observer, parent_id: int
    ):
        parent = session.get(VisualObservation, parent_id)
        if (
            parent is None
            or parent.world_id != world_id
            or parent.observer_character_id != observer.id
        ):
            raise HTTPException(
                status_code=404, detail="parent observation not found")
        parent_render = session.get(VisualObservationRender, parent.asset_id)
        if parent_render is None or parent_render.status != "ready":
            raise HTTPException(
                status_code=409, detail="parent observation not ready")
        return parent

    def _resolve_source_asset(
        session: Session, request_user, observer, source_asset_id: int
    ):
        asset = session.get(VisualAsset, source_asset_id)
        if asset is None or asset.world_id != world_id:
            raise HTTPException(
                status_code=404, detail="source asset not accessible")
        # #193 R1: a player-linked legacy asset is readable only by its owner.
        if asset.character_id is not None:
            linked = session.get(Character, asset.character_id)
            if (
                linked is not None
                and linked.user_id is not None
                and linked.user_id != request_user.id
            ):
                raise HTTPException(
                    status_code=404, detail="source asset not accessible")
        is_own_canonical = (
            asset.asset_type == "portrait"
            and bool(asset.canonical)
            and asset.character_id == observer.id
        )
        is_current_scene = (
            asset.asset_type == "scene"
            and asset.location_id is not None
            and str(asset.location_id) == str(observer.location_id)
        )
        if not (is_own_canonical or is_current_scene):
            raise HTTPException(
                status_code=404, detail="source asset not accessible")
        try:
            data = store.read(asset.storage_path)
        except (OSError, ValueError):
            raise HTTPException(
                status_code=404, detail="source asset file missing")
        digest = hashlib.sha256(data).hexdigest()
        return asset, digest

    # ---------------- admission (new generation only)
    def _user_pending_render_count(session: Session, user_id: int) -> int:
        subq = (
            session.query(VisualObservationRender.id)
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
                VisualObservationRender.status == "pending",
                Character.user_id == user_id,
            )
            .distinct()
        )
        return int(
            session.query(func.count()).select_from(subq.subquery()).scalar()
            or 0
        )

    def _user_observation_bytes(session: Session, user_id: int) -> int:
        rows = (
            session.query(
                VisualObservationRender.id,
                VisualObservationRender.size_bytes,
                VisualObservation.fragment_path,
            )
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
                VisualObservation.world_id == world_id,
                Character.user_id == user_id,
            )
            .all()
        )
        total = 0
        seen_renders: set = set()
        seen_fragments: set = set()
        for render_id, size_bytes, fragment_path in rows:
            if render_id not in seen_renders:
                seen_renders.add(render_id)
                if (
                    isinstance(size_bytes, int)
                    and not isinstance(size_bytes, bool)
                    and size_bytes > 0
                ):
                    total += size_bytes
            if fragment_path and fragment_path not in seen_fragments:
                seen_fragments.add(fragment_path)
                try:
                    total += len(store.read(fragment_path))
                except (OSError, ValueError):
                    pass
        return total

    def _admit_new_generation(session: Session, request_user, observer) -> None:
        now_mono = time.monotonic()
        rpm = int(visual_settings.observation_rpm)
        retry_after = None
        with _RPM_GUARD:
            bucket = _RPM_HITS.setdefault(request_user.id, collections.deque())
            while bucket and now_mono - bucket[0] > _OBSERVED_WINDOW_SEC:
                bucket.popleft()
            if rpm <= 0 or len(bucket) >= rpm:
                if bucket:
                    wait = _OBSERVED_WINDOW_SEC - (now_mono - bucket[0])
                else:
                    wait = _OBSERVED_WINDOW_SEC
                retry_after = max(1, int(math.ceil(wait)))
            else:
                bucket.append(now_mono)
        if retry_after is not None:
            raise HTTPException(
                status_code=429,
                detail="observation rate limit exceeded",
                headers={"Retry-After": str(retry_after)},
            )
        # The rpm timestamp is already consumed here; subsequent queue/quota
        # rejections still return 429 (never evict).
        pending_global = (
            session.query(VisualObservationRender)
            .filter(
                VisualObservationRender.world_id == world_id,
                VisualObservationRender.status == "pending",
            )
            .count()
        )
        if pending_global >= int(visual_settings.observation_max_pending):
            raise HTTPException(
                status_code=429,
                detail="observation queue full",
                headers={"Retry-After": "30"},
            )
        pending_user = _user_pending_render_count(session, request_user.id)
        if pending_user >= int(
            visual_settings.observation_max_pending_per_user
        ):
            raise HTTPException(
                status_code=429,
                detail="observation user queue full",
                headers={"Retry-After": "30"},
            )
        used_bytes = _user_observation_bytes(session, request_user.id)
        if used_bytes >= int(
            visual_settings.observation_max_bytes_per_user
        ):
            raise HTTPException(
                status_code=429,
                detail="observation storage quota exceeded",
                headers={"Retry-After": "60"},
            )

    def _reset_for_retry(session: Session, render) -> bool:
        now = _now_utc()
        result = session.execute(
            update(VisualObservationRender)
            .where(
                VisualObservationRender.id == render.id,
                VisualObservationRender.status.in_(("failed", "unavailable")),
            )
            .values(
                status="pending",
                error_code=None,
                claim_token=None,
                claimed_at=None,
                completed_at=None,
                attempt=VisualObservationRender.attempt + 1,
                updated_at=now,
            )
        )
        ok = result.rowcount == 1
        if ok:
            session.commit()
        else:
            session.rollback()
        return ok

    # ---------------- DTO helpers
    def _ready_asset(obs, render):
        if render is None or render.status != "ready":
            return None
        prov = render.provenance if isinstance(render.provenance, dict) else {}
        result = prov.get("result") if isinstance(prov.get("result"), dict) else {}
        width = result.get("width")
        height = result.get("height")
        return {
            "url": f"/visual/observations/{obs.id}/file",
            "mime": "image/png",
            "width": width if isinstance(width, int) else None,
            "height": height if isinstance(height, int) else None,
        }

    def _observation_dto(
        session: Session, obs, render, *, include_generation: bool
    ) -> dict:
        is_current, stale_reason, _stale_at = compute_staleness(session, obs)
        prov = (
            render.provenance
            if render is not None and isinstance(render.provenance, dict)
            else {}
        )
        status = render.status if render is not None else "unavailable"
        dto = {
            "id": obs.id,
            "observer_character_id": obs.observer_character_id,
            "target": {"kind": obs.target_kind, "id": obs.target_id},
            "status": status,
            "asset": _ready_asset(obs, render),
            "fragment_url": (
                f"/visual/observations/{obs.id}/fragment"
                if obs.fragment_path else None
            ),
            "error_code": (
                render.error_code if render is not None else None
            ),
            "retryable": status in ("failed", "unavailable"),
            "is_current": is_current,
            "stale_reason": stale_reason,
            "created_at": _iso(obs.created_at),
            "captured_game_ts": obs.captured_game_ts,
            "parent_observation_id": obs.parent_observation_id,
            "area": obs.area if isinstance(obs.area, dict) else None,
        }
        if include_generation:
            if status == "ready" and render is not None:
                dto["generation"] = {
                    "prompt_source": prov.get("prompt_source"),
                    "completed_at": _iso(render.completed_at),
                }
            else:
                dto["generation"] = None
        return dto

    def _owned_observation_or_404(
        session: Session, request_user, obs_id: int
    ):
        obs = session.get(VisualObservation, obs_id)
        if obs is None or obs.world_id != world_id:
            raise HTTPException(status_code=404, detail="observation not found")
        observer = session.get(Character, obs.observer_character_id)
        if observer is None or observer.user_id != request_user.id:
            raise HTTPException(status_code=404, detail="observation not found")
        render = session.get(VisualObservationRender, obs.asset_id)
        if render is None:
            raise HTTPException(status_code=404, detail="observation not found")
        return obs, render

    # ---------------- routes
    @app.post("/visual/observations")
    def create_observation(
        body: ObservationIn,
        request_user=Depends(current_user),
        session: Session = Depends(db),
    ):
        gate()
        if not consumer_available():
            raise HTTPException(
                status_code=503, detail="observation consumer unavailable")
        kind, normalized_id = _validate_target(body.target)
        observer = _observer_or_error(
            session, request_user, body.observer_character_id)
        if (
            body.parent_observation_id is not None
            and body.source_asset_id is not None
        ):
            raise HTTPException(
                status_code=422,
                detail="at most one of parent_observation_id and source_asset_id",
            )
        parent_obs = None
        if body.parent_observation_id is not None:
            parent_obs = _resolve_parent_observation(
                session, observer, body.parent_observation_id)
        source_asset = None
        source_sha = None
        if body.source_asset_id is not None:
            source_asset, source_sha = _resolve_source_asset(
                session, request_user, observer, body.source_asset_id)

        target_spec = {
            "kind": kind,
            "id": normalized_id,
            "clarification": body.clarification,
        }
        # #491: optional 3D geometry rides in target_spec only when sent.
        if body.anchor_offset is not None:
            target_spec["anchor_offset"] = body.anchor_offset.model_dump()
        if body.surface_kind is not None:
            target_spec["surface_kind"] = body.surface_kind
        if body.surface_part is not None:
            target_spec["surface_part"] = body.surface_part
        if body.depth is not None:
            target_spec["depth"] = body.depth
        if body.camera3d is not None:
            target_spec["camera3d"] = body.camera3d.model_dump()
        if body.viewport is not None:
            target_spec["viewport"] = body.viewport.model_dump()
        if body.parent_location_id is not None:
            target_spec["parent_location_id"] = body.parent_location_id
        if body.entity_version is not None:
            target_spec["entity_version"] = body.entity_version
        if source_asset is not None:
            target_spec["source_frame_sha256"] = source_sha
            target_spec["reference_versions"] = [{
                "kind": "legacy_source",
                "asset_id": source_asset.id,
                "version": source_sha,
            }]
        area = body.area.model_dump(exclude_none=True)
        camera = body.camera.model_dump(exclude_none=True)
        try:
            bundle = build_snapshot(
                session, observer, target_spec, area, camera,
                parent_observation=parent_obs,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except VisibilityRefusal as exc:
            # MINOR-4: single generic refusal shape (reason code only).
            raise HTTPException(
                status_code=404, detail=f"{exc.reason}: unavailable")
        except LookupError:
            raise HTTPException(
                status_code=404, detail="NOT_VISIBLE: unavailable")

        # Cache lookup BEFORE any budget charging.
        existing_obs = (
            session.query(VisualObservation)
            .filter_by(
                world_id=world_id,
                observer_character_id=observer.id,
                dedupe_key=bundle["dedupe_key"],
            )
            .one_or_none()
        )
        existing_render = None
        if existing_obs is not None:
            existing_render = session.get(
                VisualObservationRender, existing_obs.asset_id)
        else:
            existing_render = (
                session.query(VisualObservationRender)
                .filter_by(
                    world_id=world_id,
                    scope_key=bundle["scope_key"],
                    dedupe_key=bundle["dedupe_key"],
                )
                .one_or_none()
            )

        if existing_obs is not None:
            render = existing_render
            if render is None:
                raise HTTPException(
                    status_code=404, detail="observation render not found")
            if render.status == "ready":
                if body.retry:
                    raise HTTPException(
                        status_code=409, detail="observation retry invalid")
                dto = _observation_dto(
                    session, existing_obs, render, include_generation=True)
                return JSONResponse(
                    status_code=200,
                    content={"observation": dto, "reused": True},
                )
            if render.status == "pending":
                if body.retry:
                    raise HTTPException(
                        status_code=409, detail="observation retry invalid")
                dto = _observation_dto(
                    session, existing_obs, render, include_generation=True)
                return JSONResponse(
                    status_code=202,
                    content={"observation": dto, "reused": True},
                )
            # terminal failed|unavailable
            if not body.retry:
                dto = _observation_dto(
                    session, existing_obs, render, include_generation=True)
                return JSONResponse(
                    status_code=200,
                    content={"observation": dto, "reused": True},
                )
            _admit_new_generation(session, request_user, observer)
            if not _reset_for_retry(session, render):
                raise HTTPException(
                    status_code=409, detail="observation retry invalid")
            render = (
                session.query(VisualObservationRender)
                .populate_existing()
                .filter_by(id=render.id)
                .one()
            )
            wake_worker()
            dto = _observation_dto(
                session, existing_obs, render, include_generation=True)
            return JSONResponse(
                status_code=202,
                content={"observation": dto, "reused": True},
            )

        if body.retry:
            raise HTTPException(
                status_code=409, detail="observation retry invalid")
        if existing_render is None:
            _admit_new_generation(session, request_user, observer)
        try:
            obs, render, reused = reserve_observation(
                session, bundle, observer)
        except IntegrityError:
            # MAJOR-2: a stale DB CHECK (pre-heal) must surface as a clean
            # refusal, never a 500.
            session.rollback()
            raise HTTPException(
                status_code=404, detail="NOT_VISIBLE: unavailable")
        except LookupError:
            raise HTTPException(
                status_code=404, detail="NOT_VISIBLE: unavailable")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        if render.status == "pending":
            wake_worker()
        dto = _observation_dto(
            session, obs, render, include_generation=True)
        status_code = 202 if render.status == "pending" else 200
        return JSONResponse(
            status_code=status_code,
            content={"observation": dto, "reused": bool(reused)},
        )

    @app.get("/visual/observations/{obs_id}")
    def get_observation(
        obs_id: int,
        request_user=Depends(current_user),
        session: Session = Depends(db),
    ):
        gate()
        obs, render = _owned_observation_or_404(
            session, request_user, obs_id)
        dto = _observation_dto(
            session, obs, render, include_generation=True)
        return {"observation": dto}

    @app.get("/visual/observations/{obs_id}/file")
    def get_observation_file(
        obs_id: int,
        request_user=Depends(current_user),
        session: Session = Depends(db),
    ):
        gate()
        obs, render = _owned_observation_or_404(
            session, request_user, obs_id)
        if render.status != "ready":
            raise HTTPException(status_code=409, detail="observation not ready")
        if not render.storage_path:
            raise HTTPException(
                status_code=404, detail="observation file missing")
        try:
            data = store.read(render.storage_path)
        except (OSError, ValueError):
            raise HTTPException(
                status_code=404, detail="observation file missing")
        return Response(
            content=data,
            media_type="image/png",
            headers={"Cache-Control": "private, no-store"},
        )

    @app.get("/visual/observations/{obs_id}/fragment")
    def get_observation_fragment(
        obs_id: int,
        request_user=Depends(current_user),
        session: Session = Depends(db),
    ):
        gate()
        obs, _render = _owned_observation_or_404(
            session, request_user, obs_id)
        if not obs.fragment_path:
            raise HTTPException(
                status_code=404, detail="observation fragment not found")
        try:
            data = store.read(obs.fragment_path)
        except (OSError, ValueError):
            raise HTTPException(
                status_code=404, detail="observation fragment missing")
        return Response(
            content=data,
            media_type="image/png",
            headers={"Cache-Control": "private, no-store"},
        )

    @app.get("/characters/{cid}/observations")
    def list_character_observations(
        cid: str,
        limit: int = 30,
        cursor: int | None = None,
        request_user=Depends(current_user),
        session: Session = Depends(db),
    ):
        gate()
        character = session.get(Character, cid)
        if character is None or character.world_id != world_id:
            raise HTTPException(status_code=404, detail="character not found")
        if character.user_id != request_user.id:
            raise HTTPException(status_code=403, detail="not your character")
        if limit < 1 or limit > 100:
            raise HTTPException(
                status_code=422, detail="limit must be between 1 and 100")
        query = session.query(VisualObservation).filter_by(
            world_id=world_id, observer_character_id=cid)
        if cursor is not None:
            query = query.filter(VisualObservation.id < cursor)
        rows = (
            query.order_by(VisualObservation.id.desc())
            .limit(limit + 1)
            .all()
        )
        has_more = len(rows) > limit
        page = rows[:limit]
        items = []
        for obs in page:
            render = session.get(VisualObservationRender, obs.asset_id)
            if render is None:
                continue
            items.append(
                _observation_dto(
                    session, obs, render, include_generation=False))
        next_cursor = page[-1].id if has_more and page else None
        return {"items": items, "next_cursor": next_cursor}
