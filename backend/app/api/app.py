"""M5 (SPEC §80-81/104): FastAPI application factory.

The API layer is additive: headless simulation never imports this module
(lazy imports inside routes). П2: with api.enabled=false nothing here runs.

#479 PR-4D authoritative route contract (backend only; no client changes):
* ``POST /travel/quote`` is a PURE PREVIEW (zero writes): it resolves the
  same read-only MOVE validation the enqueue path uses (``validate()`` MOVE:
  destination in world, not current location, ``find_path`` over the
  LocationLink graph) and returns the path, ETA, price and a ``quote_context``
  token. It is NOT ``POST /travel/plan`` — plan grounds free text and mutates
  by enqueuing a MOVE task; quote never creates tasks, events or receipts.
  Price evidence: the MOVE validate/enqueue/complete path charges no money and
  consumes no energy (completion only sets ``location_id`` + CHARACTER_MOVED),
  so the authoritative MOVE cost is time only: ``price=0``,
  ``price_unit="free"`` and ``eta_game_minutes`` = sum of link travel_minutes.
  There is no obstacle model in the world graph (LocationLink edges only), so
  ``obstacles`` is always ``[]``. ``quote_context.path_hash`` covers origin,
  destination, resolved path and ETA; confirmation compares all four fields so
  an origin change, removed destination, price change, path change or edge-time
  change is detected as stale.
* ``POST /actions`` MOVE accepts an OPTIONAL additive ``quote_context``. When
  present the server recomputes the authoritative quote inside the SAME writer
  transaction as the enqueue (flag ON: ``lease.serialized``; flag OFF:
  ``command_receipts.execute_command``); any mismatch returns 409
  ``{"detail": "ROUTE_STALE", "quote": <fresh quote|null>}`` with zero writes.
  Receipt replay runs BEFORE the stale check, so replaying a committed command
  returns the stored outcome even if the world moved since. Absent
  ``quote_context`` keeps the legacy MOVE body/behavior byte-for-byte.
* ``POST /travel/stop`` reuses the #461 interrupt machinery
  (``interrupt_active_task`` + chain/goal/wish settlement) for an active MOVE
  only: the task is cancelled with reason ``player_interrupt`` and the
  character stays at its origin location — MOVE completion is the only place
  a location changes, so no intermediate position is fabricated.
* ``POST /travel/reroute`` atomically stops an active MOVE (same machinery) and
  enqueues the new authoritative MOVE in ONE writer transaction under the
  command receipt contract. A stale ``quote_context`` refuses with 409
  ``ROUTE_STALE`` before any mutation; a non-MOVE active task refuses with 409
  ``NOT_INTERRUPTIBLE``; with no active task it is a plain MOVE enqueue.
  Both stop and reroute are receipt-wrapped like ``POST /actions`` (flag OFF:
  command_receipts via ``_run_command``; flag ON: presence-fenced lease
  receipt + command_receipts ``Idempotency-Key`` header supported).
"""

import asyncio
import contextlib
import logging
import os
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.events.labels import TASK_TYPE, label

_DEV_FALLBACK = "dev-insecure-secret-change-me"


def get_secret(settings) -> str:
    """HMAC secret from env; dev fallback only when api.require_secret=false.

    #112 (§security): lookup uses ONLY the configured api.secret_env name —
    the old secondary `or os.getenv("VL1_SECRET")` let the canonical var
    silently override a custom secret_env and masked a missing secret. When
    api.require_secret is true and the env var is unset, raise instead of
    failing open to the dev literal.
    """

    env_name = getattr(getattr(settings, "api", None), "secret_env", "VL1_SECRET")
    secret = os.getenv(env_name)
    if secret:
        return secret
    if getattr(getattr(settings, "api", None), "require_secret", False):
        raise RuntimeError(
            f"api.secret_env '{env_name}' not set; refusing to sign sessions "
            "with a dev secret (§security)"
        )
    return _DEV_FALLBACK  # dev fallback (R2/NFR-security; dev/test only)


def get_oidc_client_secret(settings) -> str:
    """OIDC provider client secret from env (name: api.oidc.client_secret_env).

    Same pattern as get_secret (#112): the config carries the ENV-VAR NAME
    only. When api.require_secret is true a missing variable raises at boot
    (fail closed); dev/test fall back to an EMPTY secret — the token
    exchange then simply fails at request time, there is no dev literal.
    """

    cfg = settings.api.oidc
    secret = os.getenv(cfg.client_secret_env)
    if secret:
        return secret
    if getattr(getattr(settings, "api", None), "require_secret", False):
        raise RuntimeError(
            f"api.oidc.client_secret_env '{cfg.client_secret_env}' not set; "
            "refusing to start OIDC SSO without the provider secret"
        )
    return ""  # dev/test: exchange fails at request time, no dev literal



def _schema_version(session):
    """Current schema version from SchemaMeta (010: dynamic, was hardcoded)."""
    from app.db.models import SchemaMeta

    row = session.query(SchemaMeta).filter_by(key="version").first()
    return row.value if row is not None else "unknown"


def _creature_projection(session, world_id: str) -> list:
    """#477 PR-6: resident creature projection — {id, kind, name, location_id,
    state}. Absent (boat_away) rows keep location_id=None and stay listed."""
    from app.db.models import WorldCreature

    rows = (
        session.query(WorldCreature)
        .filter_by(world_id=world_id)
        .order_by(WorldCreature.id)
        .all()
    )
    return [
        {
            "id": row.id, "kind": row.kind, "name": row.name,
            "location_id": row.location_id, "state": row.state,
        }
        for row in rows
    ]


def _masked_validation_handler(request, exc):
    """(#110) Mask sensitive request values echoed in 422 validation errors.

    FastAPI's default handler jsonifies exc.errors() including each error's
    `input` (the submitted value). Rebuild the error list keeping the
    type/loc/msg/url/ctx diagnostics, but drop `input` when any string loc
    component names a sensitive field (substring match, so compound names
    like password_confirm or api_token are masked too), or when the error
    type is json_invalid (its input echoes the raw body on some FastAPI
    versions). Non-sensitive errors keep everything.
    """
    from fastapi.encoders import jsonable_encoder
    from fastapi.responses import JSONResponse

    sanitized = []
    for err in exc.errors():
        loc_parts = [part for part in err.get("loc", ()) if isinstance(part, str)]
        sensitive = any(
            "password" in part or "token" in part or "secret" in part
            for part in loc_parts
        ) or err.get("type") == "json_invalid"
        if sensitive:
            err = {key: value for key, value in err.items() if key != "input"}
        sanitized.append(jsonable_encoder(err))
    return JSONResponse(status_code=422, content={"detail": sanitized})

