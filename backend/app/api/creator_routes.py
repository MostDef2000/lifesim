"""020 wave 4 (issue #316): POST /characters/draft — AI character drafting.

Optional editable DRAFT proposals for the character creator (constitution
П2 amendment 2026-11-11): ONE LLM call per operation via the EXISTING
configured transport, strict server-side validation of every value, and a
STRICT no-write invariant — no Character/inventory/event/asset rows, no
AI-request persistence (the queued gateway is deliberately NOT used: it
writes AiRequest rows). The manual creation path stays untouched.

Operations:
- {"operation": "generate", "idea": str(1..500), "revision": int}
  -> {"draft": <validated 19-key draft>, "revision": <body.revision>}
- {"operation": "variant", "field": <draft key>, "draft": <full current
  draft>, "revision": int}
  -> {"field": ..., "value": <validated replacement>, "revision": ...}
- {"operation": "personality", "biography": str(1..2000),
  "character_id": str, "revision": int>=0, "axes": {...}?,
  "interests": [...]?}
  -> {"draft": {axes, interests, explanation}, "revision": <body.revision>,
      "draft_token": <server-signed token binding user/character/revision/
      draft payload/expiry>}
  (#398: proposal only — bound to revision, NEVER written here; the token
  is what lets the later PATCH store source="biography")

Status contract: 401 unauth, 422 bad request shape, 429 rate/busy,
502 invalid model output (unknown keys / wrong types / out-of-range /
unparseable JSON / transport failure), 503 LLM disabled
(settings.llm.enabled=false), 504 LLM timeout. Raw upstream exceptions
never leave the server.

Limits (per-PROCESS, not fleet-wide — documented; in-process state resets
on restart, mirroring the admin rate-limit middleware and the preview
limiter):
- per-user 5 attempts/minute sliding window; FAILED attempts consume
  quota (the append happens at admission, before the LLM call); a 429
  consumes nothing;
- max ONE active request per user AND one per process (in-process flags
  under a lock, released in ``finally`` on EVERY exit path).

NOTE: no `from __future__ import annotations` — it breaks FastAPI
resolution of the locally-defined Pydantic models (same trap as
app.py/ws.py in M5, visual_routes.py).
"""
import collections
import threading
import time

from sqlalchemy.orm import sessionmaker

from app.config.config import Settings


def register_creator_routes(app, settings: Settings, session_factory: sessionmaker) -> None:
    from fastapi import Depends, HTTPException
    from pydantic import BaseModel

    from app.ai.transports import build_transport
    from app.characters.creator import (
        BIOGRAPHY_MAX,
        DRAFT_FIELDS,
        IDEA_MAX,
        MAX_RESPONSE_CHARS,
        build_generate_prompt,
        build_variant_prompt,
        generate_schema_hint,
        parse_llm_json,
        validate_draft,
        validate_field_value,
        variant_schema_hint,
    )
    from app.characters.personality import (
        INTEREST_CATALOG,
        sign_personality_draft,
        validate_axes,
        validate_interests,
    )
    from app.db.models import Character, CharacterPersonality

    current_user = app.state.current_user

    # ---------- limits (in-process, per-process discipline) ----------
    # Same dependency-free pattern as the preview limiter
    # (visual_routes): sliding 60s window per user in a deque of
    # monotonic timestamps, pruned on access — bounded state (one deque
    # entry per attempt within the window). Per-process, NOT fleet-wide.
    _RATE_LIMIT = 5
    _RATE_WINDOW_SEC = 60.0
    _hits: dict[int, collections.deque] = {}
    _hits_guard = threading.Lock()

    def _rate_limited(user_id: int) -> bool:
        """True when this user already used their 5-attempts quota in the
        current window (the consuming append happens only when allowed —
        a 429 never consumes, mirroring the m216 preview-limiter pin)."""
        now = time.monotonic()
        with _hits_guard:
            bucket = _hits.setdefault(user_id, collections.deque())
            while bucket and now - bucket[0] > _RATE_WINDOW_SEC:
                bucket.popleft()
            if len(bucket) >= _RATE_LIMIT:
                return True
            bucket.append(now)
            return False

    # Single-flight: ONE active draft request per user AND one per
    # process. Both flags live under one guard lock; the release happens
    # in a ``finally`` that covers every exit path after acquisition
    # (validation failures, transport failures, timeouts, success).
    _busy_guard = threading.Lock()
    _process_busy = False
    _user_busy: set[int] = set()

    def _llm_transport():
        # Overridable seam for tests (app.state monkeypatch), mirroring
        # the visual routes' flux_transport_factory seam.
        if hasattr(app.state, "llm_transport_factory"):
            return app.state.llm_transport_factory()
        return build_transport(settings.llm)

    # ---------- personality draft (#398 / 031 R7) ----------
    # The canonical module (characters/personality.py) owns the axes,
    # catalog and validation; this layer only composes the prompt and
    # strictly re-validates the model proposal. A draft is NEVER an
    # authority: it is bound to the caller's revision and writing it is a
    # separate revision-checked PATCH.
    _PERSONALITY_EXPLANATION_MAX = 1000
    _PERSONALITY_SCHEMA_HINT = (
        'a JSON object with exactly these keys: axes (object with integer '
        'sociability, openness, organization, ambition, each 0-100), '
        'interests (array of 0-3 unique ids from the provided catalog), '
        'explanation (Russian string, ≤1000 chars)'
    )

    def _build_personality_prompt(biography, axes, interests):
        catalog = ", ".join(INTEREST_CATALOG)
        if axes is not None:
            current = "Current axes: " + ", ".join(
                f"{key}={value}" for key, value in axes.items())
        else:
            current = "Current axes: not set"
        current_interests = (
            "Current interests: " + ", ".join(interests)
            if interests else "Current interests: none")
        return (
            "You are a personality analyst for a fiction life-simulation "
            "game. Propose structured personality axes and interests from "
            "the player's OWN biography. Never invent education, gender, "
            "profession, birthplace or past events.\n\n"
            f"Biography: {biography}\n"
            f"{current}\n{current_interests}\n"
            "Axis meanings: sociability (need for contact), openness "
            "(novelty), organization (planning), ambition (goal drive); "
            "each integer 0-100, 50 is neutral.\n"
            f"Available interest ids (choose 0-3 unique): {catalog}\n\n"
            "Reply with STRICT JSON only (no markdown, no commentary) "
            "carrying EXACTLY these keys:\n"
            '- "axes": {sociability, openness, organization, ambition}\n'
            '- "interests": array of 0-3 unique catalog ids\n'
            '- "explanation": short RUSSIAN rationale, ≤1000 chars'
        )

    def _validate_personality_draft(data) -> dict:
        """Strict schema: exactly axes/interests/explanation, no extras."""
        if not isinstance(data, dict):
            raise ValueError("draft must be a JSON object")
        if set(data) != {"axes", "interests", "explanation"}:
            raise ValueError(
                "draft must contain exactly axes, interests, explanation")
        explanation = data["explanation"]
        if not isinstance(explanation, str) or (
                len(explanation) > _PERSONALITY_EXPLANATION_MAX):
            raise ValueError(
                f"explanation must be a string ≤{_PERSONALITY_EXPLANATION_MAX} chars")
        return {
            "axes": validate_axes(data["axes"]),
            "interests": validate_interests(data["interests"]),
            "explanation": explanation,
        }

    class DraftIn(BaseModel):
        # One body model for all operations (discriminated by
        # ``operation``); irrelevant fields stay None per operation.
        operation: str
        idea: str | None = None
        revision: int = 0
        field: str | None = None
        draft: dict | None = None
        # #398 personality operation: biography is the source text and the
        # optional axes/interests are the caller's current values (echoed
        # into the prompt); nothing is written. ``character_id`` is required
        # for this operation — it binds the draft (and its token) to the
        # owning character's current personality revision.
        biography: str | None = None
        character_id: str | None = None
        axes: dict | None = None
        interests: list | None = None

    @app.post("/characters/draft")
    def create_draft(body: DraftIn, user=Depends(current_user)):
        """AI character draft (generate | variant). PURE: no DB writes, no
        retries, no repair loops; one transport call per request."""
        import urllib.error

        # 503 gate first — consumes nothing (m216 gate-before-limiter
        # discipline).
        if not settings.llm.enabled:
            raise HTTPException(status_code=503, detail="LLM disabled")
        # Rate limit: admission consumes; failures downstream therefore
        # consume quota too (design: failed attempts consume quota).
        if _rate_limited(user.id):
            raise HTTPException(
                status_code=429, detail="draft rate limit exceeded")
        # ---- request shape (422) — before any LLM work ----
        operation = body.operation
        if operation == "generate":
            idea = (body.idea or "").strip()
            if not idea or len(idea) > IDEA_MAX:
                raise HTTPException(
                    status_code=422, detail=f"idea must be 1..{IDEA_MAX} chars")
            prompt = build_generate_prompt(idea)
            schema_hint = generate_schema_hint()
        elif operation == "variant":
            if body.field not in DRAFT_FIELDS:
                raise HTTPException(
                    status_code=422,
                    detail=f"field must be one of: {', '.join(DRAFT_FIELDS)}")
            try:
                draft = validate_draft(body.draft)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
            prompt = build_variant_prompt(body.field, draft)
            schema_hint = variant_schema_hint()
        elif operation == "personality":
            biography = (body.biography or "").strip()
            if not biography or len(biography) > BIOGRAPHY_MAX:
                raise HTTPException(
                    status_code=422,
                    detail=f"biography must be 1..{BIOGRAPHY_MAX} chars")
            if body.revision < 0:
                raise HTTPException(
                    status_code=422, detail="revision must be >= 0")
            try:
                current_axes = (
                    validate_axes(body.axes) if body.axes is not None else None)
                current_interests = (
                    validate_interests(body.interests)
                    if body.interests is not None else None)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
            # #398 HOLD-3: bind the draft to the caller's OWN character and
            # to its CURRENT personality revision. READ-ONLY — a read session
            # is opened, never committed; nothing is written here.
            cid = body.character_id or ""
            if not cid:
                raise HTTPException(
                    status_code=422,
                    detail="character_id is required for personality")
            with session_factory() as session:
                character = session.get(Character, cid)
                # Tenant boundary: a foreign id is indistinguishable from a
                # missing one (404, no existence leak).
                if character is None or character.user_id != user.id:
                    raise HTTPException(
                        status_code=404, detail="character not found")
                snapshot = session.get(CharacterPersonality, cid)
                current_revision = 0 if snapshot is None else snapshot.revision
            if current_revision != body.revision:
                raise HTTPException(
                    status_code=409,
                    detail="personality revision mismatch")
            prompt = _build_personality_prompt(
                biography, current_axes, current_interests)
            schema_hint = _PERSONALITY_SCHEMA_HINT
        else:
            raise HTTPException(
                status_code=422,
                detail="operation must be generate|variant|personality")

        # ---------- single-flight (per user + per process) ----------
        # _process_busy is REBOUND here, and it lives in THIS enclosing
        # function's scope (register_creator_routes) — `nonlocal`, not
        # `global` (a `global` declaration would point at module level and
        # raise NameError on every request).
        nonlocal _process_busy
        with _busy_guard:
            if _process_busy or user.id in _user_busy:
                raise HTTPException(
                    status_code=429, detail="draft already in progress")
            _process_busy = True
            _user_busy.add(user.id)
        try:
            transport = _llm_transport()
            try:
                raw = transport.complete(
                    prompt, schema_hint, max_chars=MAX_RESPONSE_CHARS)
            except HTTPException:
                raise
            except TimeoutError:
                # socket.timeout is an alias of TimeoutError (py3.10+):
                # both map to 504, upstream detail never leaks.
                raise HTTPException(
                    status_code=504, detail="LLM request timed out") from None
            except urllib.error.URLError as exc:
                if isinstance(getattr(exc, "reason", None), TimeoutError):
                    raise HTTPException(
                        status_code=504,
                        detail="LLM request timed out") from None
                raise HTTPException(
                    status_code=502, detail="LLM transport failed") from None
            except ValueError:
                # transport-level ValueError (empty content / response
                # bound exceeded) — generic detail, no upstream leak.
                raise HTTPException(
                    status_code=502, detail="LLM transport failed") from None
            except Exception:
                # Boundary: any other upstream failure is a generic 502
                # (never a raw exception leak).
                raise HTTPException(
                    status_code=502, detail="LLM transport failed") from None
            try:
                if operation == "generate":
                    draft = validate_draft(parse_llm_json(raw))
                    return {"draft": draft, "revision": body.revision}
                if operation == "personality":
                    personality_draft = _validate_personality_draft(
                        parse_llm_json(raw))
                    return {
                        "draft": personality_draft,
                        "revision": body.revision,
                        # Server-owned provenance: only this signature lets
                        # the later PATCH store source="biography" for
                        # exactly these axes/interests at this revision.
                        "draft_token": sign_personality_draft(
                            app.state.personality_draft_secret,
                            user.id,
                            cid,
                            body.revision,
                            personality_draft["axes"],
                            personality_draft["interests"],
                        ),
                    }
                value = validate_field_value(
                    body.field, parse_llm_json(raw).get("value"))
                return {
                    "field": body.field, "value": value,
                    "revision": body.revision,
                }
            except ValueError as exc:
                raise HTTPException(
                    status_code=502,
                    detail=f"invalid model output: {exc}") from None
        finally:
            # EVERY exit path releases both flags (HTTPExceptions included).
            with _busy_guard:
                _process_busy = False
                _user_busy.discard(user.id)