def _setup_app_logging():
    """#155: route application logs to stderr so uvicorn entrypoints work.

    `uvicorn app.run:app` and `vl1 serve` configure no application logging:
    the root logger ran on lastResort (WARNING+), so INFO lines from
    vl1.ticker ("live tick driver started", lock-contention warning) never
    reached stdout/stderr and therefore journalctl. The `vl1` logger (covers
    vl1.ticker and future vl1.*) gets a stderr StreamHandler (12-factor) with
    propagate=False — deterministic routing, root/lastResort never
    duplicates. uvicorn.* loggers are NOT touched: uvicorn configures its
    own access logs with propagate=False, and inflating the journal is an
    explicit non-goal of #155. Idempotent across repeated create_app()
    calls (tests build many apps): the handler carries a private _vl1
    marker and is only added once.
    """
    logger = logging.getLogger("vl1")
    if not any(getattr(h, "_vl1", False) for h in logger.handlers):
        handler = logging.StreamHandler()  # stderr (12-factor)
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
        handler._vl1 = True  # private idempotency marker
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def create_app(
    settings,
    session_factory: sessionmaker,
    *,
    creator_vertical_capability: bool = False,
):
    """Build the FastAPI app bound to a sessionmaker and the given Settings.

    020 wave 4 (issue #316): ``creator_vertical_capability`` is a
    SERVER-CONTROLLED capability flag (stage-2 gated experiment, default
    OFF) — production never passes it, so the creator_vertical preview
    canvas stays disabled; the isolated test app enables it explicitly.
    NO user-supplied flag can enable it. Stored on app.state for the
    visual routes."""
    # #155: both uvicorn entrypoints build the app through this factory
    # (`vl1 serve` via cli.py, `uvicorn app.run:app` via run._build), so the
    # logging setup lives here — one seam covers both entrypoints.
    _setup_app_logging()
    from fastapi import Depends, FastAPI, HTTPException, Request, Response
    from fastapi.exceptions import RequestValidationError
    from pydantic import BaseModel

    from app.api.auth import (
        SESSION_TOKEN_VERSION,
        verify_token,
    )
    from app.db.models import Character, User

    # #113: Swagger/redoc/openapi.json only when api.docs=true (fail-closed;
    # default.yaml opts in for dev, production.yaml pins docs: false, and the
    # deploy/Caddyfile edge block 404s the paths anyway — defense in depth).
    docs = settings.api.docs

    # #151 [alpha-v1][engine]: live tick driver. Started in the lifespan so
    # every ASGI runtime gets it (`vl1 serve` and `uvicorn app.run:app`
    # alike). TestClient used WITHOUT a context manager never triggers the
    # lifespan, so existing suites keep the frozen-clock behavior; m152 uses
    # the context manager to exercise the driver. ONE writer per world: the
    # live driver replaces an external cron-driven `vl1 simulate`.
    @contextlib.asynccontextmanager
    async def _lifespan(_app):
        # B2-review F3: alpha schema self-heal — a pre-existing dev DB created
        # before new alpha tables (e.g. character_desires) must not 500 on the
        # desire endpoints until the next bootstrap. create_all is idempotent
        # and additive-only (no destructive migration by design).
        from app.db.models import Base
        Base.metadata.create_all(bind=session_factory.kw["bind"])
        # #205: same self-heal seam for the new characters.outfit column —
        # create_all adds tables, never columns on existing ones.
        from app.db.models import ensure_outfit_column

        ensure_outfit_column(session_factory.kw["bind"])
        # #196: same seam for the new dialogue_messages.source column —
        # ADD COLUMN DEFAULT 'fallback' + sender-aware backfill of legacy
        # rows (user → 'user', NPC stays 'fallback').
        from app.db.models import ensure_dialogue_source_column

        ensure_dialogue_source_column(session_factory.kw["bind"])
        # #401 W2-D: same seam for the new ai_requests.claim_token column
        # (planning claim fence) — nullable ADD COLUMN, no row rewrites.
        from app.db.models import ensure_ai_request_claim_token_column

        ensure_ai_request_claim_token_column(session_factory.kw["bind"])
        # #472 visual memory PR-3A: same self-heal seam for the new
        # world_objects.visual_instance_id / appearance_version columns
        # (PRAGMA-gated, idempotent, additive-only) — runs before any
        # object access or consumer startup.
        from app.db.models import ensure_world_object_visual_columns

        ensure_world_object_visual_columns(session_factory.kw["bind"])
        # #491 MAJOR-2: widen the observation target-kind CHECK to include
        # 'creature' on pre-#491 DBs (idempotent table rebuild, no-op when
        # the constraint already allows it).
        from app.db.models import ensure_observation_target_kind_check

        ensure_observation_target_kind_check(session_factory.kw["bind"])
        # #477 PR-6 review: world_creatures review columns for pre-review DBs.
        from app.db.models import ensure_world_creature_columns

        ensure_world_creature_columns(session_factory.kw["bind"])
        # #482 PR-7a: messages.is_auto_reply nullable additive column (legacy
        # rows stay NULL = unknown provenance, no backfill).
        from app.db.models import ensure_message_is_auto_reply_column

        ensure_message_is_auto_reply_column(session_factory.kw["bind"])
        # #482 PR-7a: bounded diary backfill at startup — at most 5000 NEW
        # entries per startup, oldest-first, conflict-safe/retry-safe;
        # early-exits when every source is exhausted (never unbounded).
        try:
            from app.db.models import backfill_diary

            with session_factory() as _diary_backfill_session:
                backfill_diary(
                    _diary_backfill_session, settings.world.world_id)
                _diary_backfill_session.commit()
        except Exception:
            logging.getLogger(__name__).exception(
                "diary backfill failed at startup")
        # #480 PR-8a: ensure offer fixtures (Anna + offer crate) for fresh
        # and existing worlds under the writer lock.
        try:
            from app.api import command_receipts as _offer_receipts
            from app.simulation.engine import ensure_offer_facts

            with session_factory() as _offer_session:
                with _offer_receipts.writer_txn(_offer_session):
                    ensure_offer_facts(
                        _offer_session, settings.world.world_id)
                    _offer_session.commit()
        except Exception:
            logging.getLogger(__name__).exception(
                "offer facts ensure failed at startup")
        # #488 review r2: the entry route segment (garden/trail/station) has
        # its OWN writer transaction AFTER the offer facts commit — a
        # segment failure (e.g. an ambiguous garden collision) is logged
        # visibly and rolls back only the segment; Anna/crate persist.
        try:
            from app.api import command_receipts as _segment_receipts
            from app.simulation.engine import ensure_entry_segment

            with session_factory() as _segment_session:
                with _segment_receipts.writer_txn(_segment_session):
                    ensure_entry_segment(
                        _segment_session, settings.world.world_id)
                    _segment_session.commit()
        except Exception:
            logging.getLogger(__name__).exception(
                "entry segment ensure failed at startup")
        tick_task = None
        if settings.world.live_tick_enabled:
            from app.api.ticker import start_tick_driver

            # Review F1 (#151): start_tick_driver returns None when another
            # process holds the single-writer tick lock — this process then
            # simply doesn't tick (multi-worker/multi-server safe).
            tick_task = start_tick_driver(settings, session_factory)
        # #401 W2-D: bounded off-loop planning consumer. Only the planning
        # world (presence authority ON) with the LLM enabled gets one; flag
        # OFF keeps the legacy wiring byte-for-byte. It runs with its own
        # sessions and never from the tick loop.
        planning_consumer = None
        if (
            settings.world.presence_authority_enabled
            and settings.llm.enabled
        ):
            from app.ai.worker import start_planning_consumer

            planning_consumer = start_planning_consumer(
                settings, session_factory)
        # #472 visual memory PR-3B: bounded off-loop observation consumer,
        # started ONLY when observations_enabled. Independent sessions; the
        # transport factories honor app.state test seams when present and
        # otherwise build from the copied observation visual config.
        observation_consumer = None
        if settings.visual.observations_enabled:
            from app.visual.observation_worker import (
                observation_visual_config,
                start_observation_consumer,
            )

            def _observation_transport_factory():
                factory = getattr(_app.state, "flux_transport_factory", None)
                if factory is not None:
                    return factory()
                from app.visual.transports import build_transport

                return build_transport(
                    observation_visual_config(settings.visual))

            def _observation_llm_factory(llm_config):
                factory = getattr(
                    _app.state, "observation_llm_transport_factory", None)
                if factory is not None:
                    return factory(llm_config)
                from app.ai.transports import build_transport as build_llm

                return build_llm(llm_config)

            observation_consumer = start_observation_consumer(
                settings,
                session_factory,
                flux_transport_factory=_observation_transport_factory,
                llm_transport_factory=_observation_llm_factory,
            )
            _app.state.observation_consumer = observation_consumer
        try:
            yield
        finally:
            if observation_consumer is not None:
                observation_consumer.stop()
                _app.state.observation_consumer = None
            if planning_consumer is not None:
                planning_consumer.stop()
            if tick_task is not None:
                tick_task.cancel()
                # Graceful cancel: wait for the loop to unwind; a driver
                # that already died with another error must not fail
                # shutdown.
                await asyncio.gather(tick_task, return_exceptions=True)

    app = FastAPI(
        title="VL1 LifeSim API",
        version="0.1.0",
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
        lifespan=_lifespan,
    )
    app.add_exception_handler(RequestValidationError, _masked_validation_handler)

    # #399 PR3 step 3 (F3): any route that reaches the presence service under
    # the authority flag must return a clean JSON error instead of a 500
    # traceback. The domain error carries its own stable code AND its own
    # HTTP status: #399 PR4 A1 honors ``exc.status`` so clock/unavailable
    # failures surface as 503 while stale/conflict failures stay 409.
    from fastapi.responses import JSONResponse

    from app.api import command_receipts
    from app.presence.lease import PresenceError

    @app.exception_handler(command_receipts.ReceiptError)
    async def _receipt_error_handler(_request, exc):
        return JSONResponse(status_code=exc.status, content={"detail": exc.code})

    @app.exception_handler(PresenceError)
    async def _presence_error_handler(_request, exc: PresenceError):
        return JSONResponse(
            status_code=getattr(exc, "status", 409),
            content={"detail": getattr(exc, "code", "presence_error")},
        )

    state: dict[str, Any] = {"settings": settings, "session_factory": session_factory}

    # M8 (§27): per-IP sliding-window rate limits (in-memory, per-process)
    if settings.admin.rate_limit_enabled:
        import collections

        # separate windows per (ip, scope): auth endpoints are stricter
        _hits: dict[tuple[str, str], collections.deque] = {}

        def _client_ip(request: Request) -> str:
            # #309 ИБ-этап: behind Caddy the proxy APPENDS the real client
            # IP to any client-supplied X-Forwarded-For, so the LAST entry
            # is the only one the client cannot forge. Taking the FIRST
            # entry let an attacker rotate fake XFF values to get a fresh
            # rate-limit bucket per request. A client may also send several
            # X-Forwarded-For lines (headers.get reads only the first), so
            # all lines are joined before taking the last entry.
            lines = request.headers.getlist("x-forwarded-for")
            if lines:
                return ", ".join(lines).split(",")[-1].strip()
            return request.client.host if request.client else "unknown"

        @app.middleware("http")
        async def rate_limit_middleware(request: Request, call_next):
            import time as _time

            ip = _client_ip(request)
            now = _time.time()
            window = settings.admin.rate_limit_window_sec
            # Strict bucket only for credential endpoints (brute-force
            # surface). With local login gone (issue #309) these are the
            # OIDC redirect start and the callback (code brute-force /
            # callback replay surface). /auth/me & /auth/logout share the
            # global bucket: a legit re-login after a secret reset must not
            # lock the user out (phase-5 incident, lf.mostdef.ru).
            path = request.url.path
            strict_auth = path in ("/auth/login", "/auth/callback")
            scope = "auth" if strict_auth else "global"
            limit = settings.admin.auth_rpm if strict_auth else settings.admin.global_rpm
            bucket = _hits.setdefault((ip, scope), collections.deque())
            while bucket and now - bucket[0] > window:
                bucket.popleft()
            if len(bucket) >= limit:
                from fastapi.responses import PlainTextResponse

                return PlainTextResponse(
                    "rate limit exceeded",
                    status_code=429,
                    headers={"Retry-After": str(window)},
                )
            bucket.append(now)
            return await call_next(request)

    # M8 (§88): request-id + access log
    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        import time as _time
        import uuid as _uuid

        request_id = request.headers.get("x-request-id") or str(_uuid.uuid4())
        started = _time.perf_counter()
        response = await call_next(request)
        duration_ms = int((_time.perf_counter() - started) * 1000)
        response.headers["X-Request-ID"] = request_id
        print(
            f"request_id={request_id} method={request.method} "
            f"path={request.url.path} status={response.status_code} "
            f"duration_ms={duration_ms}",
            flush=True,
        )
        return response

    app.state.ws_connections = 0
    # 020 wave 4 (issue #316): server-controlled stage-2 capability (see
    # create_app docstring) — default OFF, never user-settable.
    app.state.creator_vertical_capability = creator_vertical_capability
    import time as _time

    app.state.started_at = _time.time()

    def db() -> Session:
        s = state["session_factory"]()
        try:
            yield s
        finally:
            s.close()

    def current_user(request: Request, session: Session = Depends(db)) -> User:
        """Auth via httpOnly cookie or Authorization: Bearer (R2).

        Issue #309: only v2 tokens authenticate — the payload must carry the
        `v: 2` marker (SESSION_TOKEN_VERSION) and a `gen` claim equal to the
        user row's session_generation. Legacy v1 tokens (no marker) and
        tokens from before a wipe/re-JIT (generation rotated) are rejected.
        """
        token = request.cookies.get(settings.api.cookie_name)
        if not token:
            auth = request.headers.get("authorization", "")
            if auth.startswith("Bearer "):
                token = auth[7:]
        if not token:
            raise HTTPException(status_code=401, detail="not authenticated")
        payload = verify_token(token, get_secret(settings))
        if payload is None:
            raise HTTPException(status_code=401, detail="invalid or expired token")
        if payload.get("v") != SESSION_TOKEN_VERSION:
            raise HTTPException(status_code=401, detail="invalid or expired token")
        user = session.get(User, int(payload["sub"]))
        if user is None:
            raise HTTPException(status_code=401, detail="user not found")
        if payload.get("gen") != user.session_generation:
            raise HTTPException(status_code=401, detail="invalid or expired token")
        if user.disabled:  # M8 (§84): banned accounts lose API access
            raise HTTPException(status_code=403, detail="account disabled")
        return user

    # ---------- Schemas ----------

    def _world_now(session: Session) -> int:
        """Current game timestamp from the world clock (API-created rows)."""
        from app.db.models import WorldClock

        clock = (
            session.query(WorldClock)
            .filter_by(world_id=state["settings"].world.world_id)
            .first()
        )
        return int(clock.game_timestamp) if clock is not None else 0

    class DeleteAccountIn(BaseModel):
        # #138: self-service deletion confirm — must equal the caller's username.
        confirm: str

    class CharacterIn(BaseModel):
        name: str
        sex: str
        age: int = 18
        looks: str | None = None  # 014 (§27): appearance, ≤500 chars
        biography: str | None = None  # 014 (§27): backstory, ≤2000 chars
        # 020 P2: canonical structured appearance — dict of the 12 creator
        # fields (validated by validate_appearance: known keys only, str
        # values ≤120 chars, ≤12 keys) + free-text prompt (≤500). Optional:
        # absent/empty → no character_appearances row (pre-020 behavior).
        appearance: dict | None = None
        appearance_prompt: str | None = None
        # 020 wave 4 (issue #316): outfit mode + free-text custom clothing
        # persist ATOMICALLY with the character (today outfit rides a
        # best-effort post-create PATCH). Absent fields → today's behavior
        # byte-for-byte (outfit "auto" == the column default; no
        # custom_clothing → no `_presentation` metadata).
        outfit_mode: str = "auto"
        custom_clothing: str | None = None
        # #398: optional structured personality — {"preset": id} OR
        # {"axes": {...}, "interests": [...]}; absent -> neutral. Resolved
        # and validated by create_player_character before any write.
        personality: dict | None = None

    class MeOut(BaseModel):
        id: int
        username: str
        email: str
        role: str

    # ---------- Auth routes (§81) ----------

    @app.post("/auth/logout")
    def logout(request: Request, response: Response):
        """Clear the session cookie (#138).

        Sessions are stateless HMAC tokens (app.api.auth sign_token/
        verify_token): there is no session table and therefore no server-side
        state to revoke. Logout is exactly this cookie clear. An outstanding
        token remains valid until its TTL expires, but it only authenticates
        a live user — a deleted or disabled account is rejected by
        current_user regardless of the token.

        Issue #309: the OIDC browser-binding cookie (app.api.oidc) is
        cleared too, so a stale binding can never pair with a later
        transaction. Clearing an absent cookie is a harmless no-op. Delete
        attributes mirror the set attributes (Path/Secure/SameSite/HttpOnly)
        — the browser only drops a cookie when they match.
        """
        if settings.world.presence_authority_enabled:
            # #399 PR3 step 2: flag-gated authority runtime. Decode the bearer
            # token WITHOUT a DB read, then take the write lock before reading
            # the user/authority so generation rotation and every lease
            # revocation share exactly one serialized transaction and commit.
            # Flag OFF skips this block entirely — legacy stateless logout.
            import uuid as _uuid

            from app.db.models import (
                CharacterPresence,
            )
            from app.db.models import (
                WorldClock as WorldClockModel,
            )
            from app.presence import lease as _lease

            token = request.cookies.get(settings.api.cookie_name)
            if not token:
                auth = request.headers.get("authorization", "")
                if auth.startswith("Bearer "):
                    token = auth[7:]
            payload = (
                verify_token(token, get_secret(settings)) if token else None
            )
            if (
                payload is not None
                and payload.get("v") == SESSION_TOKEN_VERSION
                and payload.get("sub") is not None
            ):
                user_id = int(payload["sub"])
                with state["session_factory"]() as authority_session:
                    with _lease.serialized(authority_session):
                        user = authority_session.get(User, user_id)
                        # #399 PR3: a signature-valid token is not enough here
                        # — only the token carrying the CURRENT generation may
                        # fence the session. A stale-generation token changes
                        # no account state: skip the rotation and every lease
                        # revocation below.
                        if (
                            user is not None
                            and payload.get("gen") == user.session_generation
                        ):
                            user.session_generation = _uuid.uuid4().hex
                            clock_row = (
                                authority_session.query(WorldClockModel)
                                .filter_by(world_id=settings.world.world_id)
                                .first()
                            )
                            game_timestamp = (
                                int(clock_row.game_timestamp)
                                if clock_row is not None else 0
                            )
                            for presence in (
                                authority_session.query(CharacterPresence)
                                .filter(CharacterPresence.owner_id == user.id)
                                .all()
                            ):
                                _lease.revoke(
                                    authority_session,
                                    character_id=presence.character_id,
                                    owner_id=user.id,
                                    reason="logout",
                                    runtime_generation=presence.runtime_generation,
                                    game_timestamp=game_timestamp,
                                    event_cursor=None,
                                )
                    authority_session.commit()
        response.delete_cookie(
            settings.api.cookie_name,
            path="/",
            secure=settings.api.cookie_secure,
            httponly=True,
            samesite="lax",
        )
        response.delete_cookie(
            f"{settings.api.cookie_name}_bind",
            path="/",
            secure=settings.api.cookie_secure,
            httponly=True,
            samesite="lax",
        )
        # The logout response carries cookie-clearing headers — never cache it.
        response.headers["cache-control"] = "no-store"
        return {"ok": True}

    @app.get("/auth/me", response_model=MeOut)
    def me(user: User = Depends(current_user)):
        # #124: no session-equivalent JWT is minted for the client anymore —
        # WS auth rides the httpOnly cookie on the upgrade request.
        return MeOut(
            id=user.id, username=user.username, email=user.email,
            role=user.role,
        )

    def _delete_user_cascade(session: Session, user: User) -> list[str]:
        """Explicit cascade delete of the user and every FK-bound row (#138).

        FK-order rationale: create_engine_factory sets PRAGMA
        foreign_keys=ON on every connection, so SQLite enforces each FK
        immediately — there is no deferred/ON DELETE CASCADE behavior, and a
        single unhandled child row turns the delete into a 500. Deletes are
        therefore ordered children-first along the real FK graph:

        - Nullable owner links are NULLED, not deleted: world_objects.owner
          and organizations.leader survive the player (objects/orgs outlive
          them like abandoned property). MarketOffer.buyer is likewise
          nulled; offers where the deleted player was the SELLER are removed
          (NOT NULL FK).
        - The financial ledger (accounts.owner_id) and world_events.actor_id
          are plain strings, NOT FKs — those rows are preserved deliberately
          (audit/history outlives the account).
        - AdminAuditLog rows authored by the deleted user are DELETED
          (admin_user_id is a NOT NULL FK to users); moderation rows merely
          targeting them remain.
        - Interleaved chains order two more steps: character_goals reference
          character_tasks (goals before tasks), dialogue_messages reference
          dialogue_sessions (messages before sessions), and dialogue_turns
          reference ai_requests (turns before requests).

        Returns the storage_path values of the VisualAsset rows orphaned by
        the delete, so the caller can unlink the files only AFTER a
        successful commit (a file surviving a rolled-back delete is better
        than a file deleted before the DB settled).
        """
        from sqlalchemy import or_

        from app.db.models import (
            AdminAuditLog,
            AiRequest,
            CharacterAppearance,
            CharacterCommandReceipt,
            CharacterDesire,
            CharacterGoal,
            CharacterHealth,
            CharacterJob,
            CharacterNeeds,
            CharacterPersonality,
            CharacterPersonalityPreset,
            CharacterPresence,
            CharacterPresenceEvent,
            CharacterPresenceParticipant,
            CharacterProfile,
            CharacterReturnCheckpoint,
            CharacterTask,
            CharacterTaskAuthority,
            CharacterTrait,
            CharacterWish,
            ChatMessage,
            CommandReceipt,
            Crime,
            DialogueMessage,
            DialogueSession,
            DialogueTurn,
            DiaryEntry,
            ExternalContact,
            InteractionPermission,
            MarketOffer,
            Memory,
            Message,
            NpcOffer,
            Organization,
            OrganizationMember,
            OrgLaw,
            OrgLawViolation,
            Relationship,
            RelationshipEvent,
            Reminder,
            ResidentAttitude,
            ResidentKnowledge,
            ResidentProposal,
            VisualAsset,
            WorldObject,
        )

        cids = [c.id for c in session.query(Character).filter_by(user_id=user.id).all()]
        tids = [
            row.id
            for row in session.query(CharacterTask.id)
            .filter(CharacterTask.character_id.in_(cids))
            .all()
        ]
        orphaned_assets: list[str] = []

        # 0) user-scoped NOT NULL FK children — must run even when the user
        # owns no characters (an admin/moderator who audited actions has
        # admin_audit_log rows; review ses_ee064 Finding 1).
        session.query(AdminAuditLog).filter(
            AdminAuditLog.admin_user_id == user.id
        ).delete(synchronize_session=False)
        # #398: character_personality_presets.user_id is a NOT NULL FK to
        # users — account-owned presets must go before the user row, also
        # when the user owns no characters.
        session.query(CharacterPersonalityPreset).filter(
            CharacterPersonalityPreset.user_id == user.id
        ).delete(synchronize_session=False)
        # dialogue_sessions.user_id is a NOT NULL FK to users — scope sessions
        # to the user (plus their characters) unconditionally, not just when
        # cids is non-empty.
        dlg_ids = [
            row.id
            for row in session.query(DialogueSession.id)
            .filter(or_(
                DialogueSession.user_id == user.id,
                DialogueSession.character_id.in_(cids),
                DialogueSession.npc_id.in_(cids),
            ))
            .all()
        ]
        if dlg_ids:
            session.query(DialogueMessage).filter(
                DialogueMessage.session_id.in_(dlg_ids)
            ).delete(synchronize_session=False)
            session.query(DialogueSession).filter(
                DialogueSession.id.in_(dlg_ids)
            ).delete(synchronize_session=False)

        # #399 PR2: idempotent command receipts reference both users.id and
        # characters.id. Rows owned by the doomed user must go even when they
        # point at a survivor's character; rows for doomed characters must go
        # even when owned by a survivor. Delete them before either parent.
        session.query(CharacterCommandReceipt).filter(or_(
            CharacterCommandReceipt.owner_id == user.id,
            CharacterCommandReceipt.character_id.in_(cids),
        )).delete(synchronize_session=False)
        for model in (CommandReceipt, CharacterReturnCheckpoint):
            session.query(model).filter(or_(
                model.owner_id == user.id, model.character_id.in_(cids),
            )).delete(synchronize_session=False)

        # #399 PR2: presence rows to remove are those for doomed characters
        # plus any presence row still owned by the doomed user (e.g. a
        # character that was transferred to another account). The union is
        # expressed as the cids list OR a subquery on the owning presence row.
        if cids:
            # #399 PR2: task authority references both character_tasks.id and
            # characters.id. Scope by doomed task OR doomed character so a
            # cross-linked row cannot survive one of its parents.
            session.query(CharacterTaskAuthority).filter(or_(
                CharacterTaskAuthority.task_id.in_(tids),
                CharacterTaskAuthority.character_id.in_(cids),
            )).delete(synchronize_session=False)

        # #399 PR2: presence participants and transition events are FK
        # children of characters; they must go before character_presence
        # and before the character row itself.
        session.query(CharacterPresenceParticipant).filter(or_(
            CharacterPresenceParticipant.character_id.in_(cids),
            CharacterPresenceParticipant.character_id.in_(
                session.query(CharacterPresence)
                .with_entities(CharacterPresence.character_id)
                .filter(CharacterPresence.owner_id == user.id)
            ),
        )).delete(synchronize_session=False)
        session.query(CharacterPresenceEvent).filter(or_(
            CharacterPresenceEvent.character_id.in_(cids),
            CharacterPresenceEvent.character_id.in_(
                session.query(CharacterPresence)
                .with_entities(CharacterPresence.character_id)
                .filter(CharacterPresence.owner_id == user.id)
            ),
        )).delete(synchronize_session=False)
        session.query(CharacterPresence).filter(or_(
            CharacterPresence.character_id.in_(cids),
            CharacterPresence.owner_id == user.id,
        )).delete(synchronize_session=False)

        if cids:
            # 1) nullable owner links: null, don't delete (abandoned property)
            session.query(WorldObject).filter(
                WorldObject.owner_character_id.in_(cids)
            ).update({"owner_character_id": None}, synchronize_session=False)
            session.query(Organization).filter(
                Organization.leader_character_id.in_(cids)
            ).update({"leader_character_id": None}, synchronize_session=False)
            session.query(MarketOffer).filter(
                MarketOffer.buyer_character_id.in_(cids)
            ).update({"buyer_character_id": None}, synchronize_session=False)

            # 2) NOT NULL FK children, dependency-ordered
            # #400 W2-A/B: character_wishes reference both characters.id and
            # character_tasks.id (task_id is nullable) -- remove them before
            # either parent, scoped by both so a cross-linked row cannot
            # survive one of its parents.
            session.query(CharacterWish).filter(or_(
                CharacterWish.character_id.in_(cids),
                CharacterWish.task_id.in_(tids),
            )).delete(synchronize_session=False)
            # CharacterDesire.character_id is a NOT NULL FK to characters
            # with no cascade -- remove the desires before their character.
            session.query(CharacterDesire).filter(
                CharacterDesire.character_id.in_(cids)
            ).delete(synchronize_session=False)
            # #482 PR-7a: diary_entries.character_id is a NOT NULL FK child
            # of characters — remove them before tasks/characters.
            session.query(DiaryEntry).filter(
                DiaryEntry.character_id.in_(cids)
            ).delete(synchronize_session=False)
            session.query(CharacterGoal).filter(
                CharacterGoal.character_id.in_(cids)  # FK -> character_tasks
            ).delete(synchronize_session=False)
            # #480 PR-8a: offers reference characters (npc/player) and the
            # linked task — delete them before tasks/characters.
            session.query(NpcOffer).filter(or_(
                NpcOffer.player_character_id.in_(cids),
                NpcOffer.npc_character_id.in_(cids),
                NpcOffer.task_id.in_(tids),
            )).delete(synchronize_session=False)
            # #532: proposals reference characters in both roles and the
            # linked host/guest tasks — delete them before tasks.
            session.query(ResidentProposal).filter(or_(
                ResidentProposal.initiator_id.in_(cids),
                ResidentProposal.recipient_id.in_(cids),
                ResidentProposal.host_task_id.in_(tids),
                ResidentProposal.guest_task_id.in_(tids),
            )).delete(synchronize_session=False)
            session.query(CharacterTask).filter(
                CharacterTask.character_id.in_(cids)
            ).delete(synchronize_session=False)
            session.query(DialogueTurn).filter(
                DialogueTurn.character_id.in_(cids)  # FK -> ai_requests
            ).delete(synchronize_session=False)
            session.query(AiRequest).filter(
                AiRequest.character_id.in_(cids)
            ).delete(synchronize_session=False)
            session.query(Relationship).filter(or_(
                Relationship.character_a.in_(cids),
                Relationship.character_b.in_(cids),
            )).delete(synchronize_session=False)
            session.query(RelationshipEvent).filter(or_(
                RelationshipEvent.character_a.in_(cids),
                RelationshipEvent.character_b.in_(cids),
            )).delete(synchronize_session=False)
            # #530: directed knowledge/attitudes reference characters
            # in every role (knower/subject/source, from/to) — remove
            # them before the character rows.
            session.query(ResidentKnowledge).filter(or_(
                ResidentKnowledge.knower_id.in_(cids),
                ResidentKnowledge.subject_id.in_(cids),
                ResidentKnowledge.source_actor_id.in_(cids),
            )).delete(synchronize_session=False)
            session.query(ResidentAttitude).filter(or_(
                ResidentAttitude.from_id.in_(cids),
                ResidentAttitude.to_id.in_(cids),
            )).delete(synchronize_session=False)
            session.query(OrgLaw).filter(
                OrgLaw.enacted_by_character_id.in_(cids)
            ).delete(synchronize_session=False)
            session.query(OrgLawViolation).filter(
                OrgLawViolation.character_id.in_(cids)
            ).delete(synchronize_session=False)
            session.query(Memory).filter(
                Memory.character_id.in_(cids)
            ).delete(synchronize_session=False)
            session.query(OrganizationMember).filter(
                OrganizationMember.character_id.in_(cids)
            ).delete(synchronize_session=False)
            session.query(CharacterJob).filter(
                CharacterJob.character_id.in_(cids)
            ).delete(synchronize_session=False)
            session.query(ExternalContact).filter(
                ExternalContact.character_id.in_(cids)
            ).delete(synchronize_session=False)
            session.query(Crime).filter(
                Crime.actor_character_id.in_(cids)
            ).delete(synchronize_session=False)
            session.query(Message).filter(or_(
                Message.from_character_id.in_(cids),
                Message.to_character_id.in_(cids),
            )).delete(synchronize_session=False)
            # #478 PR-7b: local chat + reminders are NOT NULL FK children of
            # characters — delete before the character rows.
            session.query(ChatMessage).filter(
                ChatMessage.sender_character_id.in_(cids)
            ).delete(synchronize_session=False)
            session.query(Reminder).filter(
                Reminder.character_id.in_(cids)
            ).delete(synchronize_session=False)
            session.query(InteractionPermission).filter(or_(
                InteractionPermission.actor_character_id.in_(cids),
                InteractionPermission.target_character_id.in_(cids),
            )).delete(synchronize_session=False)
            session.query(MarketOffer).filter(
                MarketOffer.seller_character_id.in_(cids)
            ).delete(synchronize_session=False)

            # 3) visual assets: collect orphaned file paths BEFORE the delete
            orphaned_assets = [
                row.storage_path
                for row in session.query(VisualAsset)
                .filter(VisualAsset.character_id.in_(cids))
                .all()
            ]
            session.query(VisualAsset).filter(
                VisualAsset.character_id.in_(cids)
            ).delete(synchronize_session=False)

            # #472 PR-3B: observation rows owned by the doomed observer
            # characters (plus dependent descendants) and renders left with
            # zero observations; returns fragment + orphaned render paths to
            # unlink AFTER commit. Inside the deletion transaction.
            from app.visual.observations import delete_observer_observations

            for cid in cids:
                orphaned_assets.extend(
                    delete_observer_observations(session, cid))

            # 4) 1:1 / attribute rows of the owned characters
            session.query(CharacterProfile).filter(
                CharacterProfile.character_id.in_(cids)
            ).delete(synchronize_session=False)
            # 020 P2: canonical appearance is a NOT NULL FK child
            # (character_appearances.character_id) — deleted with its
            # character or the PRAGMA foreign_keys=ON delete below 500s.
            session.query(CharacterAppearance).filter(
                CharacterAppearance.character_id.in_(cids)
            ).delete(synchronize_session=False)
            session.query(CharacterNeeds).filter(
                CharacterNeeds.character_id.in_(cids)
            ).delete(synchronize_session=False)
            session.query(CharacterHealth).filter(
                CharacterHealth.character_id.in_(cids)
            ).delete(synchronize_session=False)
            session.query(CharacterTrait).filter(
                CharacterTrait.character_id.in_(cids)
            ).delete(synchronize_session=False)
            # #398: character_personality.character_id is a NOT NULL FK child
            # (PK-is-FK) — delete the snapshots before their characters.
            session.query(CharacterPersonality).filter(
                CharacterPersonality.character_id.in_(cids)
            ).delete(synchronize_session=False)

            # 5) the characters themselves (audit rows for this user were
            # already removed unconditionally in step 0)
            session.query(Character).filter(
                Character.id.in_(cids)
            ).delete(synchronize_session=False)

        session.delete(user)
        return orphaned_assets

    @app.post("/auth/account/delete")
    def delete_account(
        body: DeleteAccountIn,
        response: Response,
        user: User = Depends(current_user),
        session: Session = Depends(db),
    ):
        """Self-service account deletion (#138): confirm == username."""
        if body.confirm != user.username:
            raise HTTPException(status_code=409, detail="confirm does not match username")
        orphaned_assets = _delete_user_cascade(session, user)
        session.commit()
        # Files go only after the DB settled: unlink best-effort, traversal
        # safety delegated to AssetStore._resolve (same guard as read()).
        from app.visual.store import AssetStore

        store = AssetStore(settings.visual)
        for relative in orphaned_assets:
            try:
                store.remove(relative)
            except (ValueError, OSError):
                pass  # best-effort; the row is gone either way
        response.delete_cookie(settings.api.cookie_name)
        return {"ok": True}

    # ---------- Characters (R3) ----------

    @app.post("/characters", status_code=201)
    def create_character(
        body: CharacterIn, user: User = Depends(current_user), session: Session = Depends(db)
    ):
        from app.characters.player import create_player_character
        from app.db.models import CharacterAppearance
        from app.visual.descriptor import (
            _OUTFIT_MODES,
            PRESENTATION_KEY,
            validate_appearance,
            validate_custom_clothing,
        )

        looks = (body.looks or "").strip()
        biography = (body.biography or "").strip()
        if len(looks) > 500 or len(biography) > 2000:
            raise HTTPException(
                status_code=422, detail="looks ≤500, biography ≤2000")
        appearance_prompt = (body.appearance_prompt or "").strip()
        if len(appearance_prompt) > 500:
            raise HTTPException(
                status_code=422, detail="appearance_prompt ≤500")
        # 020 wave 4: same manual-enum pattern as PATCH
        # /characters/{cid}/outfit (422) — validated BEFORE any write. The
        # enum rides the SHARED _OUTFIT_MODES constant (descriptor.py owns
        # the outfit vocabulary); the m120 structural pin counts exactly
        # ONE literal occurrence of the enum check (the PATCH route).
        if body.outfit_mode not in _OUTFIT_MODES:
            raise HTTPException(
                status_code=422,
                detail="outfit_mode must be auto|casual|formal|nude")
        try:
            custom_clothing = validate_custom_clothing(body.custom_clothing)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        try:
            appearance = validate_appearance(body.appearance)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        settings_ = state["settings"]
        world_id = settings_.world.world_id
        # #488: the owner/name/house checks and the insert are serialized in
        # ONE BEGIN IMMEDIATE writer transaction — two concurrent creates for
        # the same owner or name can no longer both pass the read checks.
        # `current_user` opened a read transaction; roll back to a fresh
        # session (lease.serialized precedent) and re-read the caller inside
        # the lock. Rejected payloads roll back via writer_txn with zero
        # writes; 201/409/422 contracts are unchanged.
        from app.api import command_receipts as _create_receipts

        user_id = user.id
        session.rollback()
        created_row = None
        with _create_receipts.writer_txn(session):
            locked_user = session.get(User, user_id)
            if locked_user is None:
                raise HTTPException(status_code=401, detail="user not found")
            if locked_user.disabled:
                raise HTTPException(status_code=403, detail="account disabled")
            # #488: a new hero's clock comes from the authoritative world
            # clock (read-only — the clock is never modified here).
            game_timestamp = _create_receipts.world_game_timestamp(
                session, world_id)
            try:
                character = create_player_character(
                    session, settings_, world_id, locked_user,
                    name=body.name.strip(), sex=body.sex, age=body.age,
                    game_timestamp=game_timestamp,
                    looks=looks or None, biography=biography or None,
                    personality=body.personality,
                )
            except ValueError as exc:
                detail = str(exc)
                status = 409 if ("taken" in detail or "already owns" in detail) else 422
                raise HTTPException(status_code=status, detail=detail)
            # 020 wave 4 (issue #316): the outfit mode persists ATOMICALLY with
            # the character — set on the ORM row BEFORE the single commit below
            # (the column default is "auto", so the absent-field value is
            # byte-identical to today's row). The best-effort post-create PATCH
            # in the web client stays for older payloads but is no longer the
            # only write path.
            character.outfit = body.outfit_mode
            # 020 P2: canonical appearance persists in the SAME transaction as the
            # character row — create_player_character only flushes, the commit
            # below lands both (player.py owns the character insert; this
            # companion write lives here). Provided-but-empty == absent: no row.
            # 020 wave 4: custom_clothing rides the row as the RESERVED
            # `_presentation` metadata key (server-composed ONLY — the public
            # appearance input keeps rejecting that key via validate_appearance).
            stored_appearance = appearance
            if custom_clothing:
                stored_appearance = {
                    **(appearance or {}),
                    PRESENTATION_KEY: {
                        "version": 1, "custom_clothing": custom_clothing},
                }
            if stored_appearance is not None or appearance_prompt or custom_clothing:
                session.add(CharacterAppearance(
                    character_id=character.id,
                    appearance=stored_appearance,
                    appearance_prompt=appearance_prompt or None,
                ))
            created_row = {
                "id": character.id,
                "name": f"{character.first_name} {character.last_name}".strip(),
                "control_mode": character.control_mode,
                "location_id": character.location_id,
                "looks": character.looks,
                "biography": character.biography,
            }
            session.commit()
        return created_row

    # ---------- Control modes (R4, §60-61) ----------

    class ControlIn(BaseModel):
        mode: str

    def _owned_character(session: Session, user: User, cid: str):
        character = (
            session.query(Character)
            .filter_by(world_id=state["settings"].world.world_id, id=cid)
            .first()
        )
        if character is None:
            raise HTTPException(status_code=404, detail="character not found")
        if character.user_id != user.id:
            raise HTTPException(status_code=403, detail="not your character")
        return character

    def _command_key(request, body):
        return command_receipts.resolve_key(
            request.headers.get("Idempotency-Key"), body.get("idempotency_key"),
        )

    def _command_scope(session, user_id, generation, cid):
        live_user = session.get(User, user_id)
        if live_user is None or live_user.session_generation != generation:
            raise HTTPException(401, "invalid or expired token")
        if live_user.disabled:
            raise HTTPException(403, "account disabled")
        return _owned_character(session, live_user, cid)

    def _run_command(request, session, user, character, body, status, mutate):
        key = _command_key(request, body)
        user_id, generation, cid = user.id, user.session_generation, character.id
        route = request.scope["route"].path

        def resolve(db_session):
            current = _command_scope(db_session, user_id, generation, cid)
            return current.id, user_id, current.world_id

        def execute(db_session):
            result = mutate(db_session.get(Character, cid))
            if isinstance(result, JSONResponse):
                import json

                return result.status_code, json.loads(result.body)
            return status, result

        code, result = command_receipts.execute_command(
            session, method=request.method, route=route, path_params=request.path_params,
            body=body, idempotency_key=key, resolve=resolve, execute=execute,
        )
        return JSONResponse(status_code=code, content=result)

    def _locked_receipt(request, session, character, owner_id, key, body):
        if character.user_id != owner_id:
            raise HTTPException(403, "not your character")
        world_id = state["settings"].world.world_id
        if character.world_id != world_id:
            raise HTTPException(404, "character not found")
        route = request.scope["route"].path
        scope = {
            "character_id": character.id, "owner_id": owner_id, "world_id": world_id,
            "key": key, "payload_hash": command_receipts.intent_hash(
                method=request.method, route=route, path_params=request.path_params,
                body=body, world_id=world_id, character_id=character.id,
            ),
        }
        return scope, command_receipts.replay_or_conflict(session, **scope) if key else None

    def _record_locked(request, session, scope, status, result):
        if scope["key"] and 200 <= status < 300:
            command_receipts.record_receipt(
                session, **scope, route=request.scope["route"].path,
                http_status=status, content=result,
            )

    # ---------- #479 PR-4D: authoritative route quote (read-only) ----------

    # Evidence (validators.validate MOVE + lifecycle.complete_task MOVE): a MOVE
    # task costs no money and no energy; it is time-only. Keep these constants
    # next to the quote builder so a future cost model changes in one place.
    _TRAVEL_PRICE = 0
    _TRAVEL_PRICE_UNIT = "free"

    def _travel_path_hash(origin_id: int, dest_id: int, path: list, eta: int) -> str:
        import hashlib
        import json

        canonical = json.dumps({
            "origin_location_id": int(origin_id),
            "destination_id": int(dest_id),
            "path": [int(node) for node in path],
            "eta_game_minutes": int(eta),
        }, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _build_travel_quote(session: Session, character, dest_raw, now_ts: int):
        """Pure read-only authoritative query for the MOVE destination.

        Uses the SAME ``validate()`` MOVE branch the enqueue path uses, so a
        quote can never promise a route the MOVE validator would refuse
        (unknown destination, wrong world, same location, unreachable graph).
        Zero writes: no task, event, receipt or character mutation. Returns
        the quote dict or ``None`` when the destination is not reachable.
        """
        from app.actions.validators import validate
        from app.db.models import LocationLink

        try:
            dest_id = int(dest_raw)
        except (TypeError, ValueError):
            return None
        ok, _reason, _needs_move, vparams = validate(
            session, character.world_id, character, "MOVE", now_ts,
            state["settings"], params={"location_id": dest_id},
        )
        if not ok:
            return None
        path = [int(node) for node in vparams["path"]]
        eta = int(vparams["total_minutes"])
        origin = int(vparams["from"])
        # Alternatives: one-hop destinations reachable directly from the
        # origin (cheap bounded map affordance — at most 3, deterministic by
        # ETA then location id). They are alternatives for the destination
        # picker, not alternative paths to the same destination.
        links = (
            session.query(LocationLink)
            .filter_by(world_id=character.world_id, from_location_id=origin)
            .order_by(LocationLink.to_location_id)
            .all()
        )
        alternatives = [
            {
                "location_id": int(link.to_location_id),
                "eta_game_minutes": int(link.travel_minutes),
            }
            for link in links
            if link.to_location_id not in (origin, dest_id)
        ]
        alternatives.sort(
            key=lambda item: (item["eta_game_minutes"], item["location_id"])
        )
        quote = {
            "destination_id": dest_id,
            "origin_id": origin,
            "path": path,
            "price": _TRAVEL_PRICE,
            "price_unit": _TRAVEL_PRICE_UNIT,
            "eta_game_minutes": eta,
            "obstacles": [],
            "alternatives": alternatives[:3],
        }
        quote["quote_context"] = {
            "origin_location_id": origin,
            "destination_id": dest_id,
            "price": _TRAVEL_PRICE,
            "path_hash": _travel_path_hash(origin, dest_id, path, eta),
        }
        return quote

    def _travel_quote_stale(
        session: Session, character, dest_raw, quote_context, now_ts: int,
    ):
        """Compare a presented ``quote_context`` against a fresh quote.

        Returns ``(is_stale, fresh_quote_or_None)``. Every field mismatch
        (origin changed, destination gone, price changed, path/ETA changed)
        is stale; the caller refuses with 409 ROUTE_STALE + the fresh quote
        and performs zero writes.
        """
        fresh = _build_travel_quote(session, character, dest_raw, now_ts)
        if fresh is None:
            return True, None
        if not isinstance(quote_context, dict):
            return True, fresh
        expected = fresh["quote_context"]
        try:
            origin = int(quote_context.get("origin_location_id"))
            destination = int(quote_context.get("destination_id"))
        except (TypeError, ValueError):
            return True, fresh
        if origin != expected["origin_location_id"]:
            return True, fresh
        if destination != expected["destination_id"]:
            return True, fresh
        if quote_context.get("price") != expected["price"]:
            return True, fresh
        if quote_context.get("path_hash") != expected["path_hash"]:
            return True, fresh
        return False, fresh

    def _stop_active_move(session: Session, character, active, now_ts: int):
        """#479 PR-4D: cancel an active MOVE via the #461 interrupt machinery.

        Reuses ``interrupt_active_task`` + chain/goal/wish settlement with
        the existing ``player_interrupt`` reason. The character location is
        NEVER changed here: MOVE completion (``complete_task``) is the only
        path that applies the destination, so stopping keeps the origin.
        """
        from app.actions.lifecycle import (
            WISH_STATUS_CANCELLED,
            _settle_goal_for_task,
            cancel_chain_for_task,
            interrupt_active_task,
            settle_wish_for_task,
        )

        interrupt_active_task(
            session, character, active, now_ts, state["settings"],
        )
        cancelled = cancel_chain_for_task(
            session, active, "player_interrupt", now_ts,
        )
        for member in (active, *cancelled):
            _settle_goal_for_task(
                session, member, "queued", now_ts, requeue=True,
            )
            settle_wish_for_task(
                session, member, WISH_STATUS_CANCELLED, now_ts,
                terminal_reason="player_interrupt",
            )
        return active

    def _personality_view(session: Session, cid: str) -> dict:
        """Owner-only personality read model (#398 / 031 R10).

        A missing row (un-migrated legacy character) reads as neutral
        revision 0 and is NEVER created here. The description is recomputed
        deterministically from the axes/interests on every read.
        """
        from app.characters.personality import NEUTRAL_AXES, describe_personality
        from app.db.models import CharacterPersonality

        row = session.get(CharacterPersonality, cid)
        if row is None:
            axes = dict(NEUTRAL_AXES)
            interests: list[str] = []
            meta = {
                "source": None, "source_preset_id": None,
                "schema_version": 1, "model_version": 1,
                "rules_version": 1, "revision": 0,
            }
        else:
            axes = {
                "sociability": row.sociability,
                "openness": row.openness,
                "organization": row.organization,
                "ambition": row.ambition,
            }
            interests = list(row.interests or [])
            meta = {
                "source": row.source,
                "source_preset_id": row.source_preset_id,
                "schema_version": row.schema_version,
                "model_version": row.model_version,
                "rules_version": row.rules_version,
                "revision": row.revision,
            }
        return {
            "axes": axes,
            "interests": interests,
            "description": describe_personality(axes, interests),
            **meta,
        }

    def _preset_view(row) -> dict:
        """Account-owned preset read model (#398 / 031 R5)."""
        return {
            "id": row.id,
            "name": row.name,
            "axes": {
                "sociability": row.sociability,
                "openness": row.openness,
                "organization": row.organization,
                "ambition": row.ambition,
            },
            "interests": list(row.interests or []),
            "source_preset_id": row.source_preset_id,
            "readonly": False,
        }

    def _owned_preset(session: Session, user: User, preset_id: str):
        """Owned preset or 404; system/foreign ids are indistinguishable."""
        from app.characters.personality import parse_preset_id
        from app.db.models import CharacterPersonalityPreset

        try:
            pid = parse_preset_id(preset_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=404, detail="preset not found")
        row = (
            session.query(CharacterPersonalityPreset)
            .filter_by(id=pid, user_id=user.id)
            .first()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="preset not found")
        return row

    @app.get("/characters/{cid}/tasks")
    def get_character_tasks(
        cid: str, user: User = Depends(current_user), session: Session = Depends(db)
    ):
        from app.db.models import CharacterTask

        _owned_character(session, user, cid)

        planned = (
            session.query(CharacterTask)
            .filter(CharacterTask.character_id == cid, CharacterTask.status == "planned")
            .order_by(CharacterTask.created_at.asc())
            .all()
        )
        active = (
            session.query(CharacterTask)
            .filter(
                CharacterTask.character_id == cid,
                CharacterTask.status.in_(["active", "queued", "STARTED"]),
            )
            .order_by(CharacterTask.created_at.asc())
            .all()
        )
        terminal = (
            session.query(CharacterTask)
            .filter(CharacterTask.character_id == cid, CharacterTask.completed_at.isnot(None))
            .order_by(CharacterTask.completed_at.desc())
            .limit(20)  # #92: journal/history bounded to the last N=20
            .all()
        )

        def task_to_dict(t):
            import json as _json
            try:
                params = _json.loads(t.parameters) if t.parameters else {}
            except (ValueError, TypeError):
                params = {}
            row = {
                "id": t.id, "task_type": t.task_type, "status": t.status,
                "target_id": t.target_id, "source": t.source,
                "created_at": t.created_at, "started_at": t.started_at,
                "ends_at": t.ends_at, "completed_at": t.completed_at,
                "parameters": params,
            }
            if settings.world.presence_authority_enabled:
                # #399 PR4 A3b-2 (C5): legacy STARTED/queued rows stay visible
                # and unchanged; the marker only tells the UI they are
                # non-actionable. Flag OFF keeps the payload byte-equivalent.
                row["legacy"] = t.status in ("STARTED", "queued")
            return row

        return {
            "planned": [task_to_dict(t) for t in planned],
            "active": [task_to_dict(t) for t in active],
            "recent_terminal": [task_to_dict(t) for t in terminal],
        }

    @app.get("/characters/{cid}/relationships")
    def get_character_relationships(
        cid: str, user: User = Depends(current_user), session: Session = Depends(db)
    ):
        from sqlalchemy import or_

        from app.db.models import Character, Relationship

        character = _owned_character(session, user, cid)
        rels = (
            session.query(Relationship)
            .filter(Relationship.world_id == character.world_id,
                    or_(Relationship.character_a == cid, Relationship.character_b == cid))
            .order_by(Relationship.updated_at.desc())
            .all()
        )

        out = []
        for r in rels:
            other_id = r.character_b if r.character_a == cid else r.character_a
            other = session.get(Character, other_id)
            other_name = (
                f"{other.first_name} {other.last_name}".strip()
                if other else other_id
            )
            out.append({
                "other_id": other_id,
                "other_name": other_name,
                "trust": r.trust, "affection": r.affection, "familiarity": r.familiarity,
                "romantic_interest": r.romantic_interest, "updated_at": r.updated_at,
                # #69 (additive read, same pattern as #67): the Relationship
                # model already carries respect — expose it for the people
                # screen's «Уважение» meter. No other keys touched.
                "respect": r.respect,
            })
        return out

    @app.get("/characters/{cid}/roles")
    def get_character_roles(
        cid: str, user: User = Depends(current_user), session: Session = Depends(db)
    ):
        # #89 (A7): public roles read model — derive-on-read from
        # authoritative rows; any authenticated user may read (public facts),
        # unlike write paths which keep _owned_character.
        from app.social.roles import derive_roles

        character = (
            session.query(Character)
            .filter_by(world_id=state["settings"].world.world_id, id=cid)
            .first()
        )
        if character is None:
            raise HTTPException(status_code=404, detail="character not found")
        # m184 (D2): whitelist projection — derive_roles dicts may carry
        # internal identity keys (source_entity_id for org roles); only the
        # public 4-key shape ever leaves the social layer, so any internal
        # key (present or future) cannot leak into the API response.
        return {
            "character_id": cid,
            "roles": [
                {
                    "id": r["id"],
                    "title": r["title"],
                    "source": r["source"],
                    "reason": r["reason"],
                }
                for r in derive_roles(session, character.world_id, cid)
            ],
        }

    # ---------- #182: partnership (explicit mutual declaration) ----------

    # v1 game-design constant, deliberately NOT config: the deterministic
    # NPC agreement threshold for «объявить пару» (frozen for the v1 spec;
    # raising it above the default SOCIALIZE affection gain takes runs).
    PARTNERSHIP_MIN_AFFECTION = 25.0

    @app.post("/characters/{target_id}/partnership")
    def declare_partnership(
        target_id: str,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        """Explicit mutual partnership: the player character proposes, the
        NPC agrees by a DETERMINISTIC rule (never LLM). On agreement the
        Partnership row + PARTNERSHIP_DECLARED event + role projections for
        BOTH characters commit in ONE transaction. A decline is a game
        outcome (200, accepted=false), not an error. v1: no breakup — rows
        are never revoked. Relationship math and InteractionPermission
        (consent for romantic ACTIONS) are NOT touched."""
        from sqlalchemy import or_ as _or
        from sqlalchemy.exc import IntegrityError

        from app.db.models import Partnership, Relationship
        from app.events.events import EventType, log_event
        from app.social.roles import project_role_events, roles_snapshot

        world_id = state["settings"].world.world_id
        # Initiator = the authenticated player's living character (the
        # "initiator alive" validation — _owned_character_by_user filters
        # alive=True and 422s when the player has no living character).
        initiator = _owned_character_by_user(session, user)

        # --- deterministic validations, fixed order, distinct reasons ---
        target = (
            session.query(Character)
            .filter_by(world_id=world_id, id=target_id)
            .first()
        )
        if target is None:
            raise HTTPException(status_code=404, detail="character not found")
        if not target.alive:
            raise HTTPException(status_code=422, detail="target is not alive")
        if target.id == initiator.id:
            raise HTTPException(status_code=422, detail="cannot declare partnership with yourself")
        # Mirror the dialogue endpoint's rule (/dialogue/start): propose to
        # an NPC, never to another player's character.
        if target.user_id is not None:
            raise HTTPException(
                status_code=422,
                detail="cannot declare partnership with a player character",
            )

        def _partnered(char_id: str):
            return (
                session.query(Partnership)
                .filter_by(world_id=world_id)
                .filter(_or(
                    Partnership.character_a_id == char_id,
                    Partnership.character_b_id == char_id,
                ))
                .first()
            )

        if _partnered(initiator.id) is not None:
            raise HTTPException(status_code=422, detail="initiator is already in a partnership")
        if _partnered(target.id) is not None:
            raise HTTPException(status_code=422, detail="target is already in a partnership")

        # Adults only (П4 convention: player creation requires 18+,
        # population.min_age is 18; Character.age is a plain year count).
        if initiator.age < 18 or target.age < 18:
            raise HTTPException(status_code=422, detail="both characters must be adults (18+)")

        # NPC agreement rule — v1 game-design constant above. The canonical
        # pair's Relationship row is read in canonical a<b order only
        # (canonicality is guaranteed by the Relationship CheckConstraint);
        # a missing row means no history → affection 0.
        a, b = sorted([initiator.id, target.id])
        rel = (
            session.query(Relationship)
            .filter_by(world_id=world_id, character_a=a, character_b=b)
            .first()
        )
        affection = rel.affection if rel is not None else 0.0
        initiator_name = f"{initiator.first_name} {initiator.last_name}".strip()
        target_name = f"{target.first_name} {target.last_name}".strip()
        if affection < PARTNERSHIP_MIN_AFFECTION:
            # Deterministic decline: a game outcome, not an error.
            return {
                "accepted": False,
                "reason": (
                    f"{target_name} отклоняет предложение: взаимная симпатия "
                    f"{affection:.0f} ниже порога {PARTNERSHIP_MIN_AFFECTION:.0f}"
                ),
            }

        # Agreement: row + event + role projections for BOTH characters,
        # all committed in ONE transaction (close() without commit on any
        # exception rolls everything back). The DB-level per-character
        # singleton (unique indexes uq_partnerships_world_a/_b) may still
        # fire if a concurrent proposal raced past the 422 checks above —
        # it surfaces as IntegrityError → rollback + 422, never a 500.
        now_ts = _world_now(session)
        try:
            # D2 discipline: pre-mutation snapshots BEFORE the source row lands.
            pre_snapshots = {
                cid: roles_snapshot(session, world_id, cid)
                for cid in sorted({initiator.id, target.id})
            }
            session.add(Partnership(
                world_id=world_id, character_a_id=a, character_b_id=b,
                created_at=now_ts,
            ))
            session.flush()
            event_id = log_event(
                session, world_id, now_ts, EventType.PARTNERSHIP_DECLARED,
                actor_id=initiator.id, target_id=target.id,
                payload={
                    "initiator_id": initiator.id,
                    "initiator_name": initiator_name,
                    "partner_id": target.id,
                    "partner_name": target_name,
                },
            )
            for cid in sorted(pre_snapshots):
                for etype, payload in project_role_events(
                    session, world_id, cid, before=pre_snapshots[cid],
                    cause="partnership_declared", cause_event_id=event_id,
                ):
                    log_event(session, world_id, now_ts, etype, actor_id=cid, payload=payload)
            session.commit()
        except IntegrityError:
            session.rollback()
            raise HTTPException(status_code=422, detail="character is already in a partnership")
        return {
            "accepted": True,
            "partner": {"id": target.id, "name": target_name},
        }


    @app.post("/characters/{cid}/control")
    def set_control(
        cid: str, body: ControlIn,
        user: User = Depends(current_user), session: Session = Depends(db)
    ):
        from app.db.models import CharacterTask
        from app.events.events import EventType, log_event

        if state["settings"].world.presence_authority_enabled:
            # #399 PR4 A2a: legacy control is removed under the flag — the
            # authority adapter owns mode changes. No control_mode write, no
            # task cancellation, no CONTROL_CHANGED event. Flag OFF keeps the
            # legacy path byte-for-byte.
            raise HTTPException(status_code=409, detail="LEGACY_CONTROL_REMOVED")
        if body.mode not in ("AUTONOMOUS", "GUIDED", "DIRECT"):
            raise HTTPException(status_code=422, detail="mode must be AUTONOMOUS|GUIDED|DIRECT")
        character = _owned_character(session, user, cid)
        if character.control_mode == body.mode:
            return {"id": cid, "control_mode": character.control_mode, "cancelled": 0}

        now_ts = _world_now(session)
        cancelled = 0
        if body.mode == "DIRECT":
            # §61: stop AI command — cancel active and planned non-player tasks
            tasks = (
                session.query(CharacterTask)
                .filter(
                    CharacterTask.character_id == cid,
                    CharacterTask.status.in_(("active", "planned")),
                    CharacterTask.source != "player",
                )
                .all()
            )
            from app.actions.lifecycle import settle_offer_for_task
            for t in tasks:
                t.status = "cancelled"
                if t.ends_at is None or t.ends_at > now_ts:
                    t.ends_at = now_ts  # stop the clock: §61 "останавливается"
                settle_offer_for_task(session, t, "cancelled", now_ts)
                cancelled += 1

        log_event(
            session, character.world_id, now_ts, EventType.CONTROL_CHANGED,
            actor_id=cid,
            payload={"user_id": user.id, "from": character.control_mode, "to": body.mode},
        )
        character.control_mode = body.mode
        character.updated_at = now_ts
        session.commit()
        return {"id": cid, "control_mode": body.mode, "cancelled": cancelled}

    # ---------- #205: outfit mode (020 §Outfit / nudity control) ----------

    class OutfitIn(BaseModel):
        outfit_mode: str
        idempotency_key: str | None = None

    @app.patch("/characters/{cid}/outfit")
    def set_outfit(
        cid: str, body: OutfitIn, request: Request,
        user: User = Depends(current_user), session: Session = Depends(db)
    ):
        """#205: per-character outfit mode (owner-only). The prompt fragment
        itself is composed in app/visual/descriptor.py; this endpoint only
        persists the enum. Guardrail phrase / canonical_negative are never
        touched by this field (#119 invariant)."""
        # Same manual-enum pattern as POST /characters/{cid}/control (422).
        if body.outfit_mode not in ("auto", "casual", "formal", "nude"):
            raise HTTPException(
                status_code=422,
                detail="outfit_mode must be auto|casual|formal|nude")
        character = _owned_character(session, user, cid)

        def mutate(current):
            if current.outfit != body.outfit_mode:
                current.outfit = body.outfit_mode
                current.updated_at = _world_now(session)
            return {"id": cid, "outfit_mode": current.outfit or "auto"}

        return _run_command(request, session, user, character, body.model_dump(), 200, mutate)

    # ---------- Direct actions (R5, §80) ----------

    class ActionIn(BaseModel):
        character_id: str
        action_type: str
        params: dict = {}
        # #399 PR4 A2a: flag-ON command-adapter fields. Optional so flag OFF
        # (and the legacy /scene/act caller) keep working byte-for-byte; under
        # the flag ON both are required (409 authority_required when absent).
        expected_epoch: int | None = None
        idempotency_key: str | None = None
        # #461 (A04): explicit player interrupt of the active task. Part of
        # the command intent -- the receipt payload hashes it, so a same-key
        # retry with a flipped flag is COMMAND_CONFLICT. Flag OFF ignores it.
        # Typed ``Any`` so arbitrary JSON (object/list/null) parses instead of
        # 422-ing on the flag-off path, which never reads it; the flag-on
        # branch treats only the JSON boolean ``true`` as consent.
        interrupt: Any = False
        # #479 PR-4D: optional authoritative route quote confirmation (MOVE
        # only): {origin_location_id, destination_id, price, path_hash} from
        # POST /travel/quote. Optional-additive -- absent keeps the legacy
        # body byte-for-byte; typed ``Any`` so flag-OFF legacy bodies never
        # 422 on an unexpected shape (the stale check handles non-dicts).
        quote_context: Any = None

    def _validated_enqueue(
        session: Session, character: Character, action_type: str,
        request_params: dict, now_ts: int,
        *, authority_epoch: int | None = None,
        session_generation: str | None = None,
        now_utc: float | None = None,
        validated_params: dict | None = None,
    ):
        """Authoritative player-action path shared by POST /actions and
        POST /scene/act (#87 A5): the SAME validate() → enqueue_task()
        sequence, so the two endpoints cannot diverge. validate() is
        read-only (world queries + find_path); enqueue_task() is the only
        write here. Returns (task, reject_reason): reject_reason set →
        validate() refused (no mutation happened); task None without a
        reason → the character already has an active task. Caller commits.

        #399 PR4 A2a: the optional authority kwargs are forwarded to
        enqueue_task() so the accepted task is stamped with a
        CharacterTaskAuthority row. idempotency_key is deliberately NOT
        forwarded: the /actions route owns the command receipt (keyed on the
        stable command intent), so enqueue_task()'s internal receipt stays
        disabled and it only validates + stamps authority.

        #461 (A04): ``validated_params`` lets a caller that already ran
        validate() (the interrupt branch) hand the validator's output back;
        when given, the task is enqueued with exactly those params instead of
        the legacy ``{**vparams, **request_params}`` merge."""
        from app.actions.lifecycle import enqueue_task
        from app.actions.validators import validate

        # #532 fix round CRITICAL: reserved server-owned task keys are
        # stripped from player-supplied params before validation/merge —
        # a forged proposal id/role/binding can never bind a task.
        _RESERVED_TASK_KEYS = {
            "resident_proposal_id", "proposal_role",
            "proposal_partner_task_id", "resident_plan_id",
            "resident_revision", "resident_advice_request_id",
            "resident_advice_candidate_id", "food_bindings",
            "chain_id", "restored_until",
        }
        params = {
            k: v for k, v in (request_params or {}).items()
            if k not in _RESERVED_TASK_KEYS
        }
        ok, reason, _needs_move, vparams = validate(
            session, character.world_id, character, action_type, now_ts,
            state["settings"], params=params,
        )
        if not ok:
            return None, reason
        if validated_params is not None:
            enqueue_params = {
                k: v for k, v in validated_params.items()
                if k not in _RESERVED_TASK_KEYS
            }
        else:
            enqueue_params = {**vparams, **params}
        task = enqueue_task(
            session, character.world_id, character, action_type,
            "player", enqueue_params, now_ts, state["settings"],
            authority_epoch=authority_epoch,
            session_generation=session_generation,
            now_utc=now_utc,
        )
        return task, None

    def _actor_events_since(
        session: Session, world_id: str, actor_id: str, after_id: int, limit: int = 10
    ):
        """#87 (A5): WorldEvents logged during THIS request (actor-scoped,
        strictly after the pre-call watermark), so the client can show an
        event line before the scene refresh. enqueue_task() itself logs
        nothing — completion events land later via the tick — so this is
        usually []; the field exists so the UI never guesses."""
        import json as _json

        from app.db.models import WorldEvent

        rows = (
            session.query(WorldEvent)
            .filter(
                WorldEvent.world_id == world_id,
                WorldEvent.actor_id == actor_id,
                WorldEvent.id > after_id,
            )
            .order_by(WorldEvent.id)
            .limit(limit)
            .all()
        )
        from app.events.texts import render_event_texts

        texts = render_event_texts(session, rows)
        return [
            {
                "id": e.id, "event_type": e.event_type, "actor_id": e.actor_id,
                "location_id": e.location_id, "day": e.game_timestamp // 1440,
                "game_timestamp": e.game_timestamp,
                "payload": _json.loads(e.payload) if e.payload else {},
                "text": texts.get(e.id),
            }
            for e in rows
        ]

    @app.post("/actions", status_code=201)
    def post_action(
        body: ActionIn, request: Request,
        user: User = Depends(current_user), session: Session = Depends(db)
    ):
        from app.actions.registry import ACTION_REGISTRY

        character = _owned_character(session, user, body.character_id)
        # #399 PR4 A2a: under the flag the legacy AUTONOMOUS mode gate no
        # longer blocks a joined player (the authority adapter owns the
        # check); flag OFF keeps the exact legacy rejection.
        if character.control_mode == "AUTONOMOUS" and \
                not state["settings"].world.presence_authority_enabled:
            raise HTTPException(
                status_code=409,
                detail="character is AUTONOMOUS; switch to GUIDED or DIRECT first (§61)",
            )
        if not any(a.name == body.action_type for a in ACTION_REGISTRY) and \
                body.action_type != "TRAVEL_EXTERNAL":
            raise HTTPException(status_code=422, detail=f"unknown action_type {body.action_type}")

        semantic = body.model_dump()
        semantic["interrupt"] = body.interrupt is True
        # #479 PR-4D: keep the legacy command-intent digest byte-for-byte when
        # the additive quote_context is absent (no "quote_context": null key).
        if semantic.get("quote_context") is None:
            semantic.pop("quote_context", None)
        if state["settings"].world.presence_authority_enabled:
            # #399 PR4 A2a: the authoritative player-command adapter. The
            # command must carry the caller's live fencing epoch and a stable
            # idempotency key; owner and session generation are NEVER
            # client-supplied — they are derived from the authenticated user
            # under the write lock.
            from app.actions import arbiter
            from app.db.models import (
                CharacterPresence,
                CharacterTask,
                CharacterTaskAuthority,
            )
            from app.presence import lease as _lease

            key = _command_key(request, semantic)
            if body.expected_epoch is None or key is None:
                raise HTTPException(status_code=409, detail="authority_required")
            # Capture the scalars the locked work needs while the read
            # transaction is still live; the request session must be fresh
            # (no active transaction) to take the write lock, so it is
            # rolled back and reused for the serialized transaction.
            user_id = user.id
            char_id = body.character_id
            action_type = body.action_type
            raw_params = body.params
            # #461 review: consent is the JSON boolean ``true`` only --
            # ``"false"``, ``1``, ``{}`` and ``null`` are not consent (BUSY
            # path). Flag OFF never reads the field.
            interrupt = body.interrupt is True
            # #479 PR-4D: additive quote confirmation (MOVE only); absent null
            # keeps the legacy receipt payload hash byte-for-byte.
            quote_context = body.quote_context
            expected_epoch = body.expected_epoch
            idempotency_key = body.idempotency_key or key
            session.rollback()
            # Fence check, receipt read, action resolution, receipt write and
            # the authority stamp share ONE ``serialized`` transaction on the
            # request session; exactly one commit follows the block.
            with _lease.serialized(session):
                live_user = session.get(User, user_id)
                if live_user is None:
                    raise HTTPException(status_code=401, detail="user not found")
                if live_user.disabled:
                    raise HTTPException(status_code=403, detail="account disabled")
                session_generation = live_user.session_generation
                live_char = session.get(Character, char_id)
                if live_char is None:
                    raise HTTPException(status_code=404, detail="character not found")
                if live_char.user_id != user_id:
                    raise HTTPException(status_code=403, detail="not your character")
                # Fence: the caller's epoch must match the LIVE lease epoch.
                presence_row = session.get(CharacterPresence, char_id)
                if presence_row is None or \
                        int(presence_row.epoch) != int(expected_epoch):
                    raise _lease.PresenceError(
                        _lease.PRESENCE_STALE, 409, "authority epoch mismatch"
                    )
                authority_now = arbiter.utc_now(None)
                # The receipt is keyed on the STABLE command intent (the raw
                # command as sent), never on resolved params: a retry of the
                # same command replays the recorded outcome even if the world
                # moved in between.
                receipt_payload = {
                    "route": "actions",
                    "character_id": char_id,
                    "action_type": action_type,
                    "params": raw_params,
                    "interrupt": interrupt,
                }
                if quote_context is not None:
                    receipt_payload["quote_context"] = quote_context
                try:
                    receipt = _lease.get_receipt(
                        session,
                        character_id=char_id,
                        owner_id=user_id,
                        session_generation=session_generation,
                        authority_epoch=expected_epoch,
                        idempotency_key=idempotency_key,
                        now_utc=authority_now,
                    )
                except _lease.PresenceError as exc:
                    raise HTTPException(status_code=exc.status, detail=exc.code)
                scope, common = _locked_receipt(request, session, live_char, user_id, key, semantic)
                if common is not None:
                    return JSONResponse(status_code=common[0], content=common[1])
                if receipt is not None:
                    if _lease._payload_hash(receipt_payload) != receipt["payload_hash"]:
                        # #461 review: receipts written before ``interrupt``
                        # joined the command intent hashed the legacy payload.
                        # A flag-off retry of such a command is a replay, not
                        # a conflict; new receipts keep the inclusive hash.
                        legacy_payload = {
                            "route": receipt_payload["route"],
                            "character_id": receipt_payload["character_id"],
                            "action_type": receipt_payload["action_type"],
                            "params": receipt_payload["params"],
                        }
                        if interrupt or _lease._payload_hash(
                            legacy_payload
                        ) != receipt["payload_hash"]:
                            raise HTTPException(
                                status_code=409, detail=_lease.COMMAND_CONFLICT
                            )
                    outcome = receipt.get("outcome") or {}
                    if (
                        outcome.get("task_type") is not None
                        and outcome.get("status") is not None
                    ):
                        # #461 (A04): the receipt stores the full response
                        # snapshot; replay returns it verbatim -- never the
                        # live row, which ticks may have moved on.
                        result = {
                            "task_id": outcome.get("task_id"),
                            "task_type": outcome["task_type"],
                            "status": outcome["status"],
                        }
                    else:
                        # Legacy receipts stored only task_id: live-read.
                        replayed_id = outcome.get("task_id")
                        replayed = (
                            session.get(CharacterTask, replayed_id)
                            if replayed_id is not None else None
                        )
                        if replayed is None:
                            # A recorded rejection (e.g. an active task existed).
                            raise HTTPException(
                                status_code=409, detail="command_rejected"
                            )
                        result = {
                            "task_id": replayed.id,
                            "task_type": replayed.task_type,
                            "status": replayed.status,
                        }
                else:
                    now_ts = _world_now(session)
                    # #479 PR-4D: confirm validation inside the SAME writer
                    # transaction as the enqueue, BEFORE any mutation. A stale
                    # quote (origin/path/ETA/price changed) refuses with zero
                    # writes and a fresh quote; receipt replay above already
                    # returned the stored snapshot, so replay never goes stale.
                    if action_type == "MOVE" and quote_context is not None:
                        if not isinstance(quote_context, dict):
                            raise HTTPException(
                                status_code=422, detail="invalid quote_context")
                        stale, fresh_quote = _travel_quote_stale(
                            session, live_char,
                            (raw_params or {}).get("location_id"),
                            quote_context, now_ts,
                        )
                        if stale:
                            session.rollback()
                            return JSONResponse(
                                status_code=409,
                                content={
                                    "detail": "ROUTE_STALE",
                                    "quote": fresh_quote,
                                },
                            )
                    active = (
                        session.query(CharacterTask)
                        .filter_by(character_id=char_id, status="active")
                        .first()
                    )
                    pre_validated_params = None
                    needs_move = None
                    move_task = None
                    if active is not None:
                        # #461 (A04): an active task is preempted only by an
                        # explicit interrupt of an interruptible type, and the
                        # NEW command must validate first -- a refused command
                        # never cancels the running one.
                        from app.actions.lifecycle import (
                            INTERRUPTIBLE_TASK_TYPES,
                            WISH_STATUS_CANCELLED,
                            _settle_goal_for_task,
                            activate,
                            cancel_chain_for_task,
                            interrupt_active_task,
                            settle_wish_for_task,
                        )
                        from app.actions.validators import validate

                        if not interrupt:
                            raise HTTPException(status_code=409, detail="BUSY")
                        # #461 review: prisoners make no decisions
                        # (progress_tick skips them) -- an interrupt must not
                        # preempt their work either. Same restriction as the
                        # lifecycle guard, checked before any mutation.
                        if (
                            live_char.prison_until_day is not None
                            and live_char.prison_until_day > now_ts // 1440
                        ):
                            raise HTTPException(status_code=409, detail="BUSY")
                        if active.ends_at is not None and now_ts >= active.ends_at:
                            # #461: an already-due task is the lifecycle's to
                            # settle -- an interrupt must not cancel it (and
                            # withhold its completion effects).
                            raise HTTPException(status_code=409, detail="BUSY")
                        if active.task_type not in INTERRUPTIBLE_TASK_TYPES:
                            raise HTTPException(
                                status_code=409, detail="NOT_INTERRUPTIBLE"
                            )
                        ok, reason, needs_move, pre_validated_params = validate(
                            session, live_char.world_id, live_char,
                            action_type, now_ts, state["settings"],
                            params=raw_params or {},
                        )
                        if not ok:
                            raise HTTPException(
                                status_code=422,
                                detail=f"action not possible: {reason}",
                            )
                        # #461 review: resolve the prerequisite route BEFORE
                        # cancelling anything. An impossible route rejects the
                        # whole command with zero writes (the running task is
                        # untouched); only a resolved path proceeds to
                        # cancel + enqueue MOVE + action.
                        move_path = None
                        move_minutes = None
                        if (
                            needs_move is not None
                            and live_char.location_id != needs_move
                        ):
                            from app.world.seed_world import find_path

                            move_path, move_minutes = find_path(
                                session, live_char.world_id,
                                live_char.location_id, needs_move,
                            )
                            if not move_path:
                                raise HTTPException(
                                    status_code=422,
                                    detail="action not possible: impossible route",
                                )
                        # Everything below shares this serialized transaction:
                        # an exception rolls the restore, the cancellation and
                        # the receipt back together.
                        interrupt_active_task(
                            session, live_char, active, now_ts,
                            state["settings"],
                        )
                        cancelled = cancel_chain_for_task(
                            session, active, "player_interrupt", now_ts
                        )
                        for member in (active, *cancelled):
                            _settle_goal_for_task(
                                session, member, "queued", now_ts,
                                requeue=True,
                            )
                            settle_wish_for_task(
                                session, member, WISH_STATUS_CANCELLED,
                                now_ts, terminal_reason="player_interrupt",
                            )
                        # #461 review: honor the prerequisite MOVE the
                        # validator reported. The replacement action must not
                        # run from the wrong location: enqueue the MOVE first
                        # and let the action stay planned behind it.
                        if move_path:
                            from app.actions.lifecycle import enqueue_task

                            move_task = enqueue_task(
                                session, live_char.world_id, live_char,
                                "MOVE", "player",
                                {
                                    "path": move_path,
                                    "total_minutes": move_minutes,
                                    "from": live_char.location_id,
                                },
                                now_ts, state["settings"],
                                authority_epoch=expected_epoch,
                                session_generation=session_generation,
                                now_utc=authority_now,
                            )
                    task, reject_reason = _validated_enqueue(
                        session, live_char, action_type, raw_params, now_ts,
                        authority_epoch=expected_epoch,
                        session_generation=session_generation,
                        now_utc=authority_now,
                        validated_params=pre_validated_params,
                    )
                    if reject_reason is not None:
                        raise HTTPException(
                            status_code=422,
                            detail=f"action not possible: {reject_reason}",
                        )
                    if task is None:
                        raise HTTPException(
                            status_code=409,
                            detail="character already has an active task",
                        )
                    if active is not None:
                        # #461 (A04): the replacement command runs NEXT -- an
                        # older planned task must not start first. activate()
                        # still applies the full candidate check loop. With a
                        # prerequisite MOVE queued, the MOVE is the one that
                        # starts now; the action follows it on completion.
                        # #461 review: MOVE -> action is one dependency chain
                        # rooted at the MOVE. enqueue_task() stamped both
                        # authority rows (authority_epoch above), so the link
                        # is a server-side write in this same transaction; the
                        # reader honors authority chain_id for any source.
                        if move_task is not None and task is not None:
                            chain_id = str(move_task.id)
                            for member_id in (move_task.id, task.id):
                                authority_row = session.get(
                                    CharacterTaskAuthority, member_id
                                )
                                if authority_row is not None:
                                    authority_row.chain_id = chain_id
                        activate(
                            session, live_char, now_ts, state["settings"],
                            authority_epoch=expected_epoch,
                            session_generation=session_generation,
                            now_utc=authority_now,
                            prefer_task_id=(
                                move_task.id if move_task is not None
                                else task.id
                            ),
                        )
                    try:
                        _lease.put_receipt(
                            session,
                            character_id=char_id,
                            owner_id=user_id,
                            session_generation=session_generation,
                            authority_epoch=expected_epoch,
                            idempotency_key=idempotency_key,
                            payload=receipt_payload,
                            outcome={
                                "task_id": task.id,
                                "task_type": task.task_type,
                                "status": task.status,
                            },
                            now_utc=authority_now,
                        )
                    except _lease.PresenceError as exc:
                        raise HTTPException(status_code=exc.status, detail=exc.code)
                    result = {
                        "task_id": task.id,
                        "task_type": task.task_type,
                        "status": task.status,
                    }
                _record_locked(request, session, scope, 201, result)
            session.commit()
            return result

        def mutate(current):
            if current.control_mode == "AUTONOMOUS":
                raise HTTPException(
                    409, "character is AUTONOMOUS; switch to GUIDED or DIRECT first (§61)",
                )
            # #479 PR-4D: flag-OFF confirm validation runs inside the
            # command_receipts execute transaction (same transaction as the
            # enqueue). Stale -> 409 with fresh quote, zero writes; receipt
            # replay happens in execute_command before mutate is called.
            if body.action_type == "MOVE" and body.quote_context is not None:
                if not isinstance(body.quote_context, dict):
                    raise HTTPException(
                        status_code=422, detail="invalid quote_context")
                stale, fresh_quote = _travel_quote_stale(
                    session, current,
                    (body.params or {}).get("location_id")
                    if isinstance(body.params, dict) else None,
                    body.quote_context, _world_now(session),
                )
                if stale:
                    return JSONResponse(
                        status_code=409,
                        content={"detail": "ROUTE_STALE", "quote": fresh_quote},
                    )
            task, reject_reason = _validated_enqueue(
                session, current, body.action_type, body.params, _world_now(session),
            )
            if reject_reason is not None:
                raise HTTPException(422, f"action not possible: {reject_reason}")
            if task is None:
                raise HTTPException(409, "character already has an active task")
            return {"task_id": task.id, "task_type": task.task_type, "status": task.status}

        return _run_command(request, session, user, character, semantic, 201, mutate)

    @app.get("/actions/{task_id}")
    def get_action(
        task_id: str, user: User = Depends(current_user), session: Session = Depends(db)
    ):
        from app.db.models import CharacterTask

        task = session.get(CharacterTask, int(task_id))
        if task is None:
            raise HTTPException(status_code=404, detail="task not found")
        character = (
            session.query(Character).filter_by(id=task.character_id).first()
        )
        if character is None or character.user_id != user.id:
            raise HTTPException(status_code=403, detail="not your character")
        return {
            "task_id": task.id, "task_type": task.task_type, "status": task.status,
            "source": task.source, "started_at": task.started_at, "ends_at": task.ends_at,
        }

    # ---------- #400 W2-B (026 §6): flag-gated wish commands ----------
    # Registered ONLY while ``world.presence_authority_enabled`` is on -- the
    # same pattern as the presence actor routes. Flag OFF keeps the legacy
    # surface byte-equivalent: no wish route exists (404) and nothing is
    # written. A wish is a PROPOSAL: proposing never creates a task, and only
    # an explicit owner accept command turns it into one planned task.

    class WishProposeIn(BaseModel):
        action_type: str
        params: dict = {}
        source_text: str
        reason: str
        dedup_key: str
        context_revision: int
        authority_epoch: int | None = None
        valid_until_game: int | None = None

    class WishCommandIn(BaseModel):
        authority_epoch: int | None = None
        idempotency_key: str | None = None
        context_revision: int | None = None

    if settings.world.presence_authority_enabled:

        @app.post("/characters/{cid}/wishes", status_code=201)
        def propose_wish_route(
            cid: str, body: WishProposeIn,
            user: User = Depends(current_user), session: Session = Depends(db),
        ):
            """Record one grounded wish proposal (R1: no execution)."""
            from app.actions.lifecycle import propose_wish
            from app.presence import lease as _lease

            character = _owned_character(session, user, cid)
            if body.authority_epoch is None:
                raise HTTPException(status_code=409, detail="authority_required")
            # The request session must be fresh (no active transaction) to
            # take the write lock, so the read above is rolled back and the
            # session is reused for the serialized transaction.
            user_id = user.id
            char_id = character.id
            session.rollback()
            # Proposal write and dedup read share ONE serialized transaction;
            # exactly one commit follows the block.
            with _lease.serialized(session):
                live_user = session.get(User, user_id)
                if live_user is None:
                    raise HTTPException(status_code=401, detail="user not found")
                if live_user.disabled:
                    raise HTTPException(status_code=403, detail="account disabled")
                live_char = session.get(Character, char_id)
                if live_char is None:
                    raise HTTPException(status_code=404, detail="character not found")
                if live_char.user_id != user_id:
                    raise HTTPException(status_code=403, detail="not your character")
                try:
                    wish = propose_wish(
                        session,
                        settings.world.world_id,
                        live_char,
                        action_type=body.action_type,
                        params=body.params,
                        source_text=body.source_text,
                        reason=body.reason,
                        dedup_key=body.dedup_key,
                        context_revision=body.context_revision,
                        authority_epoch=body.authority_epoch,
                        session_generation=live_user.session_generation,
                        game_timestamp=_world_now(session),
                        settings=settings,
                        valid_until_game=body.valid_until_game,
                    )
                except _lease.PresenceError as exc:
                    raise HTTPException(status_code=exc.status, detail=exc.code)
                result = {
                    "wish_id": wish.id if wish is not None else None,
                    "status": wish.status if wish is not None else None,
                    "task_id": wish.task_id if wish is not None else None,
                }
            session.commit()
            return result

        def _wish_command(request, session, user, cid, wid, body, *, accept):
            from app.actions import arbiter
            from app.actions.lifecycle import accept_wish, defer_wish
            from app.presence import lease as _lease

            _owned_character(session, user, cid)
            semantic = {"context_revision": body.context_revision} if accept else {}
            key = _command_key(request, body.model_dump())
            if body.authority_epoch is None or key is None:
                raise HTTPException(status_code=409, detail="authority_required")
            user_id, generation = user.id, user.session_generation
            legacy_key = body.idempotency_key or key
            session.rollback()
            with _lease.serialized(session):
                character = _command_scope(session, user_id, generation, cid)
                now = arbiter.utc_now(None)
                # Check live fencing even when a transport receipt already exists.
                _lease.get_receipt(
                    session, character_id=cid, owner_id=user_id,
                    session_generation=generation, authority_epoch=body.authority_epoch,
                    idempotency_key=legacy_key, now_utc=now,
                )
                scope, common = _locked_receipt(request, session, character, user_id, key, semantic)
                if common is not None:
                    return JSONResponse(status_code=common[0], content=common[1])
                operation = accept_wish if accept else defer_wish
                result = operation(
                    session, character.world_id, character, wid, _world_now(session), settings,
                    authority_epoch=body.authority_epoch, session_generation=generation,
                    idempotency_key=legacy_key, now_utc=now, **semantic,
                )
                _record_locked(request, session, scope, 200, result)
            session.commit()
            return result

        @app.post("/characters/{cid}/wishes/{wid}/accept")
        def accept_wish_route(
            cid: str, wid: int, body: WishCommandIn, request: Request,
            user: User = Depends(current_user), session: Session = Depends(db),
        ):
            return _wish_command(request, session, user, cid, wid, body, accept=True)

        @app.post("/characters/{cid}/wishes/{wid}/defer")
        def defer_wish_route(
            cid: str, wid: int, body: WishCommandIn, request: Request,
            user: User = Depends(current_user), session: Session = Depends(db),
        ):
            return _wish_command(request, session, user, cid, wid, body, accept=False)

    # ---------- #82 (A3): free-text destination → authoritative MOVE ----------

    class TravelPlanIn(BaseModel):
        text: str
        # #399 PR4 A2b-1: flag-ON command-adapter fields. Optional so flag OFF
        # keeps working byte-for-byte; under the flag ON both are required
        # (409 authority_required when absent).
        expected_epoch: int | None = None
        idempotency_key: str | None = None

    @app.post("/travel/plan", status_code=201)
    def travel_plan(
        body: TravelPlanIn, request: Request,
        user: User = Depends(current_user),
        session: Session = Depends(db),
    ):
        """Ground free text against canonical locations and create the SAME
        authoritative MOVE as a direct map click (reuse of the fixed
        validate() MOVE path — the two endpoints cannot diverge).

        Deterministic only (LLM disabled in this slice). 422 payloads:
        {"detail": "unknown destination"} | {"detail": "impossible route"} |
        {"detail": "ambiguous destination", "options": [names]} — no state
        mutation on any 422.
        """
        from fastapi.responses import JSONResponse

        from app.actions.lifecycle import enqueue_task
        from app.actions.validators import validate
        from app.api.intent import ground_destination

        text = (body.text or "").strip()
        if not text or len(text) > 2000:
            return JSONResponse(
                status_code=422, content={"detail": "unknown destination"})
        character = _owned_character_by_user(session, user)
        # #399 PR4 A2a: under the flag the legacy AUTONOMOUS mode gate no
        # longer blocks a joined player (the authority adapter owns the
        # check); flag OFF keeps the exact legacy rejection.
        if character.control_mode == "AUTONOMOUS" and \
                not state["settings"].world.presence_authority_enabled:
            raise HTTPException(
                status_code=409,
                detail="character is AUTONOMOUS; switch to GUIDED or DIRECT first (§61)",
            )

        semantic = {"text": text, "idempotency_key": body.idempotency_key}
        if state["settings"].world.presence_authority_enabled:
            # #399 PR4 A2b-1: the authoritative player-command adapter — the
            # SAME fence+receipt contract as POST /actions (A2a). The stable
            # command intent is the raw destination text + character; owner
            # and session generation are NEVER client-supplied (derived from
            # the authenticated user under the write lock).
            from app.actions import arbiter
            from app.db.models import CharacterPresence, CharacterTask
            from app.presence import lease as _lease

            key = _command_key(request, semantic)
            if body.expected_epoch is None or key is None:
                raise HTTPException(status_code=409, detail="authority_required")
            # Capture the scalars the locked work needs while the read
            # transaction is still live; the request session must be fresh
            # (no active transaction) to take the write lock, so it is
            # rolled back and reused for the serialized transaction.
            user_id = user.id
            char_id = character.id
            expected_epoch = body.expected_epoch
            idempotency_key = body.idempotency_key or key
            session.rollback()
            # Fence check, receipt read, destination grounding, MOVE
            # validation, receipt write and the authority stamp share ONE
            # ``serialized`` transaction on the request session; exactly one
            # commit follows the block.
            with _lease.serialized(session):
                live_user = session.get(User, user_id)
                if live_user is None:
                    raise HTTPException(status_code=401, detail="user not found")
                if live_user.disabled:
                    raise HTTPException(status_code=403, detail="account disabled")
                session_generation = live_user.session_generation
                live_char = session.get(Character, char_id)
                if live_char is None:
                    raise HTTPException(status_code=404, detail="character not found")
                if live_char.user_id != user_id:
                    raise HTTPException(status_code=403, detail="not your character")
                # Fence: the caller's epoch must match the LIVE lease epoch.
                presence_row = session.get(CharacterPresence, char_id)
                if presence_row is None or \
                        int(presence_row.epoch) != int(expected_epoch):
                    raise _lease.PresenceError(
                        _lease.PRESENCE_STALE, 409, "authority epoch mismatch"
                    )
                authority_now = arbiter.utc_now(None)
                # The receipt is keyed on the STABLE command intent (the raw
                # destination text as sent), never on the resolved location:
                # a retry of the same command replays the recorded outcome
                # even if the world moved in between.
                receipt_payload = {
                    "route": "travel_plan",
                    "character_id": char_id,
                    "text": text,
                }
                try:
                    receipt = _lease.get_receipt(
                        session,
                        character_id=char_id,
                        owner_id=user_id,
                        session_generation=session_generation,
                        authority_epoch=expected_epoch,
                        idempotency_key=idempotency_key,
                        now_utc=authority_now,
                    )
                except _lease.PresenceError as exc:
                    raise HTTPException(status_code=exc.status, detail=exc.code)
                scope, common = _locked_receipt(request, session, live_char, user_id, key, semantic)
                if common is not None:
                    return JSONResponse(status_code=common[0], content=common[1])
                if receipt is not None:
                    if _lease._payload_hash(receipt_payload) != receipt["payload_hash"]:
                        raise HTTPException(
                            status_code=409, detail=_lease.COMMAND_CONFLICT
                        )
                    outcome = receipt.get("outcome", {})
                    replayed_id = outcome.get("task_id")
                    replayed = (
                        session.get(CharacterTask, replayed_id)
                        if replayed_id is not None else None
                    )
                    if replayed is None:
                        # A recorded rejection (e.g. an active task existed).
                        raise HTTPException(
                            status_code=409, detail="command_rejected"
                        )
                    result = {
                        "location_id": outcome.get("location_id"),
                        "name": outcome.get("name"),
                        "travel_minutes": outcome.get("travel_minutes"),
                        "task_id": replayed.id,
                        "task_type": replayed.task_type,
                        "status": replayed.status,
                    }
                else:
                    resolved = ground_destination(
                        session, live_char.world_id, state["settings"], text)
                    if isinstance(resolved, dict):
                        # {"detail": ...} | {"detail": ..., "options": [...]}
                        # — read-only refusal, no mutation, no receipt.
                        session.rollback()
                        return JSONResponse(status_code=422, content=resolved)
                    now_ts = _world_now(session)
                    ok, reason, _needs_move, vparams = validate(
                        session, live_char.world_id, live_char, "MOVE", now_ts,
                        state["settings"], params={"location_id": resolved.id},
                    )
                    if not ok:
                        session.rollback()
                        return JSONResponse(
                            status_code=422, content={"detail": reason})
                    task = enqueue_task(
                        session, live_char.world_id, live_char, "MOVE", "player",
                        {**vparams}, now_ts, state["settings"],
                        authority_epoch=expected_epoch,
                        session_generation=session_generation,
                        now_utc=authority_now,
                    )
                    if task is None:
                        raise HTTPException(
                            status_code=409,
                            detail="character already has an active task")
                    try:
                        _lease.put_receipt(
                            session,
                            character_id=char_id,
                            owner_id=user_id,
                            session_generation=session_generation,
                            authority_epoch=expected_epoch,
                            idempotency_key=idempotency_key,
                            payload=receipt_payload,
                            outcome={
                                "task_id": task.id,
                                "location_id": resolved.id,
                                "name": resolved.name,
                                "travel_minutes": vparams.get("total_minutes"),
                            },
                            now_utc=authority_now,
                        )
                    except _lease.PresenceError as exc:
                        raise HTTPException(status_code=exc.status, detail=exc.code)
                    result = {
                        "location_id": resolved.id, "name": resolved.name,
                        "travel_minutes": vparams.get("total_minutes"),
                        "task_id": task.id, "task_type": task.task_type,
                        "status": task.status,
                    }
                _record_locked(request, session, scope, 201, result)
            session.commit()
            return result

        def mutate(current):
            if current.control_mode == "AUTONOMOUS":
                raise HTTPException(
                    409, "character is AUTONOMOUS; switch to GUIDED or DIRECT first (§61)",
                )
            resolved = ground_destination(session, current.world_id, state["settings"], text)
            if isinstance(resolved, dict):
                return JSONResponse(status_code=422, content=resolved)
            now_ts = _world_now(session)
            ok, reason, _, vparams = validate(
                session, current.world_id, current, "MOVE", now_ts,
                state["settings"], params={"location_id": resolved.id},
            )
            if not ok:
                return JSONResponse(status_code=422, content={"detail": reason})
            task = enqueue_task(
                session, current.world_id, current, "MOVE", "player",
                {**vparams}, now_ts, state["settings"],
            )
            if task is None:
                raise HTTPException(409, "character already has an active task")
            return {
                "location_id": resolved.id, "name": resolved.name,
                "travel_minutes": vparams.get("total_minutes"),
                "task_id": task.id, "task_type": task.task_type, "status": task.status,
            }

        return _run_command(request, session, user, character, semantic, 201, mutate)

    # ---------- #479 PR-4D: quote, stop, reroute ----------

    class TravelQuoteIn(BaseModel):
        character_id: str
        # Typed Any so an unknown/garbage destination maps to the stable
        # 422 ROUTE_UNREACHABLE instead of a pydantic shape error.
        location_id: Any

    @app.post("/travel/quote")
    def travel_quote(
        body: TravelQuoteIn, user: User = Depends(current_user),
        session: Session = Depends(db),
    ):
        """#479 PR-4D: read-only authoritative route quote (NOT a plan).

        Same read-only MOVE validation as the enqueue path; ZERO writes (no
        task, event, receipt or character mutation). Fields:
        destination_id, origin_id, path, price (0), price_unit ("free"),
        eta_game_minutes, obstacles (always [] — no obstacle model in the
        LocationLink graph), alternatives (≤3 one-hop destinations with ETA),
        quote_context. Unreachable/unknown/same-location destination ->
        422 {"detail": "ROUTE_UNREACHABLE"}.
        """
        character = _owned_character(session, user, body.character_id)
        quote = _build_travel_quote(
            session, character, body.location_id, _world_now(session),
        )
        if quote is None:
            raise HTTPException(status_code=422, detail="ROUTE_UNREACHABLE")
        return quote

    class TravelStopIn(BaseModel):
        character_id: str
        # Flag-ON authority fields (same contract as POST /actions): optional
        # so flag OFF keeps working; flag ON requires both.
        expected_epoch: int | None = None
        idempotency_key: str | None = None

    @app.post("/travel/stop")
    def travel_stop(
        body: TravelStopIn, request: Request,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        """#479 PR-4D: stop the active MOVE (owner only).

        Reuses the #461 interrupt lifecycle: the active MOVE task is
        cancelled (reason player_interrupt), its planned chain is cancelled
        and goals/wishes are settled — the character stays at its ORIGIN
        location (no intermediate position; only MOVE completion applies a
        destination). No active MOVE -> 409 NO_ACTIVE_MOVE; an already-due
        MOVE -> 409 BUSY (the lifecycle settles it). Receipt-wrapped like
        POST /actions under both flags.
        """
        from app.db.models import CharacterTask

        character = _owned_character(session, user, body.character_id)
        semantic = body.model_dump()
        if state["settings"].world.presence_authority_enabled:
            from app.actions import arbiter
            from app.db.models import CharacterPresence
            from app.presence import lease as _lease

            key = _command_key(request, semantic)
            if body.expected_epoch is None or key is None:
                raise HTTPException(status_code=409, detail="authority_required")
            user_id = user.id
            char_id = body.character_id
            expected_epoch = body.expected_epoch
            idempotency_key = body.idempotency_key or key
            session.rollback()
            with _lease.serialized(session):
                live_user = session.get(User, user_id)
                if live_user is None:
                    raise HTTPException(status_code=401, detail="user not found")
                if live_user.disabled:
                    raise HTTPException(status_code=403, detail="account disabled")
                session_generation = live_user.session_generation
                live_char = session.get(Character, char_id)
                if live_char is None:
                    raise HTTPException(status_code=404, detail="character not found")
                if live_char.user_id != user_id:
                    raise HTTPException(status_code=403, detail="not your character")
                presence_row = session.get(CharacterPresence, char_id)
                if presence_row is None or \
                        int(presence_row.epoch) != int(expected_epoch):
                    raise _lease.PresenceError(
                        _lease.PRESENCE_STALE, 409, "authority epoch mismatch"
                    )
                authority_now = arbiter.utc_now(None)
                receipt_payload = {
                    "route": "travel_stop",
                    "character_id": char_id,
                }
                try:
                    receipt = _lease.get_receipt(
                        session,
                        character_id=char_id,
                        owner_id=user_id,
                        session_generation=session_generation,
                        authority_epoch=expected_epoch,
                        idempotency_key=idempotency_key,
                        now_utc=authority_now,
                    )
                except _lease.PresenceError as exc:
                    raise HTTPException(status_code=exc.status, detail=exc.code)
                scope, common = _locked_receipt(
                    request, session, live_char, user_id, key, semantic)
                if common is not None:
                    return JSONResponse(status_code=common[0], content=common[1])
                if receipt is not None:
                    if _lease._payload_hash(receipt_payload) != receipt["payload_hash"]:
                        raise HTTPException(
                            status_code=409, detail=_lease.COMMAND_CONFLICT)
                    outcome = receipt.get("outcome") or {}
                    result = {
                        "task_id": outcome.get("task_id"),
                        "task_type": outcome.get("task_type"),
                        "status": outcome.get("status"),
                        "location_id": outcome.get("location_id"),
                    }
                    _record_locked(request, session, scope, 200, result)
                else:
                    now_ts = _world_now(session)
                    active = (
                        session.query(CharacterTask)
                        .filter_by(character_id=char_id, status="active")
                        .first()
                    )
                    if active is None or active.task_type != "MOVE":
                        raise HTTPException(
                            status_code=409, detail="NO_ACTIVE_MOVE")
                    if active.ends_at is not None and now_ts >= active.ends_at:
                        raise HTTPException(status_code=409, detail="BUSY")
                    _stop_active_move(session, live_char, active, now_ts)
                    result = {
                        "task_id": active.id,
                        "task_type": active.task_type,
                        "status": active.status,
                        "location_id": live_char.location_id,
                    }
                    try:
                        _lease.put_receipt(
                            session,
                            character_id=char_id,
                            owner_id=user_id,
                            session_generation=session_generation,
                            authority_epoch=expected_epoch,
                            idempotency_key=idempotency_key,
                            payload=receipt_payload,
                            outcome=result,
                            now_utc=authority_now,
                        )
                    except _lease.PresenceError as exc:
                        raise HTTPException(status_code=exc.status, detail=exc.code)
                    _record_locked(request, session, scope, 200, result)
            session.commit()
            return result

        def mutate(current):
            if current.control_mode == "AUTONOMOUS":
                raise HTTPException(
                    409, "character is AUTONOMOUS; switch to GUIDED or DIRECT first (§61)",
                )
            active = (
                session.query(CharacterTask)
                .filter_by(character_id=current.id, status="active")
                .first()
            )
            if active is None or active.task_type != "MOVE":
                raise HTTPException(status_code=409, detail="NO_ACTIVE_MOVE")
            now_ts = _world_now(session)
            if active.ends_at is not None and now_ts >= active.ends_at:
                raise HTTPException(status_code=409, detail="BUSY")
            _stop_active_move(session, current, active, now_ts)
            return {
                "task_id": active.id,
                "task_type": active.task_type,
                "status": active.status,
                "location_id": current.location_id,
            }

        return _run_command(request, session, user, character, semantic, 200, mutate)

    class TravelRerouteIn(BaseModel):
        character_id: str
        location_id: Any
        quote_context: Any = None
        expected_epoch: int | None = None
        idempotency_key: str | None = None

    def _execute_reroute(
        session, current, dest_raw, quote_context, now_ts, *,
        authority_epoch=None, session_generation=None, authority_now=None,
    ):
        """#479 PR-4D atomic reroute body (caller owns the transaction/commit).

        * quote_context present -> stale check FIRST: 409 ROUTE_STALE with a
          fresh quote, zero writes (the running MOVE is untouched).
        * validate the new MOVE before cancelling anything.
        * active MOVE -> interrupt machinery (#461) then enqueue the new MOVE
          and activate it immediately (prefer_task_id), exactly like the
          interrupt replacement path.
        * active non-MOVE -> 409 NOT_INTERRUPTIBLE; no active -> plain MOVE
          enqueue (planned, like POST /actions).
        """
        from app.actions.lifecycle import activate, enqueue_task
        from app.actions.validators import validate
        from app.db.models import CharacterTask

        if quote_context is not None:
            if not isinstance(quote_context, dict):
                raise HTTPException(status_code=422, detail="invalid quote_context")
            stale, fresh_quote = _travel_quote_stale(
                session, current, dest_raw, quote_context, now_ts,
            )
            if stale:
                return JSONResponse(
                    status_code=409,
                    content={"detail": "ROUTE_STALE", "quote": fresh_quote},
                )
        ok, reason, _needs_move, vparams = validate(
            session, current.world_id, current, "MOVE", now_ts,
            state["settings"], params={"location_id": dest_raw},
        )
        if not ok:
            raise HTTPException(
                status_code=422, detail=f"action not possible: {reason}")
        active = (
            session.query(CharacterTask)
            .filter_by(character_id=current.id, status="active")
            .first()
        )
        if active is not None:
            if active.task_type != "MOVE":
                raise HTTPException(status_code=409, detail="NOT_INTERRUPTIBLE")
            if active.ends_at is not None and now_ts >= active.ends_at:
                raise HTTPException(status_code=409, detail="BUSY")
            if (
                current.prison_until_day is not None
                and current.prison_until_day > now_ts // 1440
            ):
                raise HTTPException(status_code=409, detail="BUSY")
            _stop_active_move(session, current, active, now_ts)
        task = enqueue_task(
            session, current.world_id, current, "MOVE", "player",
            {**vparams}, now_ts, state["settings"],
            authority_epoch=authority_epoch,
            session_generation=session_generation,
            now_utc=authority_now,
        )
        if task is None:
            raise HTTPException(
                status_code=409, detail="character already has an active task")
        if active is not None:
            activate(
                session, current, now_ts, state["settings"],
                authority_epoch=authority_epoch,
                session_generation=session_generation,
                now_utc=authority_now,
                prefer_task_id=task.id,
            )
        return {
            "task_id": task.id,
            "task_type": task.task_type,
            "status": task.status,
            "destination_id": int(vparams["path"][-1]),
            "eta_game_minutes": vparams.get("total_minutes"),
            "interrupted_task_id": active.id if active is not None else None,
        }

    @app.post("/travel/reroute")
    def travel_reroute(
        body: TravelRerouteIn, request: Request,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        """#479 PR-4D: atomically stop the active MOVE and enqueue a new MOVE.

        Body: {character_id, location_id, quote_context?} (+ flag-ON authority
        fields expected_epoch/idempotency_key; Idempotency-Key header supported
        via command_receipts on flag OFF and the presence receipt on flag ON).
        Stale quote -> 409 ROUTE_STALE + fresh quote, no changes; replay with
        the same key returns the stored outcome; no active MOVE -> plain MOVE
        enqueue; active non-MOVE -> 409 NOT_INTERRUPTIBLE.
        """
        character = _owned_character(session, user, body.character_id)
        semantic = body.model_dump()
        if semantic.get("quote_context") is None:
            semantic.pop("quote_context", None)
        if state["settings"].world.presence_authority_enabled:
            from app.actions import arbiter
            from app.db.models import CharacterPresence
            from app.presence import lease as _lease

            key = _command_key(request, semantic)
            if body.expected_epoch is None or key is None:
                raise HTTPException(status_code=409, detail="authority_required")
            user_id = user.id
            char_id = body.character_id
            raw_dest = body.location_id
            quote_context = body.quote_context
            expected_epoch = body.expected_epoch
            idempotency_key = body.idempotency_key or key
            session.rollback()
            with _lease.serialized(session):
                live_user = session.get(User, user_id)
                if live_user is None:
                    raise HTTPException(status_code=401, detail="user not found")
                if live_user.disabled:
                    raise HTTPException(status_code=403, detail="account disabled")
                session_generation = live_user.session_generation
                live_char = session.get(Character, char_id)
                if live_char is None:
                    raise HTTPException(status_code=404, detail="character not found")
                if live_char.user_id != user_id:
                    raise HTTPException(status_code=403, detail="not your character")
                presence_row = session.get(CharacterPresence, char_id)
                if presence_row is None or \
                        int(presence_row.epoch) != int(expected_epoch):
                    raise _lease.PresenceError(
                        _lease.PRESENCE_STALE, 409, "authority epoch mismatch"
                    )
                authority_now = arbiter.utc_now(None)
                receipt_payload = {
                    "route": "travel_reroute",
                    "character_id": char_id,
                    "location_id": raw_dest,
                }
                if quote_context is not None:
                    receipt_payload["quote_context"] = quote_context
                try:
                    receipt = _lease.get_receipt(
                        session,
                        character_id=char_id,
                        owner_id=user_id,
                        session_generation=session_generation,
                        authority_epoch=expected_epoch,
                        idempotency_key=idempotency_key,
                        now_utc=authority_now,
                    )
                except _lease.PresenceError as exc:
                    raise HTTPException(status_code=exc.status, detail=exc.code)
                scope, common = _locked_receipt(
                    request, session, live_char, user_id, key, semantic)
                if common is not None:
                    return JSONResponse(status_code=common[0], content=common[1])
                if receipt is not None:
                    if _lease._payload_hash(receipt_payload) != receipt["payload_hash"]:
                        raise HTTPException(
                            status_code=409, detail=_lease.COMMAND_CONFLICT)
                    outcome = receipt.get("outcome") or {}
                    result = {
                        "task_id": outcome.get("task_id"),
                        "task_type": outcome.get("task_type"),
                        "status": outcome.get("status"),
                        "destination_id": outcome.get("destination_id"),
                        "eta_game_minutes": outcome.get("eta_game_minutes"),
                        "interrupted_task_id": outcome.get("interrupted_task_id"),
                    }
                    _record_locked(request, session, scope, 200, result)
                else:
                    now_ts = _world_now(session)
                    outcome = _execute_reroute(
                        session, live_char, raw_dest, quote_context, now_ts,
                        authority_epoch=expected_epoch,
                        session_generation=session_generation,
                        authority_now=authority_now,
                    )
                    if isinstance(outcome, JSONResponse):
                        session.rollback()
                        return outcome
                    result = outcome
                    try:
                        _lease.put_receipt(
                            session,
                            character_id=char_id,
                            owner_id=user_id,
                            session_generation=session_generation,
                            authority_epoch=expected_epoch,
                            idempotency_key=idempotency_key,
                            payload=receipt_payload,
                            outcome=result,
                            now_utc=authority_now,
                        )
                    except _lease.PresenceError as exc:
                        raise HTTPException(status_code=exc.status, detail=exc.code)
                    _record_locked(request, session, scope, 200, result)
            session.commit()
            return result

        def mutate(current):
            if current.control_mode == "AUTONOMOUS":
                raise HTTPException(
                    409, "character is AUTONOMOUS; switch to GUIDED or DIRECT first (§61)",
                )
            outcome = _execute_reroute(
                session, current, body.location_id, body.quote_context,
                _world_now(session),
            )
            if isinstance(outcome, JSONResponse):
                return outcome
            return outcome

        return _run_command(request, session, user, character, semantic, 200, mutate)

    # ---------- #87 (A5): free-text scene action ----------

    class SceneActIn(BaseModel):
        text: str
        # #399 PR4 A2b-1: flag-ON command-adapter fields. Optional so flag OFF
        # keeps working byte-for-byte; under the flag ON both are required
        # (409 authority_required when absent).
        expected_epoch: int | None = None
        idempotency_key: str | None = None

    class CreatureInteractIn(BaseModel):
        # #477 PR-6: pet | call | gaze. character_id is optional (defaults to
        # the caller's own living character); a foreign id is denied.
        action: str
        character_id: str | None = None
        expected_epoch: int | None = None
        idempotency_key: str | None = None

    # scene intent → registry action_type (IDLE is NOT here — see below).
    _SCENE_TASK_TYPES = {
        "move": "MOVE", "socialize": "SOCIALIZE", "sleep": "SLEEP",
        "eat": "EAT", "drink": "DRINK", "buy": "BUY_ITEM",
    }

    def _scene_act_wear(
        session: Session, wid: str, character: Character, kind: str,
        params: dict, watermark: int,
    ):
        """A5 wear/take-off: resolve the OWN wearable (the only writer is
        toggle_wear — the SAME path POST /wear uses) and toggle it. No task
        is created; the worn-flag flip is the whole mutation. The intent
        maps to the expected outcome: «надеть» picks an object that is not
        worn yet, «снять» a worn one (toggle_wear itself stays a toggle).
        The caller owns the commit (flag OFF: the route's commit; flag ON:
        the single commit after the serialized block — never inside the
        lock). Returns ``(status_code, content, outcome)``: ``outcome`` is
        ``{"wear": object_id, "worn": bool}`` on a successful toggle (the
        flag-ON adapter records it as the command receipt) and None on a
        refusal (no mutation, nothing to replay)."""
        import json as _json

        from fastapi.responses import JSONResponse

        from app.db.models import WorldObject
        from app.social.clothing import WearError, toggle_wear

        interpretation = {"intent": kind, "params": params}
        wtype = params.get("wearable")
        if not wtype:
            return 200, JSONResponse(status_code=200, content={
                "ok": False, "reason": "not_possible",
                "detail": "Вещь не распознана (каталог: jacket/куртка, "
                          "boots/сапоги, hat/шляпа).",
                "interpretation": interpretation, "events": [],
            }), None
        own = (
            session.query(WorldObject)
            .filter(
                WorldObject.world_id == wid,
                WorldObject.owner_character_id == character.id,
                WorldObject.object_type == wtype,
            )
            .order_by(WorldObject.id)
            .all()
        )
        want_worn = kind == "wear"
        pick = None
        for obj in own:
            try:
                meta = _json.loads(obj.object_metadata or "{}")
            except (ValueError, TypeError):
                meta = {}
            if isinstance(meta, dict) and bool(meta.get("worn")) != want_worn:
                pick = obj
                break
        if pick is None:
            if own:
                detail = "Уже надето." if want_worn else "Вещь не надета."
            else:
                detail = f"Нет такой вещи: {wtype}."
            return 200, JSONResponse(status_code=200, content={
                "ok": False, "reason": "not_possible", "detail": detail,
                "interpretation": interpretation, "events": [],
            }), None
        try:
            result = toggle_wear(session, wid, character.id, pick.id)
        except WearError as exc:
            session.rollback()
            return 200, JSONResponse(status_code=200, content={
                "ok": False, "reason": "not_possible", "detail": exc.code,
                "interpretation": interpretation, "events": [],
            }), None
        return 201, JSONResponse(status_code=201, content={
            "ok": True, "action": kind, "object_id": pick.id,
            "worn": result["worn"], "slot": result["slot"],
            "interpretation": interpretation,
            "events": _actor_events_since(session, wid, character.id, watermark),
        }), {"wear": pick.id, "worn": result["worn"]}

    def _scene_act_resolve(
        session: Session, character: Character, intent: dict,
        *, authority_epoch: int | None = None,
        session_generation: str | None = None,
        now_utc: float | None = None,
    ):
        """#87 (A5) + #399 PR4 A2b-1: interpret a scene intent and resolve it
        to a task (or a pure read / refusal). Shared by the legacy path and
        the flag-ON command adapter so the two cannot diverge. Returns
        ``(status_code, content, task_id, wear_outcome)``: ``task_id`` is set
        only when a task was created and ``wear_outcome`` only when a
        wear/take_off toggle succeeded (``{"wear": object_id, "worn":
        bool}``); the caller records the non-None one as the command receipt
        and owns the commit (the wear branch returns a JSONResponse as
        ``content`` and leaves the toggle uncommitted). Authority kwargs are
        forwarded to the enqueue so a flag-ON accepted task is stamped; flag
        OFF ignores them (enqueue_task and _validated_enqueue do)."""
        from sqlalchemy import func

        from app.actions.lifecycle import enqueue_task
        from app.api.intent import ground_destination
        from app.api.scene_act import ground_social_target
        from app.db.models import WorldEvent
        from app.visual.descriptor import build_scene_descriptor

        wid = character.world_id
        settings_ = state["settings"]
        now_ts = _world_now(session)
        # Pre-call event watermark: everything the response reports must be
        # a WorldEvent committed by THIS request (never fabricated).
        watermark_row = session.query(func.max(WorldEvent.id)).first()
        watermark = watermark_row[0] if watermark_row and watermark_row[0] else 0

        kind = intent["intent"]
        params = intent["params"]
        interpretation = {"intent": kind, "params": {}}

        if kind == "look":
            # Pure read of committed state (§67 descriptor) — no task, no
            # mutation of any kind (no commit, no event, no task row).
            descriptor = build_scene_descriptor(
                session, wid, character.location_id,
                player_character_id=character.id,
            )
            return 200, {
                "ok": True, "action": "look", "result": "Вы осматриваетесь.",
                "scene": descriptor, "interpretation": interpretation,
                "events": [],
            }, None, None

        if kind in ("wear", "take_off"):
            status_w, response, wear_outcome = _scene_act_wear(
                session, wid, character, kind, params, watermark)
            return status_w, response, None, wear_outcome

        request_params: dict = {}
        if kind == "move":
            resolved = ground_destination(
                session, wid, settings_, params.get("destination_text", ""))
            if isinstance(resolved, dict):
                if resolved.get("options"):
                    return 200, {
                        "ok": False, "reason": "ambiguous",
                        "detail": "Уточните пункт назначения: "
                                  + ", ".join(resolved["options"]),
                        "options": resolved["options"], "events": [],
                    }, None, None
                return 200, {
                    "ok": False, "reason": "not_possible",
                    "detail": resolved.get("detail", "unknown destination"),
                    "events": [],
                }, None, None
            request_params = {"location_id": resolved.id}
            interpretation["params"] = {
                "destination_id": resolved.id, "destination_name": resolved.name}

        elif kind == "socialize":
            # Resolve the mentioned target among the characters PRESENT at
            # this scene for the interpretation + ambiguity UX; the SOCIALIZE
            # validator stays authoritative for the actual target (it ignores
            # request params on purpose), so request_params stays {} and the
            # task carries the validator's own choice.
            present = (
                session.query(Character)
                .filter(
                    Character.world_id == wid,
                    Character.alive,
                    Character.id != character.id,
                    Character.location_id == character.location_id,
                )
                .order_by(Character.id)
                .all()
            )
            candidates = [
                (c.id, f"{c.first_name} {c.last_name}".strip()) for c in present
            ]
            status_t, _tid, name_t = ground_social_target(
                candidates, params.get("target_text", ""))
            options_t = list(name_t) if isinstance(name_t, list) else []
            if status_t == "ambiguous":
                return 200, {
                    "ok": False, "reason": "ambiguous",
                    "detail": "Уточните, с кем говорить: " + ", ".join(options_t),
                    "options": options_t, "events": [],
                }, None, None
            if status_t == "none":
                detail = (
                    "Рядом нет такого персонажа. Кто здесь: " + ", ".join(options_t)
                    if options_t else "Рядом никого — некому говорить."
                )
                return 200, {
                    "ok": False, "reason": "ambiguous", "detail": detail,
                    "options": options_t, "events": [],
                }, None, None
            interpretation["params"] = {"target_id": _tid, "target_name": name_t}

        elif kind == "buy":
            if not params.get("item"):
                return 200, {
                    "ok": False, "reason": "not_possible",
                    "detail": "Предмет не распознан (каталог: еда, вода, "
                              "инструменты, лекарства, одежда, книга).",
                    "interpretation": interpretation, "events": [],
                }, None, None
            # The BUY_ITEM validator derives the stocked object itself; the
            # parsed key only documents the interpretation.
            interpretation["params"] = {"item": params["item"]}

        if kind == "idle":
            # validate() has no IDLE branch — see the scene_act docstring;
            # direct enqueue follows the engine's own IDLE fallback precedent.
            task = enqueue_task(
                session, wid, character, "IDLE", "player", {}, now_ts, settings_,
                authority_epoch=authority_epoch,
                session_generation=session_generation,
                now_utc=now_utc,
            )
            reject_reason = None
        else:
            task, reject_reason = _validated_enqueue(
                session, character, _SCENE_TASK_TYPES[kind], request_params,
                now_ts,
                authority_epoch=authority_epoch,
                session_generation=session_generation,
                now_utc=now_utc,
            )

        if reject_reason is not None:
            # validate() refused — read-only, so nothing was mutated.
            return 200, {
                "ok": False, "reason": "not_possible", "detail": reject_reason,
                "interpretation": interpretation, "events": [],
            }, None, None
        if task is None:
            raise HTTPException(
                status_code=409, detail="character already has an active task")
        return 201, {
            "ok": True, "task_id": task.id, "task_type": task.task_type,
            "task_label": label(TASK_TYPE, task.task_type),
            "status": task.status, "interpretation": interpretation,
            "events": _actor_events_since(session, wid, character.id, watermark),
        }, task.id, None

    @app.post("/scene/act")
    def scene_act(
        body: SceneActIn, request: Request,
        user: User = Depends(current_user), session: Session = Depends(db)
    ):
        """#87 (A5): free-text scene action → interpret → validate → commit.

        Deterministic only: llm.enabled=false in dev and there is NO LLM call
        on any path of this endpoint — the interpreter
        (app.api.scene_act.interpret_scene_action) is a PURE text→intent
        function without a Session parameter, so neither it nor any model
        can write the DB/world directly. Every mutation goes through the
        existing authoritative paths only: validate()+enqueue_task() (the
        POST /actions path, shared via _validated_enqueue) and toggle_wear()
        (the POST /wear path). Unsupported/ambiguous/validator-rejected
        intents return 200 {"ok": false, "reason", "detail"} with NO
        mutation (validate() is read-only).

        IDLE: validate() has no IDLE branch ("Unknown action type"); the
        engine itself enqueues IDLE directly (lifecycle.py path-not-found
        fallback), so this endpoint follows that existing precedent with
        source="player" instead of a doomed validate() call.

        Status codes: 201 task/wear committed; 200 look (pure read) or
        ok:false; 409 AUTONOMOUS (same as POST /actions); 401 unauthenticated.
        """
        from fastapi.responses import JSONResponse

        from app.api.scene_act import (
            UNSUPPORTED_DETAIL,
            interpret_scene_action,
        )

        text = (body.text or "").strip()
        semantic = {"text": text, "idempotency_key": body.idempotency_key}
        key = _command_key(request, semantic)
        intent = interpret_scene_action(text)
        if intent is None:
            # Interpreter could not classify: explanation + catalog, no
            # mutation (the character is not even resolved yet).
            return JSONResponse(status_code=200, content={
                "ok": False, "reason": "unsupported_action",
                "detail": UNSUPPORTED_DETAIL, "events": [],
            })

        character = _owned_character_by_user(session, user)
        # #399 PR4 A2a: under the flag the legacy AUTONOMOUS mode gate no
        # longer blocks a joined player (the authority adapter owns the
        # check); flag OFF keeps the exact legacy rejection.
        if character.control_mode == "AUTONOMOUS" and \
                not state["settings"].world.presence_authority_enabled:
            raise HTTPException(
                status_code=409,
                detail="character is AUTONOMOUS; switch to GUIDED or DIRECT first (§61)",
            )

        if state["settings"].world.presence_authority_enabled:
            # #399 PR4 A2b-1: the authoritative player-command adapter — the
            # SAME fence+receipt contract as POST /actions (A2a). The stable
            # command intent is the raw text + character; owner and session
            # generation are NEVER client-supplied (derived from the
            # authenticated user under the write lock).
            from app.actions import arbiter
            from app.db.models import CharacterPresence, CharacterTask
            from app.presence import lease as _lease

            if body.expected_epoch is None or key is None:
                raise HTTPException(status_code=409, detail="authority_required")
            # Capture the scalars the locked work needs while the read
            # transaction is still live; the request session must be fresh
            # (no active transaction) to take the write lock, so it is
            # rolled back and reused for the serialized transaction.
            user_id = user.id
            char_id = character.id
            expected_epoch = body.expected_epoch
            idempotency_key = body.idempotency_key or key
            session.rollback()
            # Fence check, receipt read, intent resolution, receipt write and
            # the authority stamp share ONE ``serialized`` transaction on the
            # request session; exactly one commit follows the block.
            with _lease.serialized(session):
                live_user = session.get(User, user_id)
                if live_user is None:
                    raise HTTPException(status_code=401, detail="user not found")
                if live_user.disabled:
                    raise HTTPException(status_code=403, detail="account disabled")
                session_generation = live_user.session_generation
                live_char = session.get(Character, char_id)
                if live_char is None:
                    raise HTTPException(status_code=404, detail="character not found")
                if live_char.user_id != user_id:
                    raise HTTPException(status_code=403, detail="not your character")
                # Fence: the caller's epoch must match the LIVE lease epoch.
                presence_row = session.get(CharacterPresence, char_id)
                if presence_row is None or \
                        int(presence_row.epoch) != int(expected_epoch):
                    raise _lease.PresenceError(
                        _lease.PRESENCE_STALE, 409, "authority epoch mismatch"
                    )
                authority_now = arbiter.utc_now(None)
                # The receipt is keyed on the STABLE command intent (the raw
                # text as sent), never on the resolved action: a retry of the
                # same command replays the recorded outcome even if the world
                # moved in between.
                receipt_payload = {
                    "route": "scene_act",
                    "character_id": char_id,
                    "text": text,
                }
                try:
                    receipt = _lease.get_receipt(
                        session,
                        character_id=char_id,
                        owner_id=user_id,
                        session_generation=session_generation,
                        authority_epoch=expected_epoch,
                        idempotency_key=idempotency_key,
                        now_utc=authority_now,
                    )
                except _lease.PresenceError as exc:
                    raise HTTPException(status_code=exc.status, detail=exc.code)
                scope, common = _locked_receipt(request, session, live_char, user_id, key, semantic)
                if common is not None:
                    return JSONResponse(status_code=common[0], content=common[1])
                if receipt is not None:
                    if _lease._payload_hash(receipt_payload) != receipt["payload_hash"]:
                        raise HTTPException(
                            status_code=409, detail=_lease.COMMAND_CONFLICT
                        )
                    outcome = receipt.get("outcome", {})
                    replayed_id = outcome.get("task_id")
                    if replayed_id is not None:
                        replayed = session.get(CharacterTask, replayed_id)
                        if replayed is None:
                            # A recorded rejection (e.g. an active task existed).
                            raise HTTPException(
                                status_code=409, detail="command_rejected"
                            )
                        # Rebuild the success response from the replayed task +
                        # the (pure) interpretation of the same raw text.
                        result_status, result_content = 201, {
                            "ok": True, "task_id": replayed.id,
                            "task_type": replayed.task_type,
                            "task_label": label(TASK_TYPE, replayed.task_type),
                            "status": replayed.status,
                            "interpretation": {
                                "intent": intent["intent"], "params": {}},
                            "events": [],
                        }
                    elif "wear" in outcome:
                        # A recorded wear/take_off mutation: replay the
                        # recorded outcome WITHOUT re-running toggle_wear
                        # (a same-key retry must not toggle the item back).
                        result_status, result_content = 201, {
                            "ok": True, "action": intent["intent"],
                            "object_id": outcome["wear"],
                            "worn": outcome["worn"],
                            "interpretation": {
                                "intent": intent["intent"], "params": {}},
                            "events": [],
                        }
                    else:
                        raise HTTPException(
                            status_code=409, detail="command_rejected"
                        )
                else:
                    (result_status, result_content, task_id,
                     wear_outcome) = _scene_act_resolve(
                        session, live_char, intent,
                        authority_epoch=expected_epoch,
                        session_generation=session_generation,
                        now_utc=authority_now,
                    )
                    # A task and a wear/take_off toggle are both recorded
                    # outcomes: a same-key retry replays the receipt instead
                    # of re-running the mutation.
                    receipt_outcome = (
                        {"task_id": task_id} if task_id is not None
                        else wear_outcome
                    )
                    if receipt_outcome is not None:
                        try:
                            _lease.put_receipt(
                                session,
                                character_id=char_id,
                                owner_id=user_id,
                                session_generation=session_generation,
                                authority_epoch=expected_epoch,
                                idempotency_key=idempotency_key,
                                payload=receipt_payload,
                                outcome=receipt_outcome,
                                now_utc=authority_now,
                            )
                        except _lease.PresenceError as exc:
                            raise HTTPException(
                                status_code=exc.status, detail=exc.code)
                if result_status == 201:
                    _record_locked(request, session, scope, result_status, result_content)
            session.commit()
            if isinstance(result_content, JSONResponse):
                return result_content
            return JSONResponse(
                status_code=result_status, content=result_content)

        def mutate(current):
            if current.control_mode == "AUTONOMOUS":
                raise HTTPException(
                    409, "character is AUTONOMOUS; switch to GUIDED or DIRECT first (§61)",
                )
            status, content, _, _ = _scene_act_resolve(session, current, intent)
            return content if isinstance(content, JSONResponse) else JSONResponse(
                status_code=status, content=content,
            )

        return _run_command(request, session, user, character, semantic, 200, mutate)

    # ---------- Goals (R6, §62) ----------

    class GoalIn(BaseModel):
        text: str

    @app.post("/characters/{cid}/goals", status_code=201)
    def post_goal(
        cid: str, body: GoalIn,
        user: User = Depends(current_user), session: Session = Depends(db)
    ):
        from app.api.intent import parse_intent, resolve_goal_params
        from app.db.models import CharacterGoal
        from app.events.events import EventType, log_event

        character = _owned_character(session, user, cid)
        text = (body.text or "").strip()
        if not text or len(text) > 2000:
            raise HTTPException(status_code=422, detail="text must be 1..2000 chars")

        parsed = parse_intent(text)
        if parsed["goal_type"] is None:
            raise HTTPException(
                status_code=422,
                detail="intent not recognized "
                       "(MVP catalog: travel_to, socialize_with, acquire_items)",
            )
        try:
            params = resolve_goal_params(
                session, character.world_id, parsed["goal_type"], parsed["params"], text
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        now_ts = _world_now(session)
        day = now_ts // 1440
        goal = CharacterGoal(
            world_id=character.world_id,
            character_id=cid,
            goal_type=parsed["goal_type"],
            params=params,
            status="queued",
            deadline_day=day + 1,
            source_text=text,
            created_at=now_ts,
            updated_at=now_ts,
        )
        session.add(goal)
        session.flush()
        log_event(
            session, character.world_id, now_ts, EventType.GOAL_QUEUED,
            actor_id=cid,
            payload={"goal_id": goal.id, "goal_type": goal.goal_type, "params": params},
        )
        session.commit()
        return {
            "goal_id": goal.id, "goal_type": goal.goal_type,
            "params": params, "status": "queued",
        }

    @app.get("/characters/{cid}/goals")
    def get_goals(cid: str, user: User = Depends(current_user), session: Session = Depends(db)):
        from app.db.models import CharacterGoal

        character = _owned_character(session, user, cid)
        goals = (
            session.query(CharacterGoal)
            .filter_by(world_id=character.world_id, character_id=cid)
            .order_by(CharacterGoal.id)
            .all()
        )
        return [
            {
                "goal_id": g.id, "goal_type": g.goal_type, "params": g.params,
                "status": g.status, "deadline_day": g.deadline_day, "source_text": g.source_text,
            }
            for g in goals
        ]

    # ---------- Desire (#90 [A8]) — long-term layer, SEPARATE from goals ----

    class DesireIn(BaseModel):
        text: str

    def _desire_to_dict(d) -> dict:
        import json as _json

        try:
            interp = (_json.loads(d.interpretation)
                      if isinstance(d.interpretation, str) else d.interpretation)
        except (ValueError, TypeError):
            interp = {}
        return {
            "id": d.id, "source_text": d.source_text,
            "catalog_key": d.catalog_key, "status": d.status,
            "interpretation": interp or {},
            "created_at": d.created_at, "updated_at": d.updated_at,
            "replaced_by": d.replaced_by,
        }

    def _active_desire(session: Session, world_id: str, cid: str):
        from app.db.models import CharacterDesire

        return (
            session.query(CharacterDesire)
            .filter_by(world_id=world_id, character_id=cid, status="active")
            .order_by(CharacterDesire.id.desc())
            .first()
        )

    @app.post("/characters/{cid}/desire", status_code=201)
    def post_desire(
        cid: str, body: DesireIn,
        user: User = Depends(current_user), session: Session = Depends(db)
    ):
        """Create/replace the ONE active desire. Unsupported text → HTTP 200
        with an explicit clarification and NO row (scene_act ok:false
        pattern #87: the reason is data, not an error)."""
        from fastapi.responses import JSONResponse

        from app.db.models import CharacterDesire
        from app.desire.llm_interpret import resolve_desire_interpretation

        character = _owned_character(session, user, cid)
        text = (body.text or "").strip()
        if len(text) > 500:
            raise HTTPException(status_code=422, detail="text must be 1..500 chars")

        interpretation = resolve_desire_interpretation(text, state["settings"])
        if interpretation.get("catalog_key") is None:
            return JSONResponse(status_code=200, content={
                "desire": None, "catalog_key": None,
                "clarification": interpretation.get("clarification", ""),
            })

        now_ts = _world_now(session)
        current = _active_desire(session, character.world_id, cid)
        row = CharacterDesire(
            world_id=character.world_id, character_id=cid,
            source_text=text, catalog_key=interpretation["catalog_key"],
            status="active", interpretation=interpretation,
            created_at=now_ts, updated_at=now_ts,
        )
        session.add(row)
        session.flush()
        if current is not None:
            current.status = "replaced"
            current.replaced_by = row.id
            current.updated_at = now_ts
        session.commit()
        return {"desire": _desire_to_dict(row), "interpretation": interpretation}

    @app.post("/characters/{cid}/desire/interpret")
    def interpret_desire_preview(
        cid: str, body: DesireIn,
        user: User = Depends(current_user), session: Session = Depends(db)
    ):
        """#170 (spec #64 §4-5): interpretation PREVIEW — runs the SAME
        deterministic catalog as the create flow WITHOUT any mutation
        (no row, no status change; the planner is not invoked). Read-only
        step so the player sees «как система поняла» BEFORE the desire
        becomes active; the create happens only on explicit confirm via
        POST /characters/{cid}/desire. Unsupported/ambiguous/short text →
        200 + clarification, NO row (scene_act ok:false pattern #87)."""
        from fastapi.responses import JSONResponse

        from app.desire.llm_interpret import resolve_desire_interpretation

        # ownership gate only — the pure catalog never touches the character
        _owned_character(session, user, cid)
        text = (body.text or "").strip()
        if len(text) > 500:
            raise HTTPException(status_code=422, detail="text must be 1..500 chars")

        interpretation = resolve_desire_interpretation(text, state["settings"])
        if interpretation.get("catalog_key") is None:
            return JSONResponse(status_code=200, content={
                "catalog_key": None,
                "clarification": interpretation.get("clarification", ""),
            })
        return {
            "catalog_key": interpretation["catalog_key"],
            "interpretation": interpretation,
        }

    @app.get("/characters/{cid}/desire")
    def get_desire(
        cid: str, user: User = Depends(current_user), session: Session = Depends(db)
    ):
        """Active desire or the explicit empty state {desire: null}."""
        character = _owned_character(session, user, cid)
        row = _active_desire(session, character.world_id, cid)
        return {"desire": _desire_to_dict(row) if row is not None else None}

    @app.delete("/characters/{cid}/desire")
    def delete_desire(
        cid: str, user: User = Depends(current_user), session: Session = Depends(db)
    ):
        """Abandon the active desire (kept as a terminal row; 404 if none)."""
        character = _owned_character(session, user, cid)
        row = _active_desire(session, character.world_id, cid)
        if row is None:
            raise HTTPException(status_code=404, detail="no active desire")
        row.status = "abandoned"
        row.updated_at = _world_now(session)
        session.commit()
        return {"desire": _desire_to_dict(row)}

    @app.get("/characters/{cid}/desire/opportunities")
    def get_desire_opportunities(
        cid: str, user: User = Depends(current_user), session: Session = Depends(db)
    ):
        """Bounded, read-only opportunities from the desire planner."""
        from app.desire.desire import build_opportunities

        character = _owned_character(session, user, cid)
        row = _active_desire(session, character.world_id, cid)
        opportunities = (
            build_opportunities(session, character.world_id, cid, row)
            if row is not None else []
        )
        return {
            "desire": _desire_to_dict(row) if row is not None else None,
            "opportunities": opportunities,
        }

    # ---------- Health (deploy runbook §6) ----------

    @app.get("/health")
    def health():
        """Liveness for systemd/Caddy/uptime checks. No auth, no DB."""
        return {"status": "ok"}

    # ---------- World / read endpoints (R8, §80) ----------

    @app.get("/world")
    def get_world(session: Session = Depends(db)):
        from app.db.models import Character, World, WorldClock
        from app.simulation.engine import next_entry_event

        wid = state["settings"].world.world_id
        world = session.get(World, wid)
        if world is None:
            raise HTTPException(status_code=404, detail="world not found")
        clock = session.query(WorldClock).filter_by(world_id=wid).first()
        now_ts = int(clock.game_timestamp) if clock else 0
        # #477 PR-6 review D6: pure read — no lazy seeding here. Creatures
        # appear once the session-gated engine creatures phase has seeded the
        # singleton row (first tick); absent row projects [].
        creatures = _creature_projection(session, wid)
        population = (
            session.query(Character)
            .filter_by(world_id=wid, alive=True)
            .count()
        )
        return {
            "id": wid, "seed": world.seed,
            "game_timestamp": now_ts,
            "day": (now_ts // 1440),
            "population": population,
            "time_scale": clock.time_scale if clock else 1.0,
            "is_paused": bool(clock.is_paused) if clock else False,
            # #399 PR4 A4: additive flag the web client gates presence on.
            "presence_authority_enabled": bool(
                state["settings"].world.presence_authority_enabled
            ),
            # #477 PR-6: resident creature projection (additive top-level key;
            # GET /locations stays a bare array — m22 pins untouched).
            "creatures": creatures,
            # #488: additive next-entry-event projection from game time only
            # (Anna 18:00 cutoff / Exila schedule boundary, whichever is
            # sooner); never derived from wall clock.
            "next_event": next_entry_event(now_ts),
        }

    @app.get("/world/events")
    def get_world_events(
        since: int = 0, limit: int = 100,
        session: Session = Depends(db), user: User = Depends(current_user),
    ):
        """#215: world event feed — auth required (401 anonymous), current world
        only, id-ascending cursor since, payload served verbatim to
        authenticated users (may contain player identity fields)."""
        from app.db.models import WorldEvent

        limit = max(1, min(limit, 500))
        events = (
            session.query(WorldEvent)
            .filter_by(world_id=state["settings"].world.world_id)
            .filter(WorldEvent.id > since)
            .order_by(WorldEvent.id)
            .limit(limit)
            .all()
        )
        import json as _json

        from app.events.texts import render_event_texts

        texts = render_event_texts(session, events)
        return [
            {
                "id": e.id, "event_type": e.event_type, "actor_id": e.actor_id,
                "location_id": e.location_id, "day": e.game_timestamp // 1440,
                "game_timestamp": e.game_timestamp,
                "payload": _json.loads(e.payload) if e.payload else {},
                "text": texts.get(e.id, e.event_type),
            }
            for e in events
        ]



    @app.get("/weather")
    def get_weather(session: Session = Depends(db), user: User = Depends(current_user)):
        """010 (§71, R4): current-day weather for the caller's world."""
        from app.db.models import WorldClock
        from app.simulation.weather import (
            describe_weather,
            get_or_create_weather,
        )

        world_id = state["settings"].world.world_id
        clock = session.query(WorldClock).filter_by(world_id=world_id).first()
        current_day = clock.game_timestamp // 1440 if clock is not None else 0
        row = get_or_create_weather(session, world_id, current_day, state["settings"])
        session.commit()
        if row is None:
            return {"enabled": False}
        payload = {
            "enabled": True,
            "day": row.day,
            "temperature": row.temperature,
            "wind": row.wind,
            "precipitation": row.precipitation,
            "cloudiness": row.cloudiness,
            "visibility": row.visibility,
            "source": row.source,
            "real_date": row.real_date,
            "description": describe_weather(row),
        }
        # #490 D2: pure pier_activity projection from the resolved daily
        # weather row + verified living Anna at the pier. Dry days check
        # moorings at the pier frontage; rain (precipitation > 0.5, the
        # client's existing raining threshold) sorts under cover at the
        # sheltered pier workbench. Missing Anna/pier -> no projection;
        # disabled weather never reaches here (no unsupported rain claim).
        # Cause is the existing WEATHER_CHANGED daily transition (emitted
        # once per created day row in get_or_create_weather).
        from app.simulation.engine import (
            _anna_identity_ok,
            find_offer_anna,
            find_offer_pier,
        )

        pier = find_offer_pier(session, world_id)
        anna = find_offer_anna(session, world_id) if pier is not None else None
        if (
            pier is not None
            and anna is not None
            and _anna_identity_ok(anna, world_id)
            and anna.location_id == pier.id
        ):
            raining = row.precipitation > 0.5
            payload["pier_activity"] = {
                "character_id": anna.id,
                "location_id": pier.id,
                "activity": (
                    "sorting_under_cover" if raining else "checking_moorings"
                ),
                "slot": "workbench" if raining else "frontage",
                "cause": "WEATHER_CHANGED",
                "day": row.day,
            }
        return payload

    @app.get("/weather/history")
    def get_weather_history(
        days: int = 7, session: Session = Depends(db), user: User = Depends(current_user)
    ):
        """010 (R4): last N days (<=30), newest first."""
        from app.db.models import WeatherState

        world_id = state["settings"].world.world_id
        days = max(1, min(days, 30))
        rows = (
            session.query(WeatherState)
            .filter_by(world_id=world_id)
            .order_by(WeatherState.day.desc())
            .limit(days)
            .all()
        )
        return [
            {
                "day": r.day, "temperature": r.temperature, "wind": r.wind,
                "precipitation": r.precipitation, "cloudiness": r.cloudiness,
                "visibility": r.visibility, "source": r.source,
                "real_date": r.real_date,
            }
            for r in rows
        ]

    @app.get("/locations")
    def list_locations(user: User = Depends(current_user), session: Session = Depends(db)):
        """M9 (§78): map — list of world locations for the client."""
        from app.db.models import Character, Location

        locs = (
            session.query(Location)
            .filter_by(world_id=state["settings"].world.world_id)
            .order_by(Location.id)
            .all()
        )

        # A2: expose the minimum authoritative identity needed for map markers.
        # Coordinates remain location truth: occupants do not receive synthetic x/y.
        active_chars = (
            session.query(Character)
            .filter_by(world_id=state["settings"].world.world_id, alive=True)
            .order_by(Character.id)
            .all()
        )
        occupants_by_location: dict[int, list[dict[str, Any]]] = {}
        for character in active_chars:
            occupants_by_location.setdefault(character.location_id, []).append({
                "id": character.id,
                "name": f"{character.first_name} {character.last_name}".strip(),
                "kind": "player" if character.user_id is not None else "npc",
            })

        return [
            {
                "id": loc.id, "type": loc.type, "name": loc.name,
                "x": loc.x, "y": loc.y, "parent_id": loc.parent_id,
                "occupants_count": len(occupants_by_location.get(loc.id, [])),
                "occupants": occupants_by_location.get(loc.id, []),
            }
            for loc in locs
        ]

    # ---------- #477 PR-6: resident creatures (Exila concierge cat) ----------

    @app.get("/creatures")
    def list_creatures(
        user: User = Depends(current_user), session: Session = Depends(db)
    ):
        """#477 PR-6: canonical read of the world-scoped resident creature
        projection {creatures: [{id, kind, name, location_id, state}]}
        (GET /locations stays a bare array per m22; GET /world embeds the
        same list). Pure read — the creatures phase seeds the singleton row
        on the first tick; absent row projects []."""
        wid = state["settings"].world.world_id
        return {"creatures": _creature_projection(session, wid)}

    @app.post("/creatures/{creature_id}/interact")
    def interact_creature(
        creature_id: str, body: CreatureInteractIn, request: Request,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        """#477 PR-6: interact with the Exila concierge cat.

        Actions: pet | call | gaze. Receipt-wrapped: flag OFF via
        command_receipts (_run_command — Idempotency-Key header / body
        idempotency_key); flag ON via the presence lease + CharacterCommandReceipt
        adapter (expected_epoch + idempotency_key required, 409
        authority_required when absent — same contract as POST /actions).
        A same-key retry replays the stored outcome with NO second effect.

        D2 autonomous affection: pet within 30 game-minutes of the last pet
        is refused with HTTP 200 {"ok": false, "reason": "aloof"} (no counter
        bump, no event) — 200 + ok:false matches the /scene/act refusal style.
        Preconditions: caller owns the acting character (foreign character_id
        → 403); the creature exists (404). pet/call require standing at her
        location (else 409 NOT_HERE; an away creature has no location so the
        boat_away window also answers 409 NOT_HERE). gaze is allowed remotely
        and while she is away — it bypasses the location/presence gates and
        answers suggested_location_id (hero home → queued/active goal target
        → pier where she returns). pet bumps interactions_count/
        last_interaction_ts."""
        from app.db.models import CharacterGoal, WorldCreature
        from app.events.events import EventType, log_event
        from app.simulation.engine import (
            EXILA_KIND,
            PET_COOLDOWN_MINUTES,
            resolve_creature_location,
        )

        action = (body.action or "").strip().lower()
        if action not in ("pet", "call", "gaze"):
            raise HTTPException(status_code=422, detail="unknown action")
        if body.character_id:
            character = _owned_character(session, user, body.character_id)
        else:
            character = _owned_character_by_user(session, user)
        semantic = {
            "action": action,
            "character_id": body.character_id,
            "expected_epoch": body.expected_epoch,
            "idempotency_key": body.idempotency_key,
        }

        def suggested_location(current):
            if current.home_location_id is not None:
                return current.home_location_id
            goal = (
                session.query(CharacterGoal)
                .filter(
                    CharacterGoal.world_id == current.world_id,
                    CharacterGoal.character_id == current.id,
                    CharacterGoal.status.in_(("active", "queued")),
                )
                .order_by(CharacterGoal.id.desc())
                .first()
            )
            if goal is not None and isinstance(goal.params, dict):
                for key in ("location_id", "target_location_id", "to_location_id"):
                    value = goal.params.get(key)
                    if isinstance(value, int) and not isinstance(value, bool):
                        return value
            return resolve_creature_location(session, current.world_id, "pier")

        def mutate(current):
            if not current.alive:
                raise HTTPException(status_code=422, detail="character is not alive")
            now = _world_now(session)
            row = (
                session.query(WorldCreature)
                .filter_by(id=creature_id, world_id=current.world_id)
                .first()
            )
            if row is None or row.kind != EXILA_KIND:
                raise HTTPException(status_code=404, detail="creature not found")
            if action != "gaze":
                # pet/call require standing at her location; an away creature
                # has location_id NULL, so the boat_away window answers
                # NOT_HERE (the EXILA_ABSENT guard covers a stale state).
                if current.location_id != row.location_id:
                    raise HTTPException(status_code=409, detail="NOT_HERE")
                if row.location_id is None or row.state == "boat_away":
                    raise HTTPException(status_code=409, detail="EXILA_ABSENT")
            if action == "pet":
                last_ts = row.last_interaction_ts
                if last_ts is not None and 0 <= (now - int(last_ts)) < PET_COOLDOWN_MINUTES:
                    return {
                        "ok": False, "reason": "aloof", "action": "pet",
                        "state": row.state,
                        "interactions_count": int(row.interactions_count or 0),
                    }
            suggested = None
            if action == "pet":
                row.interactions_count = int(row.interactions_count or 0) + 1
                row.last_interaction_ts = now
                row.updated_at = now
                session.add(row)
            elif action == "gaze":
                suggested = suggested_location(current)
            log_event(
                session, current.world_id, now, EventType.CREATURE_INTERACTED,
                actor_id=current.id, target_id=row.id, location_id=row.location_id,
                payload={
                    "action": action, "name": row.name,
                    "creature_kind": row.kind, "creature_id": row.id,
                },
            )
            result = {
                "ok": True, "action": action, "state": row.state,
                "interactions_count": int(row.interactions_count or 0),
            }
            if action == "gaze":
                result["suggested_location_id"] = suggested
            return result

        if state["settings"].world.presence_authority_enabled:
            # #477 PR-6 review D5: flag-ON presence-fenced adapter — the SAME
            # fence+receipt contract as POST /actions (A2a): caller-provided
            # expected_epoch must match the live lease epoch; the outcome is
            # recorded in character_command_receipts in the same serialized
            # transaction.
            from app.actions import arbiter
            from app.db.models import CharacterPresence
            from app.presence import lease as _lease

            key = _command_key(request, semantic)
            if body.expected_epoch is None or key is None:
                raise HTTPException(status_code=409, detail="authority_required")
            user_id = user.id
            char_id = character.id
            expected_epoch = int(body.expected_epoch)
            idempotency_key = body.idempotency_key or key
            raw_character_id = body.character_id
            session.rollback()
            with _lease.serialized(session):
                live_user = session.get(User, user_id)
                if live_user is None:
                    raise HTTPException(status_code=401, detail="user not found")
                if live_user.disabled:
                    raise HTTPException(status_code=403, detail="account disabled")
                session_generation = live_user.session_generation
                live_char = session.get(Character, char_id)
                if live_char is None:
                    raise HTTPException(status_code=404, detail="character not found")
                if live_char.user_id != user_id:
                    raise HTTPException(status_code=403, detail="not your character")
                presence_row = session.get(CharacterPresence, char_id)
                if presence_row is None or \
                        int(presence_row.epoch) != expected_epoch:
                    raise _lease.PresenceError(
                        _lease.PRESENCE_STALE, 409, "authority epoch mismatch"
                    )
                authority_now = arbiter.utc_now(None)
                receipt_payload = {
                    "route": "creatures_interact",
                    "character_id": char_id,
                    "creature_id": creature_id,
                    "action": action,
                    "character_id_arg": raw_character_id,
                }
                try:
                    receipt = _lease.get_receipt(
                        session,
                        character_id=char_id,
                        owner_id=user_id,
                        session_generation=session_generation,
                        authority_epoch=expected_epoch,
                        idempotency_key=idempotency_key,
                        now_utc=authority_now,
                    )
                except _lease.PresenceError as exc:
                    raise HTTPException(status_code=exc.status, detail=exc.code)
                scope, common = _locked_receipt(
                    request, session, live_char, user_id, key, semantic)
                if common is not None:
                    return JSONResponse(status_code=common[0], content=common[1])
                if receipt is not None:
                    if _lease._payload_hash(receipt_payload) != receipt["payload_hash"]:
                        raise HTTPException(
                            status_code=409, detail=_lease.COMMAND_CONFLICT
                        )
                    result = receipt.get("outcome") or {}
                else:
                    result = mutate(live_char)
                    try:
                        _lease.put_receipt(
                            session,
                            character_id=char_id,
                            owner_id=user_id,
                            session_generation=session_generation,
                            authority_epoch=expected_epoch,
                            idempotency_key=idempotency_key,
                            payload=receipt_payload,
                            outcome=result,
                            now_utc=authority_now,
                        )
                    except _lease.PresenceError as exc:
                        raise HTTPException(status_code=exc.status, detail=exc.code)
                _record_locked(request, session, scope, 200, result)
            session.commit()
            return result

        return _run_command(request, session, user, character, semantic, 200, mutate)

    @app.get("/characters/by-user/{user_id}")
    def characters_by_user(
        user_id: int,
        user: User = Depends(current_user),
        session: Session = Depends(db),
    ):
        """M9: the authenticated user's own characters (client bootstrap, no PII)."""
        if user_id != user.id:
            raise HTTPException(status_code=403, detail="not your user")
        from app.db.models import Character

        rows = (
            session.query(Character)
            .filter_by(
                world_id=state["settings"].world.world_id, user_id=user_id
            )
            .order_by(Character.id)
            .all()
        )
        return [
            {"id": c.id, "name": f"{c.first_name} {c.last_name}",
             "alive": bool(c.alive), "control_mode": c.control_mode}
            for c in rows
        ]

    @app.get("/locations/{loc_id}")
    def get_location(
        loc_id: int, user: User = Depends(current_user), session: Session = Depends(db)
    ):
        """#217: auth-gated (same family as the #215 /world/events gate) —
        presence ids (characters_here) are disclosed only to authenticated
        users; anonymous callers get 401. Authenticated response shape is
        unchanged (spec 005 R8)."""
        from app.db.models import Character, Location

        loc = session.get(Location, loc_id)
        if loc is None or loc.world_id != state["settings"].world.world_id:
            raise HTTPException(status_code=404, detail="location not found")
        here = (
            session.query(Character)
            .filter_by(world_id=loc.world_id, location_id=loc.id, alive=True)
            .all()
        )
        return {
            "id": loc.id, "type": loc.type, "name": loc.name,
            "characters_here": [c.id for c in here],
        }

    @app.get("/locations/{loc_id}/activities")
    def list_location_activities(
        loc_id: int, user: User = Depends(current_user), session: Session = Depends(db)
    ):
        """#529 (society S1, D7): authenticated read-only projection of
        visible living residents' current activities at one location.
        Public codes only (activity/phase/reason) -- never private plan
        state, personality or prompts. No writes; /world and /tasks
        shapes are untouched."""
        from app.characters.resident import project_activities
        from app.db.models import Location

        wid = state["settings"].world.world_id
        loc = session.get(Location, loc_id)
        if loc is None or loc.world_id != wid:
            raise HTTPException(status_code=404, detail="location not found")
        return project_activities(session, wid, loc.id)

    @app.get("/locations/{loc_id}/objects")
    def list_location_objects(
        loc_id: int, user: User = Depends(current_user), session: Session = Depends(db)
    ):
        """#479 PR-4B: read-only visual projection of objects at a location.

        WorldObject conflates carried inventory and placed objects (every row
        has a non-null location_id; carried items additionally carry
        owner_character_id / owner_organization_id). Visible-at-location
        therefore means: rows at this world+location whose owner_character_id
        is NULL (public props and organization stock on shelves) OR belongs to
        one of the caller's own characters (their placed/constructed objects).
        Another character's carried inventory is never disclosed. No writes.
        """
        import json as _json

        from app.db.models import Character, Location, WorldObject
        from app.events.labels import OBJECT_TYPE

        wid = state["settings"].world.world_id
        loc = session.get(Location, loc_id)
        if loc is None or loc.world_id != wid:
            raise HTTPException(status_code=404, detail="location not found")

        own_ids = [
            row.id
            for row in session.query(Character.id)
            .filter_by(world_id=wid, user_id=user.id)
            .all()
        ]
        query = session.query(WorldObject).filter(
            WorldObject.world_id == wid,
            WorldObject.location_id == loc.id,
        )
        if own_ids:
            query = query.filter(
                WorldObject.owner_character_id.is_(None)
                | WorldObject.owner_character_id.in_(own_ids)
            )
        else:
            query = query.filter(WorldObject.owner_character_id.is_(None))
        rows = query.order_by(WorldObject.id).all()

        def display_name(obj) -> str:
            try:
                meta = _json.loads(obj.object_metadata or "{}")
            except (ValueError, TypeError):
                meta = {}
            if isinstance(meta, dict):
                name = meta.get("name")
                if isinstance(name, str) and name.strip():
                    return name.strip()
            return label(OBJECT_TYPE, obj.object_type) or obj.object_type

        # #489 D11: live voyage cargo only — historical voyages are
        # filtered from live object lists; the current crate carries its
        # public projection (phase/version/holder) for DOM + 3D clients.
        from app.simulation.engine import crate_projection

        current_day = _world_now(session) // 1440
        result = []
        for obj in rows:
            projection = crate_projection(obj)
            if projection is not None and projection["day"] < current_day:
                continue
            row = {
                "id": int(obj.id),
                "location_id": int(obj.location_id),
                "object_type": obj.object_type,
                "name": display_name(obj),
                "visual_instance_id": obj.visual_instance_id,
                "appearance_version": int(obj.appearance_version or 1),
            }
            if projection is not None:
                row["offer_crate"] = projection
            result.append(row)
        return result

    @app.get("/places/{loc_id}/purchase-preview")
    def place_purchase_preview(
        loc_id: int,
        user: User = Depends(current_user),
        session: Session = Depends(db),
    ):
        """#432 C1: read-only BUY_ITEM preview for the shop at ``loc_id``.

        Same numbers as the BUY_ITEM validator (app/actions/validators.py)
        computed WITHOUT any mutation: the validator opens the character
        account via ``open_account()`` (a write + flush on first use), so
        this route reads the Account row directly instead. Nothing is
        written on the happy path or on any error path (no balance, object,
        task or event change). The panel slice is flag-OFF by contract, so
        no presence/authority gate is involved.
        """
        from app.db.models import Account, Location, Organization, WorldObject

        settings_ = state["settings"]
        wid = settings_.world.world_id
        loc = session.get(Location, loc_id)
        if loc is None or loc.world_id != wid:
            raise HTTPException(status_code=404, detail="location not found")
        if loc.type != "shop":
            raise HTTPException(status_code=422, detail="location is not a shop")

        character = _owned_character_by_user(session, user)

        shop_org = (
            session.query(Organization)
            .filter_by(world_id=wid, type="business")
            .first()
        )
        if shop_org is None:
            raise HTTPException(
                status_code=422, detail="No business organization for shop"
            )

        stock_item = (
            session.query(WorldObject)
            .filter(
                WorldObject.world_id == wid,
                WorldObject.location_id == loc.id,
                WorldObject.owner_organization_id == shop_org.id,
                WorldObject.object_type.like("food%"),
            )
            .order_by(WorldObject.id)
            .first()
        )
        if stock_item is None:
            raise HTTPException(status_code=422, detail="Shop has no food stock")

        price = settings_.economy.prices.get(stock_item.object_type, 0)
        account = (
            session.query(Account)
            .filter_by(owner_type="character", owner_id=character.id)
            .first()
        )
        balance = account.balance if account is not None else 0
        return {
            "price": price,
            "total": price,  # quantity 1
            "balance": balance,
            "stock": stock_item.quantity,
        }

    @app.get("/characters/{cid}")
    def get_character(cid: str, user: User = Depends(current_user), session: Session = Depends(db)):
        from app.db.models import (
            Account,
            CharacterHealth,
            CharacterJob,
            CharacterNeeds,
            CharacterTrait,
            Job,
        )

        character = (
            session.query(Character)
            .filter_by(world_id=state["settings"].world.world_id, id=cid)
            .first()
        )
        if character is None:
            raise HTTPException(status_code=404, detail="character not found")
        is_owner = character.user_id == user.id
        out = {
            "id": character.id,
            "name": f"{character.first_name} {character.last_name}".strip(),
            "sex": character.sex, "age": character.age,
            "alive": character.alive,
            "location_id": character.location_id,
            "control_mode": character.control_mode,
            "is_owner": is_owner,
            # #478 PR-7b: additive capability marker — the client claims due
            # reminders on entry only when the server advertises the feature
            # (old static fixtures without this flag stay silent).
            "reminders_enabled": True,
            # #480 PR-8a: additive offers capability flag.
            "offers_enabled": True,
        }
        if is_owner:
            acc = (
                session.query(Account)
                .filter_by(owner_type="character", owner_id=cid)
                .first()
            )
            out["balance"] = acc.balance if acc else 0
            needs = (
                session.query(CharacterNeeds).filter_by(character_id=cid).first()
            )
            if needs is not None:
                out["needs"] = {
                    "hunger": needs.hunger, "energy": needs.energy,
                    "thirst": needs.thirst, "social": needs.social,
                }
            job = (
                session.query(CharacterJob, Job)
                .join(Job, Job.id == CharacterJob.job_id)
                .filter(CharacterJob.character_id == cid)
                .first()
            )
            out["job"] = job[1].title if job else None
            # #67 increment 1 (profile read model, additive owner-only keys):
            # hero identity + status data for the redesigned Profile screen.
            out["looks"] = character.looks
            out["biography"] = character.biography
            # #205: outfit mode for the profile selector (owner-only key —
            # never leaks to a reader, same discipline as looks/biography).
            out["outfit_mode"] = character.outfit or "auto"
            out["home_location_id"] = character.home_location_id
            out["traits"] = [
                {"trait_key": t.trait_key, "value": t.value}
                for t in (
                    session.query(CharacterTrait)
                    .filter_by(character_id=cid)
                    .order_by(CharacterTrait.id)
                    .all()
                )
            ]
            # #398: owner-only structured personality (legacy `traits` stays
            # above for compatibility).
            out["personality"] = _personality_view(session, cid)
            health = (
                session.query(CharacterHealth).filter_by(character_id=cid).first()
            )
            if health is not None:
                out["health"] = {
                    "health": health.health, "stress": health.stress,
                }
        return out

    # ---------- #398: personality (031 R1/R5/R7/R10) ----------

    class PersonalityPatchIn(BaseModel):
        revision: int
        preset: Any = None
        axes: dict | None = None
        interests: list | None = None
        # #398 HOLD-3: optional server-signed token returned by the biography
        # draft. Valid only with manual axes/interests; a valid token is what
        # makes source="biography" possible. No source fields exist here:
        # provenance is never client-supplied.
        draft_token: str | None = None

    @app.patch("/characters/{cid}/personality")
    def patch_character_personality(
        cid: str, body: PersonalityPatchIn,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        """Owner-only revision-checked personality save (#398 / R1, R8).

        Body: ``{axes, interests, revision}`` OR ``{preset, revision}``.
        An optional server-signed ``draft_token`` (returned with a biography
        draft) is accepted ONLY with manual axes/interests: a valid token
        stores ``source="biography"``, no token keeps ``source="custom"``.
        A stale revision or an invalid/expired/wrong-binding token → 409/422
        with ZERO writes. An un-migrated character (no row) accepts
        ``revision=0`` and lazily creates the snapshot at revision 1.
        Success bumps revision and reprojects configured traits in the same
        transaction; there is no no-op/toggle short-circuit.
        """
        from sqlalchemy import update
        from sqlalchemy.exc import IntegrityError

        from app.characters.personality import (
            create_snapshot,
            project_traits,
            resolve_personality,
            verify_personality_draft,
        )
        from app.db.models import CharacterPersonality

        _owned_character(session, user, cid)
        has_preset = body.preset is not None
        has_axes = body.axes is not None or body.interests is not None
        if has_preset and has_axes:
            raise HTTPException(
                status_code=422,
                detail="personality accepts either preset or axes+interests")
        if not has_preset and body.axes is None:
            raise HTTPException(
                status_code=422,
                detail="personality requires preset or axes+interests")
        if body.draft_token is not None and has_preset:
            # A draft token proves biography provenance for MANUAL values
            # only; a preset must never be relabelled as biography.
            raise HTTPException(
                status_code=422,
                detail="draft_token requires manual axes and interests")
        try:
            if has_preset:
                resolved = resolve_personality(
                    {"preset": body.preset}, session=session, user_id=user.id)
            else:
                # Untrusted path: provenance is server-owned, never from the
                # request body (body has no source fields by design).
                resolved = resolve_personality(
                    {"axes": body.axes, "interests": body.interests or []},
                    session=session, user_id=user.id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        if body.draft_token is not None:
            if not verify_personality_draft(
                app.state.personality_draft_secret,
                body.draft_token,
                user.id,
                cid,
                body.revision,
                resolved["axes"],
                resolved["interests"],
            ):
                # Malformed/expired/wrong-binding token → 422 BEFORE any
                # write (this check sits ahead of the UPDATE below).
                raise HTTPException(
                    status_code=422, detail="draft_token invalid or expired")
            # Server-owned provenance: only a verified draft token may mark
            # the payload as an accepted biography draft.
            resolved["source"] = "biography"
            resolved["source_preset_id"] = None

        now_ts = _world_now(session)
        axes = resolved["axes"]
        result = session.execute(
            update(CharacterPersonality)
            .where(
                CharacterPersonality.character_id == cid,
                CharacterPersonality.revision == body.revision,
            )
            .values(
                sociability=axes["sociability"],
                openness=axes["openness"],
                organization=axes["organization"],
                ambition=axes["ambition"],
                interests=list(resolved["interests"]),
                source=resolved["source"],
                source_preset_id=resolved["source_preset_id"],
                revision=CharacterPersonality.revision + 1,
                updated_at=now_ts,
            )
        )
        if result.rowcount == 1:
            # Conditional UPDATE won: project configured traits in the SAME
            # transaction, then commit both the snapshot and the projection.
            project_traits(
                session, cid, axes, state["settings"].population.trait_keys)
            session.commit()
            return _personality_view(session, cid)

        # rowcount == 0: no row matched this revision. A stale save (row
        # exists at another revision) and a non-zero lazy request both lose
        # with zero writes; only "no row + revision 0" may lazily insert.
        session.rollback()
        if session.get(CharacterPersonality, cid) is not None or body.revision != 0:
            raise HTTPException(
                status_code=409, detail="personality revision mismatch")
        try:
            create_snapshot(session, cid, resolved, now=now_ts)
            project_traits(
                session, cid, axes, state["settings"].population.trait_keys)
            session.commit()
        except (IntegrityError, ValueError):
            # A concurrent lazy insert won the primary-key race (IntegrityError
            # on flush) or became visible first (create_snapshot's own guard):
            # this caller is the loser, with zero writes and no projection.
            session.rollback()
            raise HTTPException(
                status_code=409, detail="personality revision mismatch")
        return _personality_view(session, cid)

    class PersonalityPresetIn(BaseModel):
        name: str
        axes: dict
        interests: list | None = None
        source_preset_id: str | None = None

    class PersonalityPresetPatchIn(BaseModel):
        name: str | None = None
        axes: dict | None = None
        interests: list | None = None

    @app.get("/personality/presets")
    def list_personality_presets(
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        """System presets + ONLY the caller's custom ones + catalog."""
        from app.characters.personality import INTEREST_CATALOG, SYSTEM_PRESETS
        from app.db.models import CharacterPersonalityPreset

        system = [
            {
                "id": preset_id,
                "axes": dict(preset["axes"]),
                "interests": list(preset["interests"]),
                "readonly": True,
            }
            for preset_id, preset in SYSTEM_PRESETS.items()
        ]
        custom = [
            _preset_view(row)
            for row in (
                session.query(CharacterPersonalityPreset)
                .filter_by(user_id=user.id)
                .order_by(CharacterPersonalityPreset.id)
                .all()
            )
        ]
        interests = [
            {"id": interest_id, "label": label}
            for interest_id, label in INTEREST_CATALOG.items()
        ]
        return {"system": system, "custom": custom, "interests": interests}

    @app.post("/personality/presets", status_code=201)
    def create_personality_preset(
        body: PersonalityPresetIn,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        """Create an account-owned named preset. Duplicate normalized name
        within the account → 409; a system preset id/name is reserved → 422.
        """
        from sqlalchemy.exc import IntegrityError

        from app.characters.personality import (
            SYSTEM_PRESETS,
            normalize_preset_name,
            parse_preset_id,
            validate_axes,
            validate_interests,
            validate_preset_name,
        )
        from app.db.models import CharacterPersonalityPreset

        try:
            name = validate_preset_name(body.name)
            name_key = normalize_preset_name(body.name)
            axes = validate_axes(body.axes)
            interests = validate_interests(body.interests or [])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        if name_key in SYSTEM_PRESETS:
            raise HTTPException(
                status_code=422, detail="preset name is reserved")
        existing = (
            session.query(CharacterPersonalityPreset)
            .filter_by(user_id=user.id, name_key=name_key)
            .first()
        )
        if existing is not None:
            raise HTTPException(
                status_code=409, detail="preset name already exists")
        # Provenance validation (#398): only a system preset id or a custom
        # preset owned by the caller may be referenced; never persist an
        # arbitrary client string.
        source_preset_id = body.source_preset_id
        if source_preset_id is not None:
            if source_preset_id not in SYSTEM_PRESETS:
                try:
                    source_owner_id = parse_preset_id(source_preset_id)
                except (TypeError, ValueError):
                    raise HTTPException(
                        status_code=422, detail="unknown source preset")
                owned_source = (
                    session.query(CharacterPersonalityPreset)
                    .filter_by(id=source_owner_id, user_id=user.id)
                    .first()
                )
                if owned_source is None:
                    raise HTTPException(
                        status_code=422, detail="unknown source preset")
                # Persist the canonical id, never the raw client string.
                source_preset_id = str(owned_source.id)
        now_ts = _world_now(session)
        row = CharacterPersonalityPreset(
            user_id=user.id,
            name=name,
            name_key=name_key,
            sociability=axes["sociability"],
            openness=axes["openness"],
            organization=axes["organization"],
            ambition=axes["ambition"],
            interests=interests,
            source_preset_id=source_preset_id,
            created_at=now_ts,
            updated_at=now_ts,
        )
        session.add(row)
        try:
            session.commit()
        except IntegrityError:
            # A concurrent create won the (user_id, name_key) unique race.
            session.rollback()
            raise HTTPException(
                status_code=409, detail="preset name already exists")
        return _preset_view(row)

    @app.patch("/personality/presets/{preset_id}")
    def update_personality_preset(
        preset_id: str, body: PersonalityPresetPatchIn,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        """Owner-only preset edit; system/foreign ids → 404, duplicate name → 409."""
        from sqlalchemy.exc import IntegrityError

        from app.characters.personality import (
            SYSTEM_PRESETS,
            normalize_preset_name,
            validate_axes,
            validate_interests,
            validate_preset_name,
        )
        from app.db.models import CharacterPersonalityPreset

        row = _owned_preset(session, user, preset_id)
        try:
            if body.name is not None:
                name = validate_preset_name(body.name)
                name_key = normalize_preset_name(body.name)
                if name_key in SYSTEM_PRESETS:
                    raise HTTPException(
                        status_code=422, detail="preset name is reserved")
            axes = validate_axes(body.axes) if body.axes is not None else None
            interests = (
                validate_interests(body.interests)
                if body.interests is not None else None)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        if body.name is not None:
            duplicate = (
                session.query(CharacterPersonalityPreset)
                .filter(
                    CharacterPersonalityPreset.user_id == user.id,
                    CharacterPersonalityPreset.name_key == name_key,
                    CharacterPersonalityPreset.id != row.id,
                )
                .first()
            )
            if duplicate is not None:
                raise HTTPException(
                    status_code=409, detail="preset name already exists")
            row.name = name
            row.name_key = name_key
        if axes is not None:
            row.sociability = axes["sociability"]
            row.openness = axes["openness"]
            row.organization = axes["organization"]
            row.ambition = axes["ambition"]
        if interests is not None:
            row.interests = interests
        row.updated_at = _world_now(session)
        try:
            session.commit()
        except IntegrityError:
            # A concurrent rename won the (user_id, name_key) unique race.
            session.rollback()
            raise HTTPException(
                status_code=409, detail="preset name already exists")
        return _preset_view(row)

    @app.delete("/personality/presets/{preset_id}")
    def delete_personality_preset(
        preset_id: str,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        """Owner-only preset delete; existing character snapshots are copies
        and are NOT touched (system/foreign ids → 404)."""
        row = _owned_preset(session, user, preset_id)
        session.delete(row)
        session.commit()
        return {"ok": True}

    @app.get("/characters/{cid}/inventory")
    def get_inventory(cid: str, user: User = Depends(current_user), session: Session = Depends(db)):
        import json as _json

        from app.db.models import WorldObject

        character = (
            session.query(Character)
            .filter_by(world_id=state["settings"].world.world_id, id=cid)
            .first()
        )
        if character is None:
            raise HTTPException(status_code=404, detail="character not found")
        if character.user_id != user.id:
            raise HTTPException(status_code=403, detail="not your character")
        items = (
            session.query(WorldObject)
            .filter_by(owner_character_id=cid)
            .order_by(WorldObject.id)
            .all()
        )

        out = []
        for o in items:
            meta = {}
            try:
                meta = _json.loads(o.object_metadata)
                if not isinstance(meta, dict):
                    meta = {}
            except (ValueError, TypeError):
                meta = {}

            out.append({
                "id": o.id, "object_type": o.object_type,
                "quantity": o.quantity, "location_id": o.location_id,
                "condition": o.condition,
                "worn": meta.get("worn") is True,
                "slot": meta.get("slot") if isinstance(meta.get("slot"), str) else None,
            })
        return out


    # ---------- Dialogue / chat (R7, §63-65) ----------

    class DialogueStartIn(BaseModel):
        npc_id: str
        idempotency_key: str | None = None

    class DialogueMessageIn(BaseModel):
        content: str
        # #399 PR4 A2b-2c (C11): flag-ON command-adapter fields. Optional so
        # flag OFF keeps working byte-for-byte; under the flag ON both are
        # required (409 authority_required when absent).
        expected_epoch: int | None = None
        idempotency_key: str | None = None

    def _dialogue_session_owned(session: Session, user: User, session_id: str):
        from app.db.models import DialogueSession

        row = (
            session.query(DialogueSession)
            .filter_by(id=session_id, user_id=user.id)
            .first()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="dialogue session not found")
        return row

    @app.post("/dialogue/start", status_code=201)
    def dialogue_start(
        body: DialogueStartIn, request: Request,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        from app.db.models import DialogueSession

        character = _owned_character_by_user(session, user)

        def mutate(current):
            if not current.alive:
                raise HTTPException(422, "you do not own a living character")
            npc = session.query(Character).filter_by(
                world_id=current.world_id, id=body.npc_id,
            ).first()
            if npc is None:
                raise HTTPException(404, "npc not found")
            if not npc.alive:
                raise HTTPException(422, "npc is not alive")
            if npc.user_id is not None:
                raise HTTPException(422, "cannot chat with a player character")
            now = _world_now(session)
            base_sid = f"dlg_{current.user_id}_{npc.id}_{now}"
            sid = base_sid
            suffix = 1
            while session.get(DialogueSession, sid) is not None:
                suffix += 1
                sid = f"{base_sid}_{suffix}"
            session.add(DialogueSession(
                id=sid, world_id=current.world_id, user_id=current.user_id,
                character_id=current.id, npc_id=npc.id, location_id=current.location_id,
                started_at=now, ended_at=None, context={},
            ))
            session.flush()
            # #480 PR-8a: materialize NPC offers only on this successful
            # POST mutation (never on GET).
            _materialize_offer_for_encounter(session, current, npc, now)
            return {"session_id": sid, "npc_id": npc.id, "character_id": current.id}

        return _run_command(request, session, user, character, body.model_dump(), 201, mutate)

    def _owned_character_by_user(session: Session, user: User) -> Character:
        character = (
            session.query(Character)
            .filter_by(
                world_id=state["settings"].world.world_id,
                user_id=user.id, alive=True,
            )
            .first()
        )
        if character is None:
            raise HTTPException(status_code=422, detail="you do not own a living character")
        return character

    def _dialogue_message_fenced(
        request: Request, session: Session, user: User, session_id: str, body: DialogueMessageIn,
    ):
        """#399 PR4 A2b-2c (C11): flag-ON dialogue external-call fence.

        The LLM transport call is the long external step, so it runs BETWEEN
        two short ``serialized`` transactions and never inside the SQLite
        writer transaction:

        * transaction 1 authenticates from the live User, derives the
          session generation, fences the caller's epoch against the live
          CharacterPresence and replays a recorded receipt immediately (no
          provider call). It commits NO player-visible effect.
        * the reply is prepared (context, history, ``llm_reply``/fallback)
          with no writer transaction held.
        * the final transaction rechecks authority (fence + generation), the
          receipt and the dialogue state, then commits the message exchange,
          the encounter effect and the success receipt together. A lease
          revoked while the provider was pending therefore commits NOTHING
          (no message, no relationship effect, no success receipt) and the
          request returns 409.
        """
        from app.actions import arbiter
        from app.api.dialogue import (
            apply_dialogue_encounter,
            build_context,
            fallback_reply,
            llm_reply,
            safety_check,
            suggested_responses,
        )
        from app.db.models import Character as _C
        from app.db.models import CharacterPresence, DialogueMessage, DialogueSession
        from app.presence import lease as _lease

        expected_epoch = body.expected_epoch
        key = _command_key(request, body.model_dump())
        idempotency_key = body.idempotency_key or key
        if expected_epoch is None or key is None:
            raise HTTPException(status_code=409, detail="authority_required")
        try:
            expected_epoch = int(expected_epoch)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="bad_expected_epoch")
        content = body.content or ""
        semantic = {"content": content}
        error = safety_check(content)
        if error:
            raise HTTPException(status_code=422, detail=error)
        # Capture the scalars the locked work needs while the read
        # transaction is still live; the request session must be fresh (no
        # active transaction) to take the write lock, so it is rolled back
        # and reused for the serialized transactions.
        user_id, generation = user.id, user.session_generation
        session.rollback()
        receipt_payload = {
            "route": "dialogue_message",
            "session_id": session_id,
            "content": content,
        }
        # ---- short transaction 1: authority + receipt replay ----
        replayed = None
        with _lease.serialized(session):
            live_user = session.get(User, user_id, populate_existing=True)
            if live_user is None or live_user.session_generation != generation:
                raise HTTPException(status_code=401, detail="user not found")
            if live_user.disabled:
                raise HTTPException(status_code=403, detail="account disabled")
            session_generation = live_user.session_generation
            row = (
                session.query(DialogueSession)
                .filter_by(id=session_id, user_id=user_id)
                .first()
            )
            if row is None:
                raise HTTPException(
                    status_code=404, detail="dialogue session not found")
            char_id = row.character_id
            live_char = _owned_character(session, live_user, char_id)
            if row.world_id != live_char.world_id:
                raise HTTPException(404, "dialogue session not found")
            # Fence: the caller's epoch must match the LIVE lease epoch.
            presence_row = session.get(
                CharacterPresence, char_id, populate_existing=True)
            if presence_row is None or \
                    int(presence_row.epoch) != expected_epoch:
                raise _lease.PresenceError(
                    _lease.PRESENCE_STALE, 409, "authority epoch mismatch")
            authority_now = arbiter.utc_now(None)
            try:
                receipt = _lease.get_receipt(
                    session,
                    character_id=char_id,
                    owner_id=user_id,
                    session_generation=session_generation,
                    authority_epoch=expected_epoch,
                    idempotency_key=idempotency_key,
                    now_utc=authority_now,
                )
            except _lease.PresenceError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.code)
            scope, common = _locked_receipt(request, session, live_char, user_id, key, semantic)
            if common is not None:
                return JSONResponse(status_code=common[0], content=common[1])
            if receipt is not None:
                if _lease._payload_hash(receipt_payload) != receipt["payload_hash"]:
                    raise HTTPException(
                        status_code=409, detail=_lease.COMMAND_CONFLICT)
                outcome = receipt.get("outcome", {})
                if "npc_reply" not in outcome:
                    # A recorded rejection has no reply exchange to replay.
                    raise HTTPException(
                        status_code=409, detail="command_rejected")
                replayed = outcome
                _record_locked(request, session, scope, 200, replayed)
                session.commit()
        session.rollback()
        if replayed is not None:
            return replayed

        # ---- long external step: prepare the reply WITHOUT the writer lock ----
        # Nothing is flushed before this point, so the session holds no write
        # lock (only a WAL read snapshot) while the provider is pending.
        row = session.get(DialogueSession, session_id)
        if row is None:
            raise HTTPException(
                status_code=404, detail="dialogue session not found")
        user_char = session.get(_C, row.character_id)
        npc = session.get(_C, row.npc_id)
        if npc is None or not npc.alive or user_char is None or not user_char.alive:
            raise HTTPException(
                status_code=422, detail="dialogue participants must be alive")
        context = build_context(session, row.world_id, user_char, npc)
        # The request's own user message is not flushed yet: history is the
        # stored exchange plus the message being answered (same order the
        # legacy path gets after its flush).
        history = [
            {"sender": m.sender, "content": m.content}
            for m in session.query(DialogueMessage)
            .filter_by(session_id=row.id)
            .order_by(DialogueMessage.id)
            .all()
        ]
        history.append({"sender": "user", "content": content})
        # Fix round MAJOR-3: bracket the inference with an evidence
        # fingerprint; on the fallback path, refresh the projection
        # if evidence changed while the provider was pending.
        from app.api.dialogue import knowledge_fingerprint as _kf530
        from app.api.dialogue import refresh_projection_context as _rpc530

        _fp530 = _kf530(session, row.world_id, npc.id, user_char.id)
        reply = llm_reply(
            session, state["settings"], row.world_id, row, history, context,
            content,
        )
        if reply is None:
            source = "fallback"
            if _kf530(session, row.world_id, npc.id, user_char.id) != _fp530:
                context = _rpc530(
                    session, row.world_id, user_char, npc, context)
            reply = fallback_reply(context, user_char.first_name)
        else:
            source = "llm"
        suggestions = suggested_responses(context)
        session.rollback()

        # ---- short transaction 2: recheck authority, commit atomically ----
        result = None
        with _lease.serialized(session):
            live_user = session.get(User, user_id, populate_existing=True)
            if live_user is None or live_user.session_generation != generation:
                raise HTTPException(status_code=401, detail="user not found")
            if live_user.disabled:
                raise HTTPException(status_code=403, detail="account disabled")
            session_generation = live_user.session_generation
            locked_row = session.get(
                DialogueSession, session_id, populate_existing=True)
            if (
                locked_row is None or locked_row.user_id != user_id
                or locked_row.character_id != char_id
                or locked_row.world_id != state["settings"].world.world_id
            ):
                raise HTTPException(
                    status_code=404, detail="dialogue session not found")
            locked_char = session.get(
                _C, locked_row.character_id, populate_existing=True)
            locked_npc = session.get(
                _C, locked_row.npc_id, populate_existing=True)
            if locked_npc is None or not locked_npc.alive or \
                    locked_char is None or not locked_char.alive:
                raise HTTPException(
                    status_code=422,
                    detail="dialogue participants must be alive")
            # Re-fence against LIVE presence: a revocation that committed
            # while the provider was pending must fail here, before any
            # message/effect/receipt write.
            presence_row = session.get(
                CharacterPresence, locked_row.character_id,
                populate_existing=True,
            )
            if presence_row is None or \
                    int(presence_row.epoch) != expected_epoch:
                raise _lease.PresenceError(
                    _lease.PRESENCE_STALE, 409, "authority epoch mismatch")
            authority_now = arbiter.utc_now(None)
            try:
                receipt = _lease.get_receipt(
                    session,
                    character_id=locked_row.character_id,
                    owner_id=user_id,
                    session_generation=session_generation,
                    authority_epoch=expected_epoch,
                    idempotency_key=idempotency_key,
                    now_utc=authority_now,
                )
            except _lease.PresenceError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.code)
            scope, common = _locked_receipt(request, session, locked_char, user_id, key, semantic)
            if common is not None:
                return JSONResponse(status_code=common[0], content=common[1])
            if receipt is not None:
                # A concurrent duplicate committed while this provider call
                # was pending: replay it and commit NO second exchange.
                if _lease._payload_hash(receipt_payload) != receipt["payload_hash"]:
                    raise HTTPException(
                        status_code=409, detail=_lease.COMMAND_CONFLICT)
                outcome = receipt.get("outcome", {})
                if "npc_reply" not in outcome:
                    raise HTTPException(
                        status_code=409, detail="command_rejected")
                result = outcome
            else:
                now_ts = _world_now(session)
                session.add(DialogueMessage(
                    session_id=locked_row.id, sender="user", content=content,
                    source="user", game_timestamp=now_ts,
                ))
                session.flush()
                # Encounter affection runs on the flushed user message (the
                # hook excludes this session's latest row), exactly like the
                # legacy single-transaction path.
                relationship_effect, relationship_formed, relationship_band_changed = (
                    apply_dialogue_encounter(
                        session, locked_row.world_id, locked_row, now_ts,
                        state["settings"],
                    )
                )
                session.add(DialogueMessage(
                    session_id=locked_row.id, sender="npc", content=reply,
                    suggested_responses=suggestions, source=source,
                    game_timestamp=now_ts,
                ))
                result = {
                    "npc_reply": reply,
                    "suggested_responses": suggestions,
                    "session_id": locked_row.id,
                    "source": source,
                    "relationship_effect": relationship_effect,
                    "relationship_formed": relationship_formed,
                    "relationship_band_changed": relationship_band_changed,
                }
                try:
                    _lease.put_receipt(
                        session,
                        character_id=locked_row.character_id,
                        owner_id=user_id,
                        session_generation=session_generation,
                        authority_epoch=expected_epoch,
                        idempotency_key=idempotency_key,
                        payload=receipt_payload,
                        outcome=result,
                        now_utc=authority_now,
                    )
                except _lease.PresenceError as exc:
                    raise HTTPException(status_code=exc.status, detail=exc.code)
            _record_locked(request, session, scope, 200, result)
        session.commit()
        return result

    @app.post("/dialogue/{session_id}/message")
    def dialogue_message(
        session_id: str, body: DialogueMessageIn, request: Request,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        if state["settings"].world.presence_authority_enabled:
            return _dialogue_message_fenced(request, session, user, session_id, body)
        from app.api.dialogue import (
            apply_dialogue_encounter,
            build_context,
            fallback_reply,
            llm_reply,
            safety_check,
            suggested_responses,
        )
        from app.db.models import DialogueMessage, DialogueSession

        key = _command_key(request, body.model_dump())
        content = body.content or ""
        error = safety_check(content)
        if error:
            raise HTTPException(status_code=422, detail=error)

        initial = _dialogue_session_owned(session, user, session_id)
        user_id, generation, cid, npc_id = (
            user.id, user.session_generation, initial.character_id, initial.npc_id,
        )

        def validate():
            row = session.get(DialogueSession, session_id)
            user_char = _command_scope(session, user_id, generation, cid)
            if row is None or (
                row.user_id, row.character_id, row.npc_id, row.world_id
            ) != (user_id, cid, npc_id, user_char.world_id):
                raise HTTPException(404, "dialogue session not found")
            return row, user_char

        def participants_alive(user_char):
            npc = session.get(Character, npc_id)
            if (
                npc is None or npc.world_id != user_char.world_id
                or not npc.alive or not user_char.alive
            ):
                raise HTTPException(422, "dialogue participants must be alive")
            return npc

        semantic = {"content": content}
        session.rollback()
        with command_receipts.writer_txn(session):
            row, user_char = validate()
            _, common = _locked_receipt(request, session, user_char, user_id, key, semantic)
            if common is not None:
                return JSONResponse(status_code=common[0], content=common[1])
            participants_alive(user_char)
        session.rollback()

        row, user_char = validate()
        npc = participants_alive(user_char)
        context = build_context(session, row.world_id, user_char, npc)
        history = [
            {"sender": m.sender, "content": m.content}
            for m in session.query(DialogueMessage)
            .filter_by(session_id=row.id)
            .order_by(DialogueMessage.id)
            .all()
        ]
        history.append({"sender": "user", "content": content})
        world_id, player_name = row.world_id, user_char.first_name
        # Fix round MAJOR-3 (legacy path): same fingerprint bracket —
        # refresh the projection before the deterministic fallback if
        # evidence changed during inference.
        from app.api.dialogue import knowledge_fingerprint as _kf530
        from app.api.dialogue import refresh_projection_context as _rpc530

        _fp530 = _kf530(session, world_id, npc.id, user_char.id)
        session.expunge(row)
        session.rollback()
        reply = llm_reply(session, state["settings"], world_id, row, history, context, content)
        if reply is None:
            source = "fallback"
            if _kf530(session, world_id, npc.id, user_char.id) != _fp530:
                context = _rpc530(session, world_id, user_char, npc, context)
            reply = fallback_reply(context, player_name)
        else:
            source = "llm"
        suggestions = suggested_responses(context)

        def resolve(_):
            _, current = validate()
            return cid, user_id, current.world_id

        def execute(_):
            current_row, current = validate()
            participants_alive(current)
            now_ts = _world_now(session)
            session.add(DialogueMessage(
                session_id=session_id, sender="user", content=content,
                source="user", game_timestamp=now_ts,
            ))
            session.flush()
            effect, formed, changed = apply_dialogue_encounter(
                session, current_row.world_id, current_row, now_ts, state["settings"],
            )
            session.add(DialogueMessage(
                session_id=session_id, sender="npc", content=reply,
                suggested_responses=suggestions, source=source, game_timestamp=now_ts,
            ))
            return 200, {
                "npc_reply": reply, "suggested_responses": suggestions, "session_id": session_id,
                "source": source, "relationship_effect": effect, "relationship_formed": formed,
                "relationship_band_changed": changed,
            }

        status, result = command_receipts.execute_command(
            session, method=request.method, route=request.scope["route"].path,
            path_params=request.path_params, body=semantic, idempotency_key=key,
            resolve=resolve, execute=execute,
        )
        return JSONResponse(status_code=status, content=result)

    @app.get("/dialogue/{session_id}")
    def dialogue_get(
        session_id: str,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        from app.db.models import DialogueMessage

        row = _dialogue_session_owned(session, user, session_id)
        messages = (
            session.query(DialogueMessage)
            .filter_by(session_id=row.id)
            .order_by(DialogueMessage.id)
            .all()
        )
        return {
            "session_id": row.id,
            "character_id": row.character_id, "npc_id": row.npc_id,
            "started_at": row.started_at, "ended_at": row.ended_at,
            "messages": [
                {
                    "sender": m.sender, "content": m.content,
                    "suggested_responses": m.suggested_responses,
                    "game_timestamp": m.game_timestamp,
                    # #196: per-row provenance (backward-compatible
                    # addition — pre-#196 keys stay intact).
                    "source": m.source,
                }
                for m in messages
            ],
        }

    # ---------- #480 PR-8a: NPC offers ----------
    HELP_OFFER_CUTOFF_MINUTE = 1080

    class OfferCommandIn(BaseModel):
        expected_epoch: int | None = None
        idempotency_key: str | None = None
        # #489 D5: optional optimistic-concurrency input for help accept.
        # Omitted authorizes only the initial crate version (1); when
        # supplied it joins both intent hashes.
        expected_crate_version: int | None = None
        # #489 D9: explicit abort binds the expected linked task id.
        expected_task_id: int | None = None

    def _offer_dto(session: Session, offer, now: int) -> dict:
        from app.db.models import WorldObject as _WorldObject
        from app.simulation.engine import (
            crate_metadata,
            crate_projection,
        )

        npc = session.get(Character, offer.npc_character_id)
        npc_name = (
            f"{npc.first_name} {npc.last_name}".strip() if npc else ""
        )
        state = offer.state
        if state == "offered" and now >= int(offer.expires_game_ts):
            state = "expired"
        dto = {
            "id": offer.id,
            "kind": offer.kind,
            "state": state,
            "npc_id": offer.npc_character_id,
            "npc_name": npc_name,
            "expires_game_ts": offer.expires_game_ts,
            "task_id": offer.task_id,
            "gift_object_id": offer.gift_object_id,
            "observation_id": offer.observation_id,
            "game_day": offer.game_day,
        }
        # #489 D11 + orchestrator option (a): crate availability keys are
        # present ONLY when the linked voyage is not plain-available-v1
        # for this offer. Absent keys ≡ available at initial version 1
        # (the D5 omission rule); the m486 exact-key DTO pin stays intact.
        if offer.crate_id is not None:
            crate = (
                session.query(_WorldObject)
                .populate_existing()
                .filter_by(id=offer.crate_id)
                .first()
            )
            projection = crate_projection(crate) if crate is not None else None
            plain_available_v1 = (
                state == "offered"
                and projection is not None
                and projection["state"] == "available"
                and projection["version"] == 1
            )
            if not plain_available_v1:
                dto["crate_id"] = offer.crate_id
                dto["crate_available"] = False
                dto["crate_reason"] = None
                dto["outcome_event_id"] = None
                if projection is not None:
                    dto.update({
                        "crate_version": projection["version"],
                        "crate_phase": projection["phase"],
                        "crate_placement": projection["placement"],
                        "crate_holder_id": projection["holder_id"],
                        "crate_day": projection["day"],
                        "crate_deadline": projection["deadline"],
                        "crate_state": projection["state"],
                        "outcome_event_id": crate_metadata(crate).get(
                            "outcome_event_id"),
                    })
                    if state == "offered":
                        if projection["state"] == "delivered":
                            dto["crate_reason"] = "CRATE_DELIVERED"
                        elif projection["state"] in ("reserved", "carrying"):
                            dto["crate_reason"] = "CRATE_TAKEN"
                        else:
                            dto["crate_available"] = True
                    elif state == "expired":
                        dto["crate_reason"] = "OFFER_EXPIRED"
        return dto

    def _persist_expired_offers(session: Session, world_id: str, now: int,
                                player_id: str | None = None) -> None:
        from app.db.models import NpcOffer

        query = session.query(NpcOffer).filter(
            NpcOffer.world_id == world_id,
            NpcOffer.state == "offered",
            NpcOffer.expires_game_ts <= now,
        )
        if player_id is not None:
            query = query.filter(NpcOffer.player_character_id == player_id)
        changed = False
        for row in query.all():
            row.state = "expired"
            row.updated_at = now
            session.add(row)
            changed = True
        if changed:
            session.flush()

    def _offers_for_day(session: Session, wid: str, npc_id: str,
                        player_id: str, kind: str, day: int):
        from app.db.models import NpcOffer

        return (
            session.query(NpcOffer)
            .filter_by(
                world_id=wid, npc_character_id=npc_id,
                player_character_id=player_id, kind=kind, game_day=day,
            )
            .first()
        )

    def _materialize_offer_for_encounter(session: Session, current: Character,
                                         npc: Character, now: int):
        """Create/reuse the day's help or evening offer on dialogue start."""
        from sqlalchemy.exc import IntegrityError

        from app.db.models import NpcOffer
        from app.simulation.engine import (
            _is_offer_crate,
            find_offer_crate,
            find_offer_pier,
            offer_anna_character_id,
        )

        wid = current.world_id
        _persist_expired_offers(session, wid, now, current.id)
        if (
            npc.id != offer_anna_character_id(wid)
            or not npc.alive or npc.user_id is not None
            or not current.alive
        ):
            return None
        pier = find_offer_pier(session, wid)
        if pier is None:
            return None
        crate = find_offer_crate(session, wid, pier.id)
        if crate is None:
            # #489 D3: a qualifying dialogue POST provisions today's cargo
            # when the clock advanced without a tick (a historical voyage
            # crate proves rollover) — but never repairs a same-day crate
            # that was deleted (no historical marker, or today's offers
            # already reference the missing cargo).
            from app.db.models import WorldObject as _WorldObject
            from app.simulation.engine import (
                crate_day_of,
                ensure_offer_facts,
            )

            today = int(now) // 1440
            has_today_offer = (
                session.query(NpcOffer.id)
                .filter_by(world_id=wid, game_day=today)
                .first()
                is not None
            )
            has_historical_crate = any(
                _is_offer_crate(row)
                and crate_day_of(row) is not None
                and crate_day_of(row) < today
                for row in session.query(_WorldObject)
                .filter_by(world_id=wid, location_id=pier.id)
                .order_by(_WorldObject.id)
                .all()
            )
            if has_historical_crate and not has_today_offer:
                ensure_offer_facts(session, wid, timestamp=now)
                session.flush()
                crate = find_offer_crate(session, wid, pier.id)
        if (
            crate is None
            or crate.location_id != pier.id
            or not _is_offer_crate(crate)
        ):
            return None
        if current.location_id != pier.id or npc.location_id != pier.id:
            return None
        day = int(now) // 1440
        minute = int(now) % 1440
        if minute < HELP_OFFER_CUTOFF_MINUTE:
            existing = _offers_for_day(
                session, wid, npc.id, current.id, "help_unload", day)
            if existing is not None:
                return existing
            row = NpcOffer(
                world_id=wid, npc_character_id=npc.id,
                player_character_id=current.id, kind="help_unload",
                game_day=day, state="offered", task_id=None,
                crate_id=crate.id, gift_object_id=None, observation_id=None,
                expires_game_ts=day * 1440 + HELP_OFFER_CUTOFF_MINUTE,
                created_at=now, updated_at=now,
            )
            try:
                with session.begin_nested():
                    session.add(row)
                    session.flush()
                return row
            except IntegrityError:
                if row in session:
                    session.expunge(row)
                return _offers_for_day(
                    session, wid, npc.id, current.id, "help_unload", day)
        # evening window: at/after 18:00, only after same-day completed help
        help_offer = _offers_for_day(
            session, wid, npc.id, current.id, "help_unload", day)
        if help_offer is None or help_offer.state != "completed":
            return None
        existing = _offers_for_day(
            session, wid, npc.id, current.id, "evening_fish", day)
        if existing is not None:
            return existing
        row = NpcOffer(
            world_id=wid, npc_character_id=npc.id,
            player_character_id=current.id, kind="evening_fish",
            game_day=day, state="offered", task_id=None,
            crate_id=crate.id, gift_object_id=None, observation_id=None,
            expires_game_ts=(day + 1) * 1440,
            created_at=now, updated_at=now,
        )
        try:
            with session.begin_nested():
                session.add(row)
                session.flush()
            return row
        except IntegrityError:
            if row in session:
                session.expunge(row)
            return _offers_for_day(
                session, wid, npc.id, current.id, "evening_fish", day)

    @app.get("/characters/{cid}/offers")
    def get_character_offers(
        cid: str, user: User = Depends(current_user),
        session: Session = Depends(db),
    ):
        """#480 PR-8a: owner-scoped offers list (effective expiry on read)."""
        from app.db.models import NpcOffer

        character = _owned_character(session, user, cid)
        now = _world_now(session)
        rows = (
            session.query(NpcOffer)
            .filter_by(
                world_id=character.world_id,
                player_character_id=character.id,
            )
            .order_by(NpcOffer.id.desc())
            .all()
        )
        return {"offers": [_offer_dto(session, row, now) for row in rows]}

    def _execute_offer_command(session: Session, current: Character, oid: int,
                               action: str, settings,
                               *, authority_epoch=None,
                               session_generation=None, now_utc=None,
                               expected_crate_version=None,
                               expected_task_id=None):
        import json as _json

        from app.actions.lifecycle import enqueue_task
        from app.db.models import (
            Character as _Character,
        )
        from app.db.models import (
            CharacterTask,
            NpcOffer,
            WorldObject,
        )
        from app.inventory import create_object
        from app.simulation.engine import (
            _emit_crate_changed,
            _is_offer_crate,
            crate_metadata,
            crate_phase_of,
            crate_projection,
            crate_version_of,
            find_offer_crate,
            find_offer_pier,
            offer_anna_character_id,
        )

        def _accept_body(offer_row, crate_row=None):
            body = {
                "offer_id": offer_row.id,
                "task_id": offer_row.task_id,
                "state": offer_row.state,
            }
            if crate_row is not None:
                projection = crate_projection(crate_row)
                if projection is not None:
                    body.update({
                        "crate_id": projection["object_id"],
                        "crate_version": projection["version"],
                        "crate_phase": projection["phase"],
                        "crate_placement": projection["placement"],
                        "crate_day": projection["day"],
                        "crate_deadline": projection["deadline"],
                    })
            return body

        def _crate_of(offer_row):
            # populate_existing: replay bodies and denial classification
            # must project the committed crate row, never a stale cache.
            if offer_row.crate_id is None:
                return None
            return (
                session.query(WorldObject)
                .populate_existing()
                .filter_by(id=offer_row.crate_id)
                .first()
            )

        now = _world_now(session)
        _persist_expired_offers(session, current.world_id, now, current.id)
        offer = (
            session.query(NpcOffer)
            .filter_by(
                world_id=current.world_id, id=oid,
                player_character_id=current.id,
            )
            .first()
        )
        if offer is None:
            raise HTTPException(status_code=404, detail="offer not found")
        # #489 D4: same-owner replay precedes gameplay freshness checks.
        if action == "accept" and offer.state == "accepted":
            return 200, _accept_body(offer, _crate_of(offer))
        if action == "accept" and offer.state == "completed":
            return 200, _accept_body(offer, _crate_of(offer))
        if offer.state == "offered" and now >= int(offer.expires_game_ts):
            offer.state = "expired"
            offer.updated_at = now
            session.add(offer)
            session.flush()
            return 409, {"detail": "OFFER_EXPIRED"}
        if action == "decline":
            if offer.state == "declined":
                return 200, {"offer_id": offer.id, "state": "declined"}
            if offer.state == "offered":
                offer.state = "declined"
                offer.updated_at = now
                session.add(offer)
                session.flush()
                return 200, {"offer_id": offer.id, "state": "declined"}
            if offer.state == "expired":
                return 409, {"detail": "OFFER_EXPIRED"}
            return 409, {"detail": "OFFER_UNAVAILABLE"}
        if action == "cancel":
            # #489 D9: explicit abort bound to the expected task id.
            if offer.state != "accepted":
                return 409, {"detail": "OFFER_UNAVAILABLE"}
            if (
                expected_task_id is not None
                and int(expected_task_id) != offer.task_id
            ):
                return 409, {"detail": "OFFER_UNAVAILABLE"}
            from app.actions.lifecycle import (
                _cancel_planned_task,
                interrupt_active_task,
                settle_offer_for_task,
            )

            task = (
                session.get(CharacterTask, offer.task_id)
                if offer.task_id is not None else None
            )
            if task is None:
                offer.state = "cancelled"
                offer.updated_at = now
                session.add(offer)
                session.flush()
                from app.simulation.engine import _release_crate_for_offer

                _release_crate_for_offer(session, offer, now)
                return 200, {"offer_id": offer.id, "state": "cancelled",
                             "task_id": offer.task_id}
            if task.status == "planned":
                _cancel_planned_task(task, "offer_cancelled", now)
                settle_offer_for_task(session, task, "cancelled", now)
                return 200, {"offer_id": offer.id, "state": "cancelled",
                             "task_id": task.id}
            if task.status == "active":
                if task.ends_at is not None and int(task.ends_at) <= now:
                    return 409, {"detail": "TASK_DUE"}
                interrupt_active_task(
                    session, current, task, now, settings,
                    reason="offer_cancelled",
                )
                return 200, {"offer_id": offer.id, "state": "cancelled",
                             "task_id": task.id}
            if task.status == "failed":
                settle_offer_for_task(session, task, "failed", now)
                return 200, {"offer_id": offer.id, "state": "failed",
                             "task_id": task.id}
            if task.status == "cancelled":
                settle_offer_for_task(session, task, "cancelled", now)
                return 200, {"offer_id": offer.id, "state": "cancelled",
                             "task_id": task.id}
            return 409, {"detail": "OFFER_UNAVAILABLE"}
        # accept
        if offer.state == "expired":
            return 409, {"detail": "OFFER_EXPIRED"}
        if offer.state != "offered":
            return 409, {"detail": "OFFER_UNAVAILABLE"}
        # revalidate identity/location/facts under the lock
        npc = session.get(_Character, offer.npc_character_id)
        if (
            not current.alive or npc is None or not npc.alive
            or npc.world_id != current.world_id
            or npc.user_id is not None
            or npc.id != offer_anna_character_id(current.world_id)
            or current.location_id != npc.location_id
        ):
            return 409, {"detail": "OFFER_UNAVAILABLE"}
        if offer.kind == "help_unload":
            pier = find_offer_pier(session, current.world_id)
            crate = (
                find_offer_crate(session, current.world_id, pier.id)
                if pier is not None else None
            )
            if crate is not None:
                # populate_existing (round-3 consistency): the phase/meta
                # classification below must read the committed row.
                crate = (
                    session.query(WorldObject)
                    .populate_existing()
                    .filter_by(id=crate.id)
                    .first()
                )
            if (
                pier is None
                or crate is None
                or current.location_id != pier.id
                or npc.location_id != pier.id
                or offer.crate_id != crate.id
                or crate.location_id != pier.id
                or not _is_offer_crate(crate)
            ):
                return 409, {"detail": "OFFER_UNAVAILABLE"}

            def _classify_denial():
                """#489 D6 precedence, classified from fresh rows."""
                fresh_offer = (
                    session.query(NpcOffer)
                    .populate_existing()
                    .filter_by(id=offer.id)
                    .first()
                )
                if fresh_offer is not None and fresh_offer.state == "accepted":
                    return 200, _accept_body(fresh_offer, _crate_of(fresh_offer))
                if fresh_offer is not None and fresh_offer.state == "completed":
                    return 200, _accept_body(fresh_offer, _crate_of(fresh_offer))
                if now >= int(offer.expires_game_ts):
                    return 409, {"detail": "OFFER_EXPIRED"}
                fresh_crate = _crate_of(offer)
                if fresh_crate is not None:
                    phase = crate_phase_of(fresh_crate)
                    if phase == "roof":
                        return 409, {"detail": "CRATE_DELIVERED"}
                    meta = crate_metadata(fresh_crate)
                    if phase == "carrying" or meta.get("offer_id") is not None:
                        return 409, {"detail": "CRATE_TAKEN"}
                    if expected_crate_version is not None:
                        if int(expected_crate_version) != crate_version_of(fresh_crate):
                            return 409, {"detail": "CRATE_STALE"}
                    elif crate_version_of(fresh_crate) != 1:
                        return 409, {"detail": "CRATE_STALE"}
                return 409, {"detail": "OFFER_UNAVAILABLE"}

            # #489 D6/D5: pre-claim classification (deadline already handled
            # above; taken/delivered/stale before any write).
            phase_now = crate_phase_of(crate)
            if phase_now == "roof":
                return 409, {"detail": "CRATE_DELIVERED"}
            meta_now = crate_metadata(crate)
            if phase_now == "carrying" or meta_now.get("offer_id") is not None:
                return 409, {"detail": "CRATE_TAKEN"}
            if expected_crate_version is not None:
                if int(expected_crate_version) != crate_version_of(crate):
                    return 409, {"detail": "CRATE_STALE"}
            elif crate_version_of(crate) != 1:
                return 409, {"detail": "CRATE_STALE"}
            busy = (
                session.query(CharacterTask.id)
                .filter_by(character_id=current.id, status="active")
                .first()
                is not None
            )
            if busy:
                return 409, {"detail": "BUSY"}

            class _ClaimLost(Exception):
                pass

            class _BusyLost(Exception):
                pass

            # populate_existing: old_raw feeds the reservation CAS below;
            # never CAS against a stale identity-map row.
            crate = (
                session.query(WorldObject)
                .populate_existing()
                .filter_by(id=crate.id)
                .first()
            )
            before_proj = crate_projection(crate)
            old_raw = crate.object_metadata
            try:
                with session.begin_nested():
                    task = enqueue_task(
                        session, current.world_id, current, "HELP_UNLOAD",
                        "player",
                        {"offer_id": offer.id, "crate_id": offer.crate_id},
                        now, settings,
                        authority_epoch=authority_epoch,
                        session_generation=session_generation,
                        now_utc=now_utc,
                    )
                    if task is None:
                        raise _BusyLost
                    new_meta = crate_metadata(crate)
                    new_meta.update({
                        "phase": "deck",
                        "offer_id": offer.id,
                        "task_id": task.id,
                        "executor_id": current.id,
                    })
                    if "day" not in new_meta:
                        new_meta["day"] = int(now) // 1440
                    if "deadline" not in new_meta:
                        new_meta["deadline"] = new_meta["day"] * 1440 + 1080
                    new_meta["version"] = crate_version_of(crate) + 1
                    crate_rows = (
                        session.query(WorldObject)
                        .filter(
                            WorldObject.id == crate.id,
                            WorldObject.world_id == current.world_id,
                            WorldObject.visual_instance_id == crate.visual_instance_id,
                            WorldObject.location_id == pier.id,
                            WorldObject.owner_character_id.is_(None),
                            WorldObject.object_metadata == old_raw,
                        )
                        .update(
                            {"object_metadata": _json.dumps(
                                new_meta, sort_keys=True)},
                            synchronize_session=False,
                        )
                    )
                    if int(crate_rows or 0) != 1:
                        raise _ClaimLost
                    offer_rows = (
                        session.query(NpcOffer)
                        .filter_by(
                            id=offer.id, state="offered",
                            world_id=current.world_id,
                            player_character_id=current.id,
                        )
                        .update(
                            {"state": "accepted", "task_id": task.id,
                             "updated_at": now},
                            synchronize_session=False,
                        )
                    )
                    if int(offer_rows or 0) != 1:
                        raise _ClaimLost
                    session.flush()
                    session.expire(crate)
                    _emit_crate_changed(
                        session, current.world_id, now, crate, "reserved",
                        before_proj, crate_projection(crate),
                        actor_id=current.id,
                    )
            except _BusyLost:
                return 409, {"detail": "BUSY"}
            except _ClaimLost:
                return _classify_denial()
            fresh_offer = (
                session.query(NpcOffer)
                .populate_existing()
                .filter_by(id=offer.id)
                .first()
            )
            session.expire(crate)
            return 201, _accept_body(fresh_offer, crate)
        if offer.kind == "evening_fish":
            updated = session.query(NpcOffer).filter_by(
                id=offer.id, state="offered",
                world_id=current.world_id,
                player_character_id=current.id,
            ).update(
                {"state": "completed", "updated_at": now},
                synchronize_session=False,
            )
            if int(updated or 0) != 1:
                fresh = (
                    session.query(NpcOffer)
                    .populate_existing()
                    .filter_by(id=offer.id)
                    .first()
                )
                if fresh is not None and fresh.state == "completed":
                    return 200, {
                        "offer_id": fresh.id,
                        "task_id": fresh.task_id,
                        "state": "completed",
                    }
                return 409, {"detail": "OFFER_UNAVAILABLE"}
            fish = create_object(
                session, current.world_id, "fish",
                current.location_id, 1,
                owner_character_id=current.id, metadata={},
            )
            fish_id = fish.id
            fresh = (
                session.query(NpcOffer)
                .populate_existing()
                .filter_by(id=offer.id)
                .first()
            )
            fresh.gift_object_id = fish_id
            fresh.updated_at = now
            session.add(fresh)
            session.flush()
            return 201, {
                "offer_id": fresh.id,
                "task_id": fresh.task_id,
                "state": "completed",
            }
        return 409, {"detail": "OFFER_UNAVAILABLE"}

    def _offer_command_route(request: Request, session: Session, user: User,
                             cid: str, oid: int, action: str, body):
        payload = body.model_dump() if body is not None else {}
        # #489 D5: absent expected_* fields stay out of both intent hashes
        # (legacy receipts keep their original digest).
        for _field in ("expected_crate_version", "expected_task_id"):
            if payload.get(_field) is None:
                payload.pop(_field, None)
        expected_crate_version = (
            body.expected_crate_version if body is not None else None)
        expected_task_id = (
            body.expected_task_id if body is not None else None)
        key = _command_key(request, payload)
        if key is None:
            raise HTTPException(status_code=422, detail="idempotency_key_required")
        route = request.scope["route"].path
        if settings.world.presence_authority_enabled:
            from app.actions import arbiter
            from app.db.models import CharacterPresence
            from app.presence import lease as _lease

            expected_epoch = body.expected_epoch if body is not None else None
            if expected_epoch is None:
                raise HTTPException(status_code=409, detail="authority_required")
            expected_epoch = int(expected_epoch)
            user_id = user.id
            char_id = cid
            idem_key = (
                body.idempotency_key
                if body is not None and body.idempotency_key else key
            )
            session.rollback()
            status = None
            result = None
            with _lease.serialized(session):
                live_user = session.get(User, user_id)
                if live_user is None:
                    raise HTTPException(status_code=401, detail="user not found")
                if live_user.disabled:
                    raise HTTPException(status_code=403, detail="account disabled")
                session_generation = live_user.session_generation
                live_char = session.get(Character, char_id)
                if live_char is None:
                    raise HTTPException(status_code=404, detail="character not found")
                if live_char.user_id != user_id:
                    raise HTTPException(status_code=403, detail="not your character")
                if live_char.world_id != settings.world.world_id:
                    raise HTTPException(status_code=404, detail="character not found")
                presence_row = session.get(CharacterPresence, char_id)
                if presence_row is None or \
                        int(presence_row.epoch) != expected_epoch:
                    raise _lease.PresenceError(
                        _lease.PRESENCE_STALE, 409, "authority epoch mismatch")
                authority_now = arbiter.utc_now(None)
                receipt_payload = {
                    "route": f"offer_{action}",
                    "character_id": char_id,
                    "offer_id": int(oid),
                    "action": action,
                }
                if expected_crate_version is not None:
                    receipt_payload["expected_crate_version"] = (
                        int(expected_crate_version))
                if expected_task_id is not None:
                    receipt_payload["expected_task_id"] = int(expected_task_id)
                try:
                    receipt = _lease.get_receipt(
                        session, character_id=char_id, owner_id=user_id,
                        session_generation=session_generation,
                        authority_epoch=expected_epoch,
                        idempotency_key=idem_key, now_utc=authority_now,
                    )
                except _lease.PresenceError as exc:
                    raise HTTPException(status_code=exc.status, detail=exc.code)
                scope, common = _locked_receipt(
                    request, session, live_char, user_id, key, payload)
                if common is not None:
                    return JSONResponse(status_code=common[0], content=common[1])
                if receipt is not None:
                    if _lease._payload_hash(receipt_payload) != receipt["payload_hash"]:
                        raise HTTPException(
                            status_code=409, detail=_lease.COMMAND_CONFLICT)
                    result = receipt.get("outcome") or {}
                    status = 200
                else:
                    status, result = _execute_offer_command(
                        session, live_char, int(oid), action, settings,
                        authority_epoch=expected_epoch,
                        session_generation=session_generation,
                        now_utc=authority_now,
                        expected_crate_version=expected_crate_version,
                        expected_task_id=expected_task_id,
                    )
                    if 200 <= int(status) < 300:
                        try:
                            _lease.put_receipt(
                                session, character_id=char_id, owner_id=user_id,
                                session_generation=session_generation,
                                authority_epoch=expected_epoch,
                                idempotency_key=idem_key,
                                payload=receipt_payload, outcome=result,
                                now_utc=authority_now,
                            )
                        except _lease.PresenceError as exc:
                            raise HTTPException(
                                status_code=exc.status, detail=exc.code)
                if 200 <= int(status) < 300:
                    _record_locked(request, session, scope, status, result)
                elif int(status) == 409 and scope["key"]:
                    # #489 D7: bounded gameplay denials persist via the
                    # common receipt (canonical in ON mode; the lease
                    # receipt stays success-only).
                    command_receipts.record_receipt(
                        session, **scope,
                        route=request.scope["route"].path,
                        http_status=int(status), content=result,
                    )
            session.commit()
            return JSONResponse(status_code=status, content=result)
        user_id, generation = user.id, user.session_generation
        session.rollback()
        with command_receipts.writer_txn(session):
            live_char = _command_scope(session, user_id, generation, cid)
            digest = command_receipts.intent_hash(
                method=request.method, route=route,
                path_params=request.path_params, body=payload,
                world_id=live_char.world_id, character_id=cid,
            )
            replayed = command_receipts.replay_or_conflict(
                session, character_id=cid, owner_id=user_id,
                world_id=live_char.world_id, key=key, payload_hash=digest,
            )
            if replayed is not None:
                session.rollback()
                return JSONResponse(status_code=replayed[0], content=replayed[1])
            status, result = _execute_offer_command(
                session, live_char, int(oid), action, settings,
                expected_crate_version=expected_crate_version,
                expected_task_id=expected_task_id,
            )
            # #489 D7: persist exact 201/200 and bounded gameplay 409
            # outcomes before commit (never by throwing inside the writer).
            if 200 <= int(status) < 300 or int(status) == 409:
                command_receipts.record_receipt(
                    session, character_id=cid, owner_id=user_id,
                    world_id=live_char.world_id, key=key, payload_hash=digest,
                    route=route, http_status=status, content=result,
                )
        session.commit()
        return JSONResponse(status_code=status, content=result)

    @app.post("/characters/{cid}/offers/{oid}/accept")
    def accept_offer(
        cid: str, oid: int, request: Request,
        body: OfferCommandIn | None = None,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        return _offer_command_route(
            request, session, user, cid, oid, "accept", body)

    @app.post("/characters/{cid}/offers/{oid}/decline")
    def decline_offer(
        cid: str, oid: int, request: Request,
        body: OfferCommandIn | None = None,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        return _offer_command_route(
            request, session, user, cid, oid, "decline", body)

    @app.post("/characters/{cid}/offers/{oid}/cancel")
    def cancel_offer(
        cid: str, oid: int, request: Request,
        body: OfferCommandIn | None = None,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        # #489 D9: explicit abort of the accepted help transfer.
        return _offer_command_route(
            request, session, user, cid, oid, "cancel", body)

    # Expose dependency accessors for sub-routers added in later chunks
    app.state.settings = settings
    app.state.session_factory = session_factory
    app.state.current_user = current_user
    app.state.db = db
    from app.api.return_routes import register_return_routes
    from app.presence import return_summary

    register_return_routes(
        app, _command_scope, return_summary.relevance_filter,
        return_summary.render_qualifying_events,
    )
    # #472 PR-3B: observation routes treat a missing consumer as unavailable
    # (503); the lifespan assigns the live consumer when started.
    app.state.observation_consumer = None
    # #398 HOLD-3: the resolved HMAC secret lived only inside this factory
    # until now. The personality draft route signs a stateless provenance
    # token with it and the PATCH verifies it. Kept in memory only — never
    # logged, never persisted.
    app.state.personality_draft_secret = get_secret(settings)

    # ---------- Admin (M8, §82-86) ----------

    def require_role(minimum: str):
        allowed = {
            "moderator": {"moderator", "admin", "developer"},
            "admin": {"admin", "developer"},
        }[minimum]

        def guard(user: User = Depends(current_user)) -> User:
            if user.role not in allowed:
                raise HTTPException(status_code=403, detail="insufficient role")
            return user

        return guard

    def audit(
        session: Session, admin_user: User, action: str,
        target_type: str, target_id, payload=None,
    ):
        from datetime import datetime as _dt

        from app.db.models import AdminAuditLog

        entry = AdminAuditLog(
            world_id=state["settings"].world.world_id,
            admin_user_id=admin_user.id,
            action=action,
            target_type=target_type,
            target_id=str(target_id) if target_id is not None else None,
            payload=payload or {},
            wall_created_at=_dt.utcnow().isoformat(),
        )
        session.add(entry)
        session.flush()

    @app.get("/admin/overview")
    def admin_overview(
        user: User = Depends(require_role("moderator")),
        session: Session = Depends(db),
    ):
        import time as _time

        from app.db.models import (
            Character,
            CharacterTask,
            WorldClock,
            WorldEvent,
        )

        world_id = state["settings"].world.world_id
        started = getattr(app.state, "started_at", None)
        users_count = session.query(User).count()
        players = session.query(Character).filter(Character.user_id.isnot(None)).count()
        npcs = session.query(Character).filter(Character.user_id.is_(None)).count()
        active_tasks = (
            session.query(CharacterTask)
            .filter(CharacterTask.status.in_(["planned", "active"]))
            .count()
        )
        hour_ago = max(0, _world_now(session) - 60)
        events_last_hour = (
            session.query(WorldEvent)
            .filter(
                WorldEvent.world_id == world_id,
                WorldEvent.id > 0,
                WorldEvent.game_timestamp >= hour_ago,
            )
            .count()
        )
        clock = session.get(WorldClock, world_id)
        return {
            "users": users_count,
            "players": players,
            "npcs": npcs,
            "active_tasks": active_tasks,
            "events_last_hour": events_last_hour,
            "world_clock": {
                "game_timestamp": clock.game_timestamp if clock else 0,
                "day": (clock.game_timestamp // 1440) if clock else 0,
                "is_paused": bool(clock.is_paused) if clock else False,
                "time_scale": clock.time_scale if clock else 1.0,
            },
            "schema_version": _schema_version(session),
            "uptime_sec": int(_time.time() - started) if started else 0,
            "ws_connections": getattr(app.state, "ws_connections", 0),
        }

    class TimescaleIn(BaseModel):
        time_scale: float

    class TeleportIn(BaseModel):
        location_id: int

    @app.post("/admin/world/pause")
    def admin_pause(
        user: User = Depends(require_role("admin")), session: Session = Depends(db)
    ):
        from app.db.models import WorldClock

        clock = session.get(WorldClock, state["settings"].world.world_id)
        if clock is None:
            raise HTTPException(status_code=404, detail="world clock not found")
        previous = bool(clock.is_paused)
        clock.is_paused = True
        audit(session, user, "pause_world", "world",
              state["settings"].world.world_id, {"previous": previous})
        session.commit()
        return {"is_paused": True}

    @app.post("/admin/world/resume")
    def admin_resume(
        user: User = Depends(require_role("admin")), session: Session = Depends(db)
    ):
        from app.db.models import WorldClock

        clock = session.get(WorldClock, state["settings"].world.world_id)
        if clock is None:
            raise HTTPException(status_code=404, detail="world clock not found")
        clock.is_paused = False
        audit(session, user, "resume_world", "world",
              state["settings"].world.world_id, {})
        session.commit()
        return {"is_paused": False}

    @app.post("/admin/world/timescale")
    def admin_timescale(
        body: TimescaleIn,
        user: User = Depends(require_role("admin")),
        session: Session = Depends(db),
    ):
        from app.db.models import WorldClock

        if body.time_scale <= 0:
            raise HTTPException(status_code=422, detail="time_scale must be > 0")
        clock = session.get(WorldClock, state["settings"].world.world_id)
        if clock is None:
            raise HTTPException(status_code=404, detail="world clock not found")
        previous = clock.time_scale
        clock.time_scale = body.time_scale
        audit(session, user, "set_timescale", "world",
              state["settings"].world.world_id,
              {"previous": previous, "new": body.time_scale})
        session.commit()
        return {"time_scale": body.time_scale}

    @app.post("/admin/characters/{cid}/teleport")
    def admin_teleport(
        cid: str,
        body: TeleportIn,
        user: User = Depends(require_role("admin")),
        session: Session = Depends(db),
    ):
        from app.db.models import Location

        character = (
            session.query(Character)
            .filter_by(world_id=state["settings"].world.world_id, id=cid)
            .first()
        )
        if character is None:
            raise HTTPException(status_code=404, detail="character not found")
        if not character.alive:
            raise HTTPException(status_code=422, detail="character is not alive")
        location = session.get(Location, body.location_id)
        if location is None or location.world_id != state["settings"].world.world_id:
            raise HTTPException(status_code=422, detail="unknown location")
        previous = character.location_id
        character.location_id = body.location_id
        audit(session, user, "teleport_character", "character", cid,
              {"previous": previous, "new": body.location_id})
        session.commit()
        return {"character_id": cid, "location_id": body.location_id}

    @app.post("/admin/tasks/{task_id}/cancel")
    def admin_cancel_task(
        task_id: str,
        user: User = Depends(require_role("admin")),
        session: Session = Depends(db),
    ):
        from app.actions.lifecycle import WISH_STATUS_CANCELLED, settle_wish_for_task
        from app.db.models import CharacterTask

        task = session.get(CharacterTask, int(task_id))
        if task is None:
            raise HTTPException(status_code=404, detail="task not found")
        if task.status in ("completed", "failed", "cancelled"):
            raise HTTPException(status_code=409, detail="task already terminal")
        now_ts = _world_now(session)
        task.status = "cancelled"
        if task.ends_at is None or task.ends_at > now_ts:
            task.ends_at = now_ts  # stop-the-clock semantics (§61)
        from app.actions.lifecycle import settle_offer_for_task
        settle_offer_for_task(session, task, "cancelled", now_ts)
        # #532 D3 + fix round: admin-cancel of one agreed-meal task
        # releases the pair, rooted at an explicit TASK_FAILED event so
        # private failure participation records capture correctly.
        try:
            from app.events.events import EventType, log_event
            from app.social import resident_proposals as _props532adm

            _bound532adm, _role532adm = (
                _props532adm.proposal_role_for_task(session, task))
            if _bound532adm is not None:
                _fail_ev532 = log_event(
                    session, task.world_id if hasattr(task, "world_id")
                    else session.get(Character, task.character_id).world_id,
                    now_ts, EventType.TASK_FAILED,
                    actor_id=task.character_id,
                    payload={"task_type": task.task_type,
                             "task_id": task.id, "reason": "admin_cancel"})
                _props532adm.settle_proposal_for_task(
                    session, task, "failed", int(now_ts),
                    failure_event_id=int(_fail_ev532), settings=None,
                    reason_code="admin_cancelled")
        except Exception:
            pass
        # #400 W2-B: admin cancellation is a terminal writer for the wish
        # chain too; an already terminal wish keeps its outcome.
        settle_wish_for_task(
            session, task, WISH_STATUS_CANCELLED, now_ts,
            terminal_reason="admin_cancel",
        )
        audit(session, user, "cancel_task", "task", task_id,
              {"character_id": task.character_id, "previous_status": task.status})
        session.commit()
        return {"task_id": task.id, "status": task.status}

    def _revoke_disabled_user_leases(session: Session, target: User) -> None:
        """#399 PR4 A3a: revoke every lease of the account being disabled.

        Runs inside the caller's serialized transaction; nothing here commits.
        The lazy import keeps presence out of app startup.
        """
        from app.db.models import CharacterPresence
        from app.db.models import WorldClock as WorldClockModel
        from app.presence import lease as _lease

        clock_row = (
            session.query(WorldClockModel)
            .filter_by(world_id=settings.world.world_id)
            .first()
        )
        game_timestamp = int(clock_row.game_timestamp) if clock_row is not None else 0
        for presence in (
            session.query(CharacterPresence)
            .filter(CharacterPresence.owner_id == target.id)
            .all()
        ):
            _lease.revoke(
                session,
                character_id=presence.character_id,
                owner_id=target.id,
                reason="disable",
                runtime_generation=presence.runtime_generation,
                game_timestamp=game_timestamp,
                event_cursor=None,
            )

    @app.post("/admin/users/{user_id}/disable")
    def admin_disable_user(
        user_id: int,
        request: Request,
        session: Session = Depends(db),
    ):
        flag_on = settings.world.presence_authority_enabled
        if flag_on:
            import uuid as _uuid

            from app.presence import lease as _lease

            lock = _lease.serialized(session)
        else:
            lock = contextlib.nullcontext()
        with lock:
            # #399 PR4 A3a: under the flag the serialized transaction (write
            # lock) is taken BEFORE the first DB read, and authentication plus
            # the admin role check run inside it. A stale admin token therefore
            # changes nothing: no disable, no generation rotation, no revoke.
            user = current_user(request, session)
            if user.role not in ("admin", "developer"):
                raise HTTPException(status_code=403, detail="insufficient role")
            target = session.get(User, user_id)
            if target is None:
                raise HTTPException(status_code=404, detail="user not found")
            if target.id == user.id:
                raise HTTPException(status_code=422, detail="cannot disable yourself")
            if flag_on:
                target.session_generation = _uuid.uuid4().hex
                _revoke_disabled_user_leases(session, target)
        target.disabled = True
        # Kill in-flight work of the banned account (§84: disable account)
        from app.db.models import Character, CharacterTask

        player_ids = [
            c.id for c in session.query(Character).filter_by(user_id=target.id).all()
        ]
        if player_ids:
            session.query(CharacterTask).filter(
                CharacterTask.character_id.in_(player_ids),
                CharacterTask.status.in_(["planned", "active"]),
            ).update({"status": "cancelled"}, synchronize_session=False)
        audit(session, user, "disable_account", "user", target.id,
              {"username": target.username, "cancelled_tasks": len(player_ids)})
        session.commit()
        return {"user_id": target.id, "disabled": True}

    @app.post("/admin/users/{user_id}/enable")
    def admin_enable_user(
        user_id: int,
        user: User = Depends(require_role("admin")),
        session: Session = Depends(db),
    ):
        target = session.get(User, user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="user not found")
        target.disabled = False
        audit(session, user, "enable_account", "user", target.id, {})
        session.commit()
        return {"user_id": target.id, "disabled": False}

    @app.get("/admin/audit")
    def admin_audit(
        limit: int = 50,
        user: User = Depends(require_role("moderator")),
        session: Session = Depends(db),
    ):
        from app.db.models import AdminAuditLog

        limit = max(1, min(limit, 500))
        rows = (
            session.query(AdminAuditLog)
            .order_by(AdminAuditLog.id.desc())
            .limit(limit)
            .all()
        )
        return [
            {
                "id": r.id, "admin_user_id": r.admin_user_id, "action": r.action,
                "target_type": r.target_type, "target_id": r.target_id,
                "payload": r.payload, "wall_created_at": r.wall_created_at,
            }
            for r in rows
        ]

    # M5 (R9, §79): WebSocket event stream
    from app.api.ws import register_ws_route

    register_ws_route(app, settings, session_factory)

    # Issue #309: OIDC SSO (Authentik) — local register/login are gone. The
    # provider client secret is resolved HERE, at API construction, with the
    # same fail-closed pattern as get_secret — api.require_secret=true (pinned
    # by production.yaml) raises at boot when the env var is missing;
    # dev/test fall back to an empty secret and the exchange fails at
    # request time. With the API enabled there is no local login to fall
    # back to, so a missing api.oidc block fails closed at boot.
    if settings.api.oidc is None:
        if settings.api.enabled:
            raise RuntimeError(
                "api.oidc is not configured but api.enabled=true: local "
                "register/login no longer exists (issue #309) — configure "
                "api.oidc or set api.enabled=false."
            )
    else:
        from app.api.oidc import register_oidc_routes

        register_oidc_routes(app, settings, get_oidc_client_secret(settings), db)

    # ---------- External Vladivostok (M7, §38-39/106) ----------

    @app.get("/external")
    def get_external(
        user: User = Depends(current_user), session: Session = Depends(db)
    ):
        from app.db.models import ExternalLocation, ExternalService

        locations = (
            session.query(ExternalLocation)
            .filter_by(world_id=state["settings"].world.world_id)
            .order_by(ExternalLocation.id)
            .all()
        )
        services = (
            session.query(ExternalService)
            .filter_by(world_id=state["settings"].world.world_id)
            .order_by(ExternalService.id)
            .all()
        )
        by_loc: dict = {}
        for svc in services:
            by_loc.setdefault(svc.external_location_id, []).append({
                "id": svc.id, "service_type": svc.service_type,
                "item_type": svc.item_type, "price": svc.price,
                "heal_amount": svc.heal_amount,
                "duration_minutes": svc.duration_minutes,
            })
        return [
            {
                "id": loc.id, "name": loc.name, "ext_type": loc.ext_type,
                "description": loc.description, "services": by_loc.get(loc.id, []),
            }
            for loc in locations
        ]

    @app.get("/characters/{cid}/contacts")
    def get_contacts(
        cid: str, user: User = Depends(current_user), session: Session = Depends(db)
    ):
        from app.db.models import ExternalContact

        character = _owned_character(session, user, cid)
        contacts = (
            session.query(ExternalContact)
            .filter_by(world_id=state["settings"].world.world_id, character_id=character.id)
            .order_by(ExternalContact.id)
            .all()
        )
        return [
            {
                "id": c.id, "contact_type": c.contact_type, "name": c.name,
                "external_location_id": c.external_location_id, "note": c.note,
            }
            for c in contacts
        ]

    # M6 (R1, §105): visual routes behind the visual.enabled gate
    from app.api.visual_routes import register_visual_routes

    register_visual_routes(app, settings, session_factory)

    # #472 visual memory PR-3B: observation routes (gated by
    # visual.observations_enabled; registered beside the visual routes).
    from app.api.observation_routes import register_observation_routes

    register_observation_routes(app, settings, session_factory)

    # 020 wave 4 (issue #316): AI character-draft endpoint — PURE (no DB
    # writes), auth-gated, per-process limits. Registered after the
    # app.state.* assignment above (the router copies current_user from it).
    from app.api.creator_routes import register_creator_routes

    register_creator_routes(app, settings, session_factory)

    # #399 PR4 A1: presence actor routes — flag-gated. Registered ONLY when
    # ``world.presence_authority_enabled`` is on; with the flag off the routes
    # are absent (404) so the legacy surface stays byte-equivalent. The router
    # copies current_user/db from app.state (assigned above).
    if settings.world.presence_authority_enabled:
        from app.api.presence_routes import register_presence_routes

        register_presence_routes(app, settings, session_factory)

    # M9 (§77): static web client — served last so API routes win
    from fastapi.responses import FileResponse
    @app.post("/admin/fire/ignite")
    def admin_fire_ignite(
        payload: dict = None, session: Session = Depends(db),
        user: User = Depends(require_role("moderator")),
    ):
        """011 (§72, R6): manual ignition (admin/moderator), audited §86."""
        from app.db.models import WorldClock, WorldObject
        from app.simulation.fire import ignite_object

        world_id = state["settings"].world.world_id
        object_id = (payload or {}).get("object_id")
        if object_id is None:
            raise HTTPException(status_code=422, detail="object_id required")
        obj = session.query(WorldObject).filter_by(
            id=object_id, world_id=world_id).first()
        if obj is None:
            raise HTTPException(status_code=404, detail="object not found")
        clock = session.get(WorldClock, world_id)
        day = clock.game_timestamp // 1440 if clock is not None else 0
        ignite_object(session, world_id, obj, day, state["settings"])
        audit(session, user, "fire_ignite", "world_object", obj.id,
              {"day": day})
        session.commit()
        return {"ok": True, "object_id": obj.id, "day": day}

    @app.get("/fire/active")
    def fire_active(session: Session = Depends(db), user: User = Depends(current_user)):
        """011 (§72, R7): currently burning objects."""
        from app.db.models import WorldClock, WorldEvent, WorldObject

        world_id = state["settings"].world.world_id
        clock = session.query(WorldClock).filter_by(world_id=world_id).first()
        day = clock.game_timestamp // 1440 if clock is not None else 0
        burning = (
            session.query(WorldObject)
            .filter_by(world_id=world_id, burn_state="burning")
            .all()
        )
        out = []
        for obj in burning:
            days = None
            import json as _json

            evs = (
                session.query(WorldEvent)
                .filter_by(world_id=world_id, event_type="OBJECT_BURNING")
                .all()
            )
            for e in evs:
                p = _json.loads(e.payload) if e.payload else {}
                if p.get("object_id") == obj.id:
                    days = day - p.get("day", day)
                    break
            out.append({
                "object_id": obj.id, "location_id": obj.location_id,
                "type": obj.object_type, "days_burning": days,
            })
        return out

    @app.post("/market/offers")
    def market_create_offer(
        request: Request, payload: dict = None, session: Session = Depends(db),
        user: User = Depends(current_user),
    ):
        """012 (§74, R6): list an owned item for sale."""
        from app.market.marketplace import MarketError, list_object

        data = payload or {}
        char = session.query(Character).filter_by(
            user_id=user.id,
            world_id=state["settings"].world.world_id,
        ).first()
        if char is None:
            raise HTTPException(status_code=409, detail="no character")
        try:
            object_id, price = int(data.get("object_id", 0)), int(data.get("price", 0))
        except (TypeError, ValueError):
            raise HTTPException(422, "invalid market offer")
        semantic = {
            "object_id": object_id, "price": price, "idempotency_key": data.get("idempotency_key"),
        }

        def mutate(current):
            try:
                offer = list_object(
                    session, current.world_id, _world_now(session), current, object_id, price,
                )
            except MarketError as exc:
                raise HTTPException(exc.status, exc.code)
            return {"offer_id": offer.id, "status": offer.status}

        return _run_command(request, session, user, char, semantic, 200, mutate)

    @app.get("/market/offers")
    def market_list_offers(
        status: str = "active", session: Session = Depends(db),
        user: User = Depends(current_user),
    ):
        """012 (R6): browse offers.

        #173: additive read-only display fields — item_name and seller_name.
        No schema change, nothing mutated; the existing keys (including
        ``seller``) are untouched, so the payload stays backward-compatible.
        """
        import json as _json

        from app.db.models import Character, MarketOffer, WorldObject

        if status not in ("active", "sold", "cancelled"):
            raise HTTPException(status_code=422, detail="bad status")
        rows = (
            session.query(MarketOffer)
            .filter_by(world_id=state["settings"].world.world_id,
                       status=status)
            .order_by(MarketOffer.id.desc())
            .limit(50)
            .all()
        )
        # #173 read-only joins, batched (two extra SELECTs at most — no N+1).
        obj_ids = {r.object_id for r in rows}
        seller_ids = {r.seller_character_id for r in rows}
        objects = (
            {o.id: o for o in session.query(WorldObject).filter(
                WorldObject.id.in_(list(obj_ids))).all()}
            if obj_ids else {}
        )
        sellers = (
            {c.id: c for c in session.query(Character).filter(
                Character.id.in_(list(seller_ids))).all()}
            if seller_ids else {}
        )

        def _item_name(object_id: int) -> str:
            """#173 display name, resolved read-only: metadata JSON «name»
            (non-empty string, for items minted with one) → object_type (the
            authoritative row identity the inventory screen shows — current
            stock carries metadata={}) → «Неизвестный предмет» (dangling
            offer or nothing usable). Malformed metadata degrades to {} —
            never a 500."""
            obj = objects.get(object_id)
            if obj is None:
                return "Неизвестный предмет"
            try:
                meta = _json.loads(obj.object_metadata or "")
                if not isinstance(meta, dict):
                    meta = {}
            except (ValueError, TypeError):
                meta = {}
            name = meta.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
            if isinstance(obj.object_type, str) and obj.object_type.strip():
                return obj.object_type
            return "Неизвестный предмет"

        def _seller_name(character_id: str):
            ch = sellers.get(character_id)
            if ch is None:
                return None
            return f"{ch.first_name} {ch.last_name}".strip()

        return [
            {"id": o.id, "object_id": o.object_id, "price": o.price,
             "seller": o.seller_character_id, "status": o.status,
             "item_name": _item_name(o.object_id),
             "seller_name": _seller_name(o.seller_character_id)}
            for o in rows
        ]

    @app.post("/market/offers/{offer_id}/buy")
    def market_buy(
        offer_id: int, request: Request, payload: dict = None, session: Session = Depends(db),
        user: User = Depends(current_user),
    ):
        """012 (§74, R2-R3): buy — ledger + ownership, atomic.

        #399 PR4 A2b-2b: under ``world.presence_authority_enabled`` this is an
        authoritative direct-write adapter on the same fence+receipt contract
        as POST /actions (A2a), the A2b-1 command routes and POST /wear
        (A2b-2a). The body carries the caller's live fencing epoch
        (``expected_epoch``) and a stable ``idempotency_key``; without them the
        route rejects instead of buying without a lease. A same-key retry
        replays the recorded outcome instead of buying again. Flag OFF keeps
        the legacy path byte-for-byte (the extra body fields are ignored).
        """
        from app.market.marketplace import MarketError, buy_offer

        data = payload or {}
        char = session.query(Character).filter_by(
            user_id=user.id,
            world_id=state["settings"].world.world_id,
        ).first()
        if char is None:
            raise HTTPException(status_code=409, detail="no character")

        semantic = {"idempotency_key": data.get("idempotency_key")}
        if state["settings"].world.presence_authority_enabled:
            from app.actions import arbiter
            from app.db.models import CharacterPresence, MarketOffer
            from app.presence import lease as _lease

            expected_epoch = data.get("expected_epoch")
            key = _command_key(request, semantic)
            idempotency_key = data.get("idempotency_key") or key
            if expected_epoch is None or idempotency_key is None:
                raise HTTPException(status_code=409, detail="authority_required")
            try:
                expected_epoch = int(expected_epoch)
            except (TypeError, ValueError):
                raise HTTPException(
                    status_code=422, detail="bad_expected_epoch")
            # Capture the scalars the locked work needs while the read
            # transaction is still live; the request session must be fresh
            # (no active transaction) to take the write lock, so it is rolled
            # back and reused for the serialized transaction.
            user_id = user.id
            char_id = char.id
            world_id = state["settings"].world.world_id
            session.rollback()
            # Fence check, receipt read, buy mutation and receipt write share
            # ONE ``serialized`` transaction on the request session; exactly
            # one commit follows the block. The write lock held for the whole
            # block is the concurrency guarantee: no other writer can record a
            # receipt between our read and write.
            result = None
            with _lease.serialized(session):
                live_user = session.get(User, user_id)
                if live_user is None:
                    raise HTTPException(status_code=401, detail="user not found")
                if live_user.disabled:
                    raise HTTPException(status_code=403, detail="account disabled")
                session_generation = live_user.session_generation
                locked_char = session.get(Character, char_id)
                if locked_char is None:
                    raise HTTPException(status_code=409, detail="no character")
                # Fence: the caller's epoch must match the LIVE lease epoch.
                presence_row = session.get(CharacterPresence, char_id)
                if presence_row is None or \
                        int(presence_row.epoch) != expected_epoch:
                    raise _lease.PresenceError(
                        _lease.PRESENCE_STALE, 409, "authority epoch mismatch"
                    )
                authority_now = arbiter.utc_now(None)
                # The receipt is keyed on the STABLE command intent (route,
                # character, offer), never on the purchased state: a retry
                # with the same key replays the recorded outcome instead of
                # buying a second time.
                receipt_payload = {
                    "route": "market_buy",
                    "character_id": locked_char.id,
                    "offer_id": offer_id,
                }
                try:
                    receipt = _lease.get_receipt(
                        session,
                        character_id=locked_char.id,
                        owner_id=user_id,
                        session_generation=session_generation,
                        authority_epoch=expected_epoch,
                        idempotency_key=idempotency_key,
                        now_utc=authority_now,
                    )
                except _lease.PresenceError as exc:
                    raise HTTPException(status_code=exc.status, detail=exc.code)
                scope, common = _locked_receipt(
                    request, session, locked_char, user_id, key, semantic,
                )
                if common is not None:
                    return JSONResponse(status_code=common[0], content=common[1])
                if receipt is not None:
                    if _lease._payload_hash(receipt_payload) != receipt["payload_hash"]:
                        raise HTTPException(
                            status_code=409, detail=_lease.COMMAND_CONFLICT
                        )
                    outcome = receipt.get("outcome", {})
                    replayed_id = outcome.get("offer_id")
                    replayed = (
                        session.get(MarketOffer, replayed_id)
                        if replayed_id is not None else None
                    )
                    if replayed is None:
                        raise HTTPException(
                            status_code=409, detail="command_rejected"
                        )
                    result = {
                        "offer_id": replayed.id,
                        "status": replayed.status,
                    }
                else:
                    try:
                        offer = buy_offer(
                            session, world_id, _world_now(session),
                            locked_char, offer_id,
                        )
                    except MarketError as exc:
                        raise HTTPException(
                            status_code=exc.status, detail=exc.code)
                    try:
                        _lease.put_receipt(
                            session,
                            character_id=locked_char.id,
                            owner_id=user_id,
                            session_generation=session_generation,
                            authority_epoch=expected_epoch,
                            idempotency_key=idempotency_key,
                            payload=receipt_payload,
                            outcome={
                                "offer_id": offer.id,
                                "object_id": offer.object_id,
                                "balance_delta": -offer.price,
                            },
                            now_utc=authority_now,
                        )
                    except _lease.PresenceError as exc:
                        raise HTTPException(status_code=exc.status, detail=exc.code)
                    result = {"offer_id": offer.id, "status": offer.status}
                _record_locked(request, session, scope, 200, result)
            session.commit()
            return result

        def mutate(current):
            try:
                offer = buy_offer(session, current.world_id, _world_now(session), current, offer_id)
            except MarketError as exc:
                raise HTTPException(exc.status, exc.code)
            return {"offer_id": offer.id, "status": offer.status}

        return _run_command(request, session, user, char, semantic, 200, mutate)

    @app.post("/market/offers/{offer_id}/cancel")
    def market_cancel(
        offer_id: int, request: Request, payload: dict = None, session: Session = Depends(db),
        user: User = Depends(current_user),
    ):
        """012 (AE3): cancel — seller only."""
        from app.market.marketplace import MarketError, cancel_offer

        char = session.query(Character).filter_by(
            user_id=user.id,
            world_id=state["settings"].world.world_id,
        ).first()
        if char is None:
            raise HTTPException(status_code=409, detail="no character")
        def mutate(current):
            try:
                cancel_offer(session, current.world_id, _world_now(session), current, offer_id)
            except MarketError as exc:
                raise HTTPException(exc.status, exc.code)
            return {"ok": True}

        semantic = {"idempotency_key": (payload or {}).get("idempotency_key")}
        return _run_command(request, session, user, char, semantic, 200, mutate)

    @app.post("/build")
    def build_construct(
        request: Request, payload: dict = None, session: Session = Depends(db),
        user: User = Depends(current_user),
    ):
        """012 (§75, R4): enqueue a CONSTRUCT task for the character."""
        from app.actions import arbiter
        from app.db.models import CharacterPresence, CharacterTask
        from app.presence import lease as _lease

        data = payload or {}
        char = session.query(Character).filter_by(
            user_id=user.id,
            world_id=state["settings"].world.world_id,
        ).first()
        if char is None:
            raise HTTPException(status_code=409, detail="no character")
        object_type = data.get("object_type", "")
        if object_type not in state["settings"].construction.costs:
            raise HTTPException(status_code=422, detail="unknown blueprint")
        costs = state["settings"].construction.costs[object_type]
        days = int(costs.get("days", 2))
        now = _world_now(session)
        import json as _json

        # #399 PR4 A2b-1b: under the flag ON a plan write must carry the
        # caller's live fencing epoch (``expected_epoch``, uniform with
        # /actions, /scene/act and /travel/plan; PR3's ``authority_epoch``
        # is kept as a backwards-compatible alias) and a stable
        # ``idempotency_key``; without them the route rejects instead of
        # writing an unstamped task. The command is idempotent by
        # ``idempotency_key``: a stored outcome replays the recorded task, a
        # different payload conflicts, and a fresh command records its
        # outcome after creation. Flag OFF is the legacy path untouched.
        authority_on = arbiter.flag_enabled(state["settings"])
        expected_epoch = data.get("expected_epoch", data.get("authority_epoch"))
        semantic = {"object_type": object_type, "idempotency_key": data.get("idempotency_key")}
        key = _command_key(request, semantic)
        idempotency_key = data.get("idempotency_key") or key
        # The route's single CharacterTask constructor (the writer inventory
        # pins exactly one per writer). Under the flag the in-memory row is
        # persisted only inside the serialized transaction below, so the
        # INSERT, receipt write and stamp still commit together.
        task = CharacterTask(
            character_id=char.id, priority=5, task_type="CONSTRUCT",
            target_id=None, status="planned", source="player",
            parameters=_json.dumps({
                "object_type": object_type,
                "required_items": costs.get("required_items", {}),
            }),
            created_at=now, started_at=None,
            ends_at=now + days * 1440,
        )
        if not authority_on:
            def mutate(current):
                active_task = session.query(CharacterTask).filter_by(
                    character_id=current.id, status="active",
                ).first()
                if active_task is not None:
                    raise HTTPException(409, "character already has an active task")
                task.created_at = _world_now(session)
                task.ends_at = task.created_at + days * 1440
                session.add(task)
                session.flush()
                return {"task_id": task.id, "object_type": object_type, "ends_at": task.ends_at}

            return _run_command(request, session, user, char, semantic, 200, mutate)

        if expected_epoch is None or idempotency_key is None:
            raise HTTPException(status_code=409, detail="authority_required")
        # Capture the scalars the locked work needs while the read
        # transaction is still live: the request session must be fresh (no
        # active transaction) to take the write lock, so it is reused for the
        # serialized transaction instead of checking out a second session.
        user_id = user.id
        char_id = char.id
        session.rollback()
        # Validation, receipt read, task creation, receipt write and the
        # authority stamp share ONE ``serialized`` transaction on the request
        # session. The authority clock is sampled under the write lock so a
        # request that waited behind a writer validates against the current
        # time, not a stale one — a lease that expired while waiting leaves
        # no task, receipt or stamp. Exactly one commit follows the block.
        # The write lock (``BEGIN IMMEDIATE``) held for the whole block is
        # the concurrency guarantee: no other writer can record a receipt
        # between our read and write.
        result = None
        with _lease.serialized(session):
            live_user = session.get(User, user_id)
            if live_user is None:
                raise HTTPException(status_code=401, detail="user not found")
            if live_user.disabled:
                raise HTTPException(status_code=403, detail="account disabled")
            session_generation = live_user.session_generation
            locked_char = session.get(Character, char_id)
            if locked_char is None:
                raise HTTPException(status_code=409, detail="no character")
            # Fence: the caller's epoch must match the LIVE lease epoch.
            presence_row = session.get(CharacterPresence, char_id)
            if presence_row is None or \
                    int(presence_row.epoch) != int(expected_epoch):
                raise _lease.PresenceError(
                    _lease.PRESENCE_STALE, 409, "authority epoch mismatch"
                )
            receipt_payload = {
                "route": "build",
                "character_id": locked_char.id,
                "object_type": object_type,
            }
            authority_now = arbiter.utc_now(None)
            try:
                receipt = _lease.get_receipt(
                    session,
                    character_id=locked_char.id,
                    owner_id=user_id,
                    session_generation=session_generation,
                    authority_epoch=expected_epoch,
                    idempotency_key=idempotency_key,
                    now_utc=authority_now,
                )
            except _lease.PresenceError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.code)
            scope, common = _locked_receipt(request, session, locked_char, user_id, key, semantic)
            if common is not None:
                return JSONResponse(status_code=common[0], content=common[1])
            if receipt is not None:
                if _lease._payload_hash(receipt_payload) != receipt["payload_hash"]:
                    raise HTTPException(
                        status_code=409, detail=_lease.COMMAND_CONFLICT
                    )
                replayed_id = receipt.get("outcome", {}).get("task_id")
                replayed = (
                    session.get(CharacterTask, replayed_id)
                    if replayed_id is not None else None
                )
                if replayed is None:
                    # A recorded rejection (e.g. an active build exists).
                    raise HTTPException(
                        status_code=409, detail="command_rejected"
                    )
                result = {
                    "task_id": replayed.id, "object_type": object_type,
                    "ends_at": replayed.ends_at,
                }
            else:
                # Wave-5 #405: same BUSY arbitration as /actions, checked
                # under the write lock so no task can become active between
                # the read and the INSERT; a recorded receipt above still
                # replays first.
                active_task = session.query(CharacterTask).filter_by(
                    character_id=locked_char.id, status="active"
                ).first()
                if active_task is not None:
                    raise HTTPException(
                        status_code=409,
                        detail="character already has an active task",
                    )
                task.created_at = _world_now(session)
                task.ends_at = task.created_at + days * 1440
                session.add(task)
                session.flush()
                try:
                    written = _lease.put_receipt(
                        session,
                        character_id=locked_char.id,
                        owner_id=user_id,
                        session_generation=session_generation,
                        authority_epoch=expected_epoch,
                        idempotency_key=idempotency_key,
                        payload=receipt_payload,
                        outcome={"task_id": task.id},
                        now_utc=authority_now,
                    )
                except _lease.PresenceError as exc:
                    raise HTTPException(
                        status_code=exc.status, detail=exc.code
                    )
                if written.get("replayed"):
                    # Defensive only: the write lock above rules out a live
                    # race, so this can only fire for a receipt pre-recorded
                    # by an earlier request with the same key. Drop our task
                    # and replay the recorded task.
                    session.rollback()
                    replayed_id = written.get("outcome", {}).get("task_id")
                    replayed = (
                        session.get(CharacterTask, replayed_id)
                        if replayed_id is not None else None
                    )
                    if replayed is None:
                        raise HTTPException(
                            status_code=409, detail="command_rejected"
                        )
                    return {
                        "task_id": replayed.id, "object_type": object_type,
                        "ends_at": replayed.ends_at,
                    }
                else:
                    arbiter.stamp_authority(
                        session, task,
                        character_id=locked_char.id,
                        authority_epoch=expected_epoch,
                        source="player",
                        now_utc=authority_now,
                    )
                    result = {
                        "task_id": task.id, "object_type": object_type,
                        "ends_at": task.ends_at,
                    }
            _record_locked(request, session, scope, 200, result)
        session.commit()
        return result

    @app.post("/interactions/romantic")
    def romantic_request_route(
        payload: dict = None, session: Session = Depends(db),
        user: User = Depends(current_user),
    ):
        """018 (§31): explicit romance request; deterministic NPC decision."""
        from app.social.consent import ConsentError, request_romantic

        data = payload or {}
        char = session.query(Character).filter_by(
            user_id=user.id,
            world_id=state["settings"].world.world_id,
        ).first()
        if char is None:
            raise HTTPException(status_code=409, detail="no character")
        npc = session.query(Character).filter_by(
            id=str(data.get("npc_id", "")),
            world_id=state["settings"].world.world_id,
        ).first()
        if npc is None:
            raise HTTPException(status_code=404, detail="npc_not_found")
        try:
            permission = request_romantic(
                session, state["settings"].world.world_id,
                _world_now(session), char, npc, state["settings"],
            )
        except ConsentError as exc:
            session.rollback()
            raise HTTPException(status_code=exc.status, detail=exc.code)
        session.commit()
        return {"npc_id": npc.id, "permission": permission}

    @app.get("/interactions/permissions")
    def permissions_route(
        session: Session = Depends(db),
        user: User = Depends(current_user),
    ):
        """018 (R3): consent rows where the player is actor or target."""
        from app.social.consent import list_permissions

        char = session.query(Character).filter_by(
            user_id=user.id,
            world_id=state["settings"].world.world_id,
        ).first()
        if char is None:
            raise HTTPException(status_code=409, detail="no character")
        rows = list_permissions(
            session, state["settings"].world.world_id, char.id)
        return {"permissions": rows}

    @app.post("/interactions/resident-contact")
    def resident_contact_preference_route(
        request: Request, payload: dict = None, session: Session = Depends(db),
        user: User = Depends(current_user),
    ):
        """#532 D6: the player explicitly grants/declines resident-
        initiated contact from one resident (separate from romance).
        Fenced by the existing command receipt contract."""
        from app.social.consent import (
            CATEGORY_RESIDENT_CONTACT,
            ConsentError,
            set_resident_contact_preference,
        )

        data = payload or {}
        char = session.query(Character).filter_by(
            user_id=user.id,
            world_id=state["settings"].world.world_id,
        ).first()
        if char is None:
            raise HTTPException(status_code=409, detail="no character")
        npc_id = str(data.get("npc_id", ""))
        permission = str(data.get("permission", ""))
        semantic = {
            "npc_id": npc_id, "permission": permission,
            "idempotency_key": data.get("idempotency_key"),
        }

        def mutate(current):
            npc = session.query(Character).filter_by(
                id=npc_id, world_id=current.world_id).first()
            if npc is None:
                raise HTTPException(status_code=404, detail="npc_not_found")
            try:
                result_permission = set_resident_contact_preference(
                    session, current.world_id, _world_now(session),
                    current, npc, permission)
            except ConsentError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.code)
            return {
                "npc_id": npc.id, "permission": result_permission,
                "category": CATEGORY_RESIDENT_CONTACT,
            }

        return _run_command(request, session, user, char, semantic, 200, mutate)

    @app.post("/wear")
    def wear_route(
        request: Request, payload: dict = None, session: Session = Depends(db),
        user: User = Depends(current_user),
    ):
        """018 (§28): toggle worn on own wearable item.

        #399 PR4 A2b-2a: under ``world.presence_authority_enabled`` this is an
        authoritative direct-write adapter on the same fence+receipt contract
        as POST /actions (A2a) and the A2b-1 command routes. The body carries
        the caller's live fencing epoch (``expected_epoch``) and a stable
        ``idempotency_key``; without them the route rejects instead of
        toggling without a lease. A same-key retry replays the recorded
        outcome instead of toggling the item back. Flag OFF keeps the legacy
        path byte-for-byte (the extra body fields are ignored).
        """
        from app.social.clothing import SLOT_MAP, WearError, toggle_wear

        data = payload or {}
        char = session.query(Character).filter_by(
            user_id=user.id,
            world_id=state["settings"].world.world_id,
        ).first()
        if char is None:
            raise HTTPException(status_code=409, detail="no character")
        try:
            object_id = int(data.get("object_id", 0))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="bad_object_id")

        semantic = {"object_id": object_id, "idempotency_key": data.get("idempotency_key")}
        if state["settings"].world.presence_authority_enabled:
            from app.actions import arbiter
            from app.db.models import CharacterPresence, WorldObject
            from app.presence import lease as _lease

            expected_epoch = data.get("expected_epoch")
            key = _command_key(request, semantic)
            idempotency_key = data.get("idempotency_key") or key
            if expected_epoch is None or idempotency_key is None:
                raise HTTPException(status_code=409, detail="authority_required")
            try:
                expected_epoch = int(expected_epoch)
            except (TypeError, ValueError):
                raise HTTPException(
                    status_code=422, detail="bad_expected_epoch")
            # Capture the scalars the locked work needs while the read
            # transaction is still live; the request session must be fresh
            # (no active transaction) to take the write lock, so it is rolled
            # back and reused for the serialized transaction.
            user_id = user.id
            char_id = char.id
            world_id = state["settings"].world.world_id
            session.rollback()
            # Fence check, receipt read, wear mutation and receipt write share
            # ONE ``serialized`` transaction on the request session; exactly
            # one commit follows the block. The write lock held for the whole
            # block is the concurrency guarantee: no other writer can record a
            # receipt between our read and write.
            result = None
            with _lease.serialized(session):
                live_user = session.get(User, user_id)
                if live_user is None:
                    raise HTTPException(status_code=401, detail="user not found")
                if live_user.disabled:
                    raise HTTPException(status_code=403, detail="account disabled")
                session_generation = live_user.session_generation
                locked_char = session.get(Character, char_id)
                if locked_char is None:
                    raise HTTPException(status_code=409, detail="no character")
                # Fence: the caller's epoch must match the LIVE lease epoch.
                presence_row = session.get(CharacterPresence, char_id)
                if presence_row is None or \
                        int(presence_row.epoch) != expected_epoch:
                    raise _lease.PresenceError(
                        _lease.PRESENCE_STALE, 409, "authority epoch mismatch"
                    )
                authority_now = arbiter.utc_now(None)
                # The receipt is keyed on the STABLE command intent (route,
                # character, item), never on the toggled state: a retry with
                # the same key replays the recorded outcome instead of
                # toggling the item back.
                receipt_payload = {
                    "route": "wear",
                    "character_id": locked_char.id,
                    "object_id": object_id,
                }
                try:
                    receipt = _lease.get_receipt(
                        session,
                        character_id=locked_char.id,
                        owner_id=user_id,
                        session_generation=session_generation,
                        authority_epoch=expected_epoch,
                        idempotency_key=idempotency_key,
                        now_utc=authority_now,
                    )
                except _lease.PresenceError as exc:
                    raise HTTPException(status_code=exc.status, detail=exc.code)
                scope, common = _locked_receipt(
                    request, session, locked_char, user_id, key, semantic,
                )
                if common is not None:
                    return JSONResponse(status_code=common[0], content=common[1])
                if receipt is not None:
                    if _lease._payload_hash(receipt_payload) != receipt["payload_hash"]:
                        raise HTTPException(
                            status_code=409, detail=_lease.COMMAND_CONFLICT
                        )
                    outcome = receipt.get("outcome", {})
                    if "wear" not in outcome:
                        # A recorded rejection (e.g. the item was not
                        # wearable) has no toggled state to replay.
                        raise HTTPException(
                            status_code=409, detail="command_rejected"
                        )
                    replayed_obj = session.get(WorldObject, outcome["wear"])
                    result = {
                        "object_id": outcome["wear"],
                        "slot": (
                            SLOT_MAP.get(replayed_obj.object_type)
                            if replayed_obj is not None else None
                        ),
                        "worn": bool(outcome.get("worn")),
                    }
                else:
                    try:
                        result = toggle_wear(
                            session, world_id, locked_char.id, object_id)
                    except WearError as exc:
                        raise HTTPException(
                            status_code=exc.status, detail=exc.code)
                    try:
                        _lease.put_receipt(
                            session,
                            character_id=locked_char.id,
                            owner_id=user_id,
                            session_generation=session_generation,
                            authority_epoch=expected_epoch,
                            idempotency_key=idempotency_key,
                            payload=receipt_payload,
                            outcome={
                                "wear": object_id,
                                "worn": bool(result["worn"]),
                            },
                            now_utc=authority_now,
                        )
                    except _lease.PresenceError as exc:
                        raise HTTPException(status_code=exc.status, detail=exc.code)
                _record_locked(request, session, scope, 200, result)
            session.commit()
            return result

        def mutate(current):
            try:
                return toggle_wear(session, current.world_id, current.id, object_id)
            except WearError as exc:
                raise HTTPException(exc.status, exc.code)

        return _run_command(request, session, user, char, semantic, 200, mutate)

    # ---------- #482 PR-7a: paper diary (read model) ----------

    @app.get("/characters/{cid}/diary")
    def get_character_diary(
        cid: str, kind: str | None = None, cursor: int | None = None,
        limit: int = 30, user: User = Depends(current_user),
        session: Session = Depends(db),
    ):
        """#482 PR-7a: owner-scoped paper diary feed.

        Newest-first by diary entry id (cursor is exclusive id < cursor desc;
        stable across equal timestamps and newer inserts). ``limit`` default
        30, range 1..100; ``kind`` is validated against the closed diary kind
        set. Title/body are rendered server-side from the authoritative
        source rows (tasks deterministic labels, events via one batched
        render_event_texts call, observations deterministic labels); a
        missing/malformed source row skips that entry — nothing is invented.
        No detail/read-state endpoints exist."""
        from app.db.models import (
            DIARY_EVENT_KINDS,
            DIARY_KINDS,
            CharacterTask,
            DiaryEntry,
            VisualObservation,
            WorldEvent,
        )
        from app.events.labels import TASK_TYPE
        from app.events.labels import label as code_label
        from app.events.texts import render_event_texts

        character = _owned_character(session, user, cid)
        if limit < 1 or limit > 100:
            raise HTTPException(
                status_code=422, detail="limit must be between 1 and 100")
        kind_filter = kind.strip() if isinstance(kind, str) else kind
        if kind_filter:
            if kind_filter not in DIARY_KINDS:
                raise HTTPException(status_code=422, detail="invalid kind")
        else:
            kind_filter = None

        query = session.query(DiaryEntry).filter_by(
            world_id=character.world_id, character_id=cid)
        if kind_filter is not None:
            query = query.filter(DiaryEntry.kind == kind_filter)
        if cursor is not None:
            query = query.filter(DiaryEntry.id < cursor)
        rows = query.order_by(DiaryEntry.id.desc()).limit(limit + 1).all()
        has_more = len(rows) > limit
        page = rows[:limit]
        next_cursor = page[-1].id if has_more and page else None

        task_ids = {e.source_id for e in page if e.source_type == "task"}
        event_ids = {e.source_id for e in page if e.source_type == "event"}
        obs_ids = {e.source_id for e in page
                   if e.source_type == "observation"}
        tasks = {}
        if task_ids:
            tasks = {
                t.id: t for t in session.query(CharacterTask)
                .filter(CharacterTask.id.in_(task_ids)).all()
            }
        events = []
        if event_ids:
            events = (
                session.query(WorldEvent)
                .filter(WorldEvent.id.in_(event_ids)).all()
            )
        event_map = {ev.id: ev for ev in events}
        texts = render_event_texts(session, events) if events else {}
        observations = {}
        if obs_ids:
            observations = {
                o.id: o for o in session.query(VisualObservation)
                .filter(VisualObservation.id.in_(obs_ids)).all()
            }

        titles = {
            "task_completed": "Дело выполнено",
            "task_failed": "Дело не удалось",
            "creature_interacted": "Знакомство с Эксилой",
            "relationship_formed": "Новые отношения",
            "character_moved": "Перемещение",
            "observation_saved": "Снимок сохранён",
        }
        target_labels = {
            "world_object": "объект", "character": "персонаж",
            "location": "место", "region": "район",
        }
        items = []
        for entry in page:
            title = titles.get(entry.kind)
            if title is None:
                continue
            body = None
            if entry.source_type == "task":
                if entry.kind not in ("task_completed", "task_failed"):
                    continue
                task = tasks.get(entry.source_id)
                if task is None or task.character_id != cid:
                    continue
                if (entry.kind == "task_completed"
                        and task.status != "completed"):
                    continue
                if entry.kind == "task_failed" and task.status != "failed":
                    continue
                label_text = code_label(TASK_TYPE, task.task_type)
                if not isinstance(label_text, str) or not label_text:
                    continue
                if entry.kind == "task_completed":
                    body = f"Дело «{label_text}» выполнено."
                else:
                    body = f"Дело «{label_text}» не выполнено."
            elif entry.source_type == "event":
                event = event_map.get(entry.source_id)
                if event is None or event.world_id != entry.world_id:
                    continue
                if DIARY_EVENT_KINDS.get(event.event_type) != entry.kind:
                    continue
                text = texts.get(event.id)
                if not isinstance(text, str) or not text.strip():
                    continue
                body = text
            elif entry.source_type == "observation":
                if entry.kind != "observation_saved":
                    continue
                obs = observations.get(entry.source_id)
                if (obs is None or obs.world_id != entry.world_id
                        or obs.observer_character_id != cid):
                    continue
                target_label = target_labels.get(obs.target_kind)
                if target_label is None:
                    continue
                body = f"Сохранён снимок: {target_label}."
            else:
                continue
            items.append({
                "id": entry.id, "kind": entry.kind,
                "game_timestamp": entry.game_timestamp,
                "title": title, "body": body,
            })
        # #478 PR-7b: additive capability marker — the client claims due
        # reminders on entry only when the server advertises the feature.
        return {"items": items, "next_cursor": next_cursor, "reminders_enabled": True}

    # ---------- #478 PR-7b: local chat (private location channel) ----------

    class LocalChatIn(BaseModel):
        body: str | None = None

    def _local_chat_location(session: Session, loc_id: int):
        from app.db.models import Location

        wid = state["settings"].world.world_id
        loc = session.get(Location, loc_id)
        if loc is None or loc.world_id != wid:
            raise HTTPException(status_code=404, detail="location not found")
        return loc

    @app.get("/locations/{loc_id}/chat")
    def get_local_chat(
        loc_id: int, cursor: int | None = None, limit: int = 50,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        """#478 PR-7b: local chat read — private channel (never a world event,
        never WS). Caller must be a living session-owned character standing AT
        the location (co-location enforced server-side, 403 otherwise; a
        foreign-world location is 404). Initial page: newest ``limit`` (default
        50) chronological; ``cursor``: ``id > cursor`` ascending, limit 1..100
        (422 invalid)."""
        from app.db.models import Character, ChatMessage

        character = _owned_character_by_user(session, user)
        _local_chat_location(session, loc_id)
        if character.location_id != loc_id:
            raise HTTPException(status_code=403, detail="not at location")
        if limit < 1 or limit > 100:
            raise HTTPException(
                status_code=422, detail="limit must be between 1 and 100")
        cursor_value = cursor
        if cursor_value is not None and (isinstance(cursor_value, bool) or cursor_value < 0):
            raise HTTPException(status_code=422, detail="invalid cursor")
        base = session.query(ChatMessage).filter_by(
            world_id=character.world_id, location_id=loc_id)
        if cursor_value is None:
            rows = (
                base.order_by(ChatMessage.id.desc()).limit(limit).all()
            )
            rows.reverse()
        else:
            rows = (
                base.filter(ChatMessage.id > cursor_value)
                .order_by(ChatMessage.id).limit(limit).all()
            )
        sender_ids = {m.sender_character_id for m in rows}
        names = {}
        if sender_ids:
            names = {
                c.id: f"{c.first_name} {c.last_name}".strip()
                for c in session.query(Character).filter(Character.id.in_(sender_ids)).all()
            }
        next_cursor = rows[-1].id if rows else cursor_value
        return {
            "messages": [
                {
                    "id": m.id,
                    "sender_character_id": m.sender_character_id,
                    "sender_name": names.get(m.sender_character_id, m.sender_character_id),
                    "body": m.body,
                    "game_timestamp": m.game_timestamp,
                }
                for m in rows
            ],
            "next_cursor": next_cursor,
        }

    @app.post("/locations/{loc_id}/chat", status_code=201)
    def post_local_chat(
        loc_id: int, body: LocalChatIn, request: Request,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        """#478 PR-7b: local chat write. Sender is ALWAYS the session character
        (any sender/location fields in the body are ignored); body is trimmed
        1..2000 chars (422 empty/over). Receipt-wrapped via _run_command
        (Idempotency-Key) — co-location is rechecked INSIDE the mutation and
        the receipt returns the message id only. No world event / WS."""
        from app.db.models import ChatMessage

        character = _owned_character_by_user(session, user)
        text = (body.body or "").strip()
        if not text or len(text) > 2000:
            raise HTTPException(
                status_code=422, detail="body must be 1..2000 characters")
        semantic = {"body": text}

        def mutate(current):
            _local_chat_location(session, loc_id)
            if not current.alive or current.location_id != loc_id:
                raise HTTPException(status_code=403, detail="not at location")
            msg = ChatMessage(
                world_id=current.world_id,
                location_id=loc_id,
                sender_character_id=current.id,
                body=text,
                game_timestamp=_world_now(session),
            )
            session.add(msg)
            session.flush()
            return {"message_id": msg.id}

        return _run_command(request, session, user, character, semantic, 201, mutate)

    # ---------- #478 PR-7b: reminders (player-written, client-claimed) ----------

    class ReminderIn(BaseModel):
        text: str | None = None
        due_game_ts: int | None = None
        idempotency_key: str | None = None

    class ReminderDueIn(BaseModel):
        idempotency_key: str | None = None

    @app.post("/characters/{cid}/reminders", status_code=201)
    def create_reminder(
        cid: str, body: ReminderIn, request: Request,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        """#478 PR-7b: create a reminder for an owned character. text trimmed
        1..2000, due_game_ts integer >= 0. Receipt-wrapped via _run_command:
        the optional Idempotency-Key header (or legacy body idempotency_key)
        makes a retry return the SAME reminder id with ONE row; a same-key
        different-intent retry is COMMAND_CONFLICT (409)."""
        from app.db.models import Reminder

        character = _owned_character(session, user, cid)
        text = (body.text or "").strip()
        if not text or len(text) > 2000:
            raise HTTPException(
                status_code=422, detail="text must be 1..2000 characters")
        due = body.due_game_ts
        if isinstance(due, bool) or not isinstance(due, int) or due < 0:
            raise HTTPException(
                status_code=422, detail="due_game_ts must be an integer >= 0")
        semantic = {
            "text": text, "due_game_ts": due,
            "idempotency_key": body.idempotency_key,
        }

        def mutate(current):
            row = Reminder(
                world_id=current.world_id, character_id=current.id,
                text=text, due_game_ts=due,
            )
            session.add(row)
            session.flush()
            return {
                "reminder_id": row.id, "text": row.text,
                "due_game_ts": row.due_game_ts, "delivered_at": None,
            }

        return _run_command(request, session, user, character, semantic, 201, mutate)

    @app.get("/characters/{cid}/reminders")
    def list_reminders(
        cid: str, user: User = Depends(current_user), session: Session = Depends(db),
    ):
        """#478 PR-7b: owner-scoped list — pending (due order) + up to 20 recent
        delivered rows."""
        from app.db.models import Reminder

        character = _owned_character(session, user, cid)
        pending = (
            session.query(Reminder)
            .filter_by(world_id=character.world_id, character_id=cid)
            .filter(Reminder.delivered_at.is_(None))
            .order_by(Reminder.due_game_ts, Reminder.id).all()
        )
        delivered = (
            session.query(Reminder)
            .filter_by(world_id=character.world_id, character_id=cid)
            .filter(Reminder.delivered_at.is_not(None))
            .order_by(Reminder.delivered_at.desc(), Reminder.id.desc())
            .limit(20).all()
        )

        def dto(row):
            return {
                "id": row.id, "text": row.text,
                "due_game_ts": row.due_game_ts,
                "delivered_at": row.delivered_at,
            }

        return {
            "pending": [dto(r) for r in pending],
            "delivered": [dto(r) for r in delivered],
        }

    @app.delete("/characters/{cid}/reminders/{rid}")
    def delete_reminder(
        cid: str, rid: int,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        """#478 PR-7b: delete a PENDING reminder only; a delivered reminder is
        409 (immutable after claim — documented decision), missing/wrong-world
        404. Serialized in the writer transaction with a conditional DELETE
        WHERE delivered_at IS NULL: a concurrent claim/delete race has exactly
        one winner (delete 200 + claim empty, or claim 200 + delete 409)."""
        from sqlalchemy import delete as sa_delete

        from app.db.models import Reminder

        if session.in_transaction():
            session.rollback()
        with command_receipts.writer_txn(session):
            character = _owned_character(session, user, cid)
            row = (
                session.query(Reminder)
                .filter_by(world_id=character.world_id, character_id=cid, id=rid)
                .first()
            )
            if row is None:
                raise HTTPException(status_code=404, detail="reminder not found")
            if row.delivered_at is not None:
                raise HTTPException(status_code=409, detail="reminder already delivered")
            result = session.execute(
                sa_delete(Reminder).where(
                    Reminder.world_id == character.world_id,
                    Reminder.character_id == cid,
                    Reminder.id == rid,
                    Reminder.delivered_at.is_(None),
                )
            )
            if int(result.rowcount or 0) == 0:
                raise HTTPException(
                    status_code=409, detail="reminder already delivered")
            session.commit()
        return {"deleted": True}

    @app.post("/characters/{cid}/reminders/due")
    def claim_due_reminders(
        cid: str, request: Request, body: ReminderDueIn | None = None,
        user: User = Depends(current_user), session: Session = Depends(db),
    ):
        """#478 PR-7b: atomic claim of all undelivered reminders with
        due_game_ts <= current game timestamp (equality counts due). Runs in
        the serialized writer transaction of the command receipt
        (Idempotency-Key REQUIRED — 422 when absent): concurrent claims are
        serialized (the second claim sees the delivered rows and returns an
        empty/next set), a same-key replay returns the SAME claimed set with
        no double claim. Game time only: admin pause freezes game timestamp so
        nothing becomes due; no /world mutation, no diary projection, no ticker
        changes, no wall-clock."""
        character = _owned_character(session, user, cid)
        payload = body.model_dump() if body is not None else {}
        key = _command_key(request, payload)
        if key is None:
            raise HTTPException(
                status_code=422, detail="idempotency_key_required")

        def mutate(current):
            from app.db.models import Reminder

            now = _world_now(session)
            rows = (
                session.query(Reminder)
                .filter(
                    Reminder.world_id == current.world_id,
                    Reminder.character_id == current.id,
                    Reminder.delivered_at.is_(None),
                    Reminder.due_game_ts <= now,
                )
                .order_by(Reminder.due_game_ts, Reminder.id).all()
            )
            claimed = []
            for row in rows:
                row.delivered_at = now
                claimed.append({
                    "id": row.id, "text": row.text,
                    "due_game_ts": row.due_game_ts,
                })
            session.flush()
            return {"claimed": claimed, "game_timestamp": now}

        return _run_command(request, session, user, character, payload, 200, mutate)

    @app.post("/messages")
    def send_message_route(
        request: Request, payload: dict = None, session: Session = Depends(db),
        user: User = Depends(current_user),
    ):
        """013 (R5): letter to a contact; NPC auto-replies deterministically."""
        from app.social.messages import MessageError, send_message

        data = payload or {}
        char = session.query(Character).filter_by(
            user_id=user.id,
            world_id=state["settings"].world.world_id,
        ).first()
        if char is None:
            raise HTTPException(status_code=409, detail="no character")
        recipient, message = str(data.get("to_character_id", "")), str(data.get("body", ""))
        semantic = {
            "to_character_id": recipient, "body": message,
            "idempotency_key": data.get("idempotency_key"),
        }

        def mutate(current):
            try:
                msg = send_message(
                    session, current.world_id, _world_now(session), current, recipient, message,
                )
            except MessageError as exc:
                raise HTTPException(exc.status, exc.code)
            return {"message_id": msg.id, "status": "sent"}

        return _run_command(request, session, user, char, semantic, 200, mutate)

    @app.get("/messages")
    def inbox_route(
        mark_read: bool = False, session: Session = Depends(db),
        user: User = Depends(current_user),
    ):
        """013 (R5): incoming letters. #482 PR-7a additive fields:
        unread_count (authoritative count of ALL unread incoming messages,
        not only the newest-100 window) and per-message is_auto_reply
        provenance (False=player-authored, True=deterministic auto-reply,
        None=historical/unknown). The legacy ``?mark_read=true`` query is
        DEPRECATED and kept compatible; new clients use
        POST /messages/mark-read."""
        from app.social.messages import inbox as _inbox
        from app.social.messages import mark_read as _mr
        from app.social.messages import unread_count as _unread

        char = session.query(Character).filter_by(
            user_id=user.id,
            world_id=state["settings"].world.world_id,
        ).first()
        if char is None:
            raise HTTPException(status_code=409, detail="no character")
        rows = _inbox(session, state["settings"].world.world_id, char)
        read_count = 0
        if mark_read:
            read_count = _mr(session, state["settings"].world.world_id, char)
            session.commit()
        unread = _unread(session, state["settings"].world.world_id, char)
        return {
            "unread_marked": read_count, "unread_count": unread, "messages": [
                {"id": m.id, "from": m.from_character_id, "body": m.body,
                 "created_at": m.created_at, "read_at": m.read_at,
                 "is_auto_reply": m.is_auto_reply}
                for m in rows
            ],
        }

    @app.get("/resident-proposals")
    def resident_proposals_route(
        session: Session = Depends(db),
        user: User = Depends(current_user),
    ):
        """#532 D6: owner-only projection of live resident invitations
        addressed to the player's character (existing inbox surface)."""
        from app.social.resident_proposals import project_player_proposals

        char = session.query(Character).filter_by(
            user_id=user.id,
            world_id=state["settings"].world.world_id,
        ).first()
        if char is None:
            raise HTTPException(status_code=409, detail="no character")
        rows = project_player_proposals(
            session, state["settings"].world.world_id, char.id,
            _world_now(session))
        return {"proposals": rows}

    @app.post("/resident-proposals/{proposal_id}/decline")
    def decline_resident_proposal_route(
        proposal_id: int, request: Request, payload: dict = None,
        session: Session = Depends(db),
        user: User = Depends(current_user),
    ):
        """#532 D6: explicit player decline. Leaving/ignoring expires
        without consequences; declining never creates tasks or messages."""
        from app.social.resident_proposals import decline_player_proposal

        data = payload or {}
        char = session.query(Character).filter_by(
            user_id=user.id,
            world_id=state["settings"].world.world_id,
        ).first()
        if char is None:
            raise HTTPException(status_code=409, detail="no character")
        semantic = {
            "proposal_id": proposal_id,
            "idempotency_key": data.get("idempotency_key"),
        }

        def mutate(current):
            row = decline_player_proposal(
                session, current.world_id, current.id, proposal_id,
                _world_now(session))
            if row is None:
                raise HTTPException(
                    status_code=404, detail="proposal_not_found")
            return {"proposal_id": row.id, "state": row.state}

        return _run_command(request, session, user, char, semantic, 200, mutate)

    class MarkReadIn(BaseModel):
        ids: list[int]

    @app.post("/messages/mark-read")
    def mark_read_route(
        payload: MarkReadIn, session: Session = Depends(db),
        user: User = Depends(current_user),
    ):
        """#482 PR-7a: mark ONLY the supplied incoming message ids read via
        ONE conditional UPDATE scoped world + recipient + ids + read_at IS
        NULL. Foreign/missing/already-read ids are silently skipped; game
        time is authoritative; response {marked, unread_count}."""
        from app.social.messages import (
            mark_read_for_ids,
        )
        from app.social.messages import (
            unread_count as _unread,
        )

        char = session.query(Character).filter_by(
            user_id=user.id,
            world_id=state["settings"].world.world_id,
        ).first()
        if char is None:
            raise HTTPException(status_code=409, detail="no character")
        raw_ids = payload.ids
        if not raw_ids or len(raw_ids) > 100:
            raise HTTPException(
                status_code=422,
                detail="ids must contain between 1 and 100 message ids",
            )
        if any(isinstance(i, bool) or not isinstance(i, int) or i <= 0
               for i in raw_ids):
            raise HTTPException(
                status_code=422, detail="ids must be positive integers")
        unique_ids = list(dict.fromkeys(raw_ids))
        ts = _world_now(session)
        marked = mark_read_for_ids(
            session, char.world_id, char, unique_ids, ts)
        session.commit()
        unread = _unread(session, char.world_id, char)
        return {"marked": marked, "unread_count": unread}

    @app.get("/messages/sent")
    def sent_route(
        session: Session = Depends(db), user: User = Depends(current_user),
    ):
        """013 (R5): outgoing letters."""
        from app.social.messages import sent as _sent

        char = session.query(Character).filter_by(
            user_id=user.id,
            world_id=state["settings"].world.world_id,
        ).first()
        if char is None:
            raise HTTPException(status_code=409, detail="no character")
        rows = _sent(session, state["settings"].world.world_id, char)
        return [
            {"id": m.id, "to": m.to_character_id, "body": m.body,
             "created_at": m.created_at}
            for m in rows
        ]

    from fastapi.staticfiles import StaticFiles

    web_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "web")
    if os.path.isdir(web_dir):
        app.mount(
            "/static", StaticFiles(directory=web_dir), name="static"
        )

        @app.get("/", include_in_schema=False)
        def web_index():
            return FileResponse(os.path.join(web_dir, "index.html"))

    return app
