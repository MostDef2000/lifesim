"""#399 PR4 A1: presence actor routes (flag-gated).

Registered from ``create_app`` ONLY when ``world.presence_authority_enabled``
is on; with the flag off the routes are absent (404) so the legacy surface
stays byte-equivalent. The router copies ``current_user``/``db`` from
``app.state`` (assigned in ``create_app`` before registration).

Routes:
- ``POST /presence/join`` — body ``{character_id, client_instance_id}`` plus
  the OPTIONAL ``return_summary: bool = False`` flag (never
  owner/generation/cursor — all are derived server-side from the
  authenticated user). Join is the entry point that CREATES the lease, so it
  must NOT gate on ``arbiter.validate_authority`` (which fails closed with
  ``PRESENCE_UNAVAILABLE`` when there is no live PRESENT lease). It re-reads
  the live user + owned character under the write lock, reads the published
  runtime generation (fail-closed 503 when absent) and calls
  ``lease.join`` with the published ``runtime_generation`` and the LIVE user
  ``session_generation``. Returns ``{"authority_epoch": <row.epoch>, ...}``;
  with the flag ON it additionally carries ``return_summary`` (read-only
  projection, #441 PR3) only for the acquiring ABSENT->PRESENT transition and
  only after the commit succeeded.
- ``POST /presence/heartbeat`` / ``POST /presence/leave`` — body adds
  ``authority_epoch``. Same auth pattern; ``arbiter.validate_authority``
  (stale → 409 ``PRESENCE_STALE`` via the global ``PresenceError`` handler),
  then ``lease.heartbeat`` / ``lease.leave`` using the published runtime
  generation.
- ``GET /presence/{character_id}`` — owner-only read model
  (``lease.get_state``).

Every mutating route follows the ``/build`` route's established pattern: the
shared request session (``Depends(db)``) already carries a read transaction
from ``current_user``, so it is rolled back first; the read + mutation share
ONE ``lease.serialized`` transaction (``BEGIN IMMEDIATE`` before the first
read); exactly one ``session.commit()`` follows the block.

NOTE: no ``from __future__ import annotations`` — it breaks FastAPI
resolution of the locally-defined Pydantic models (same trap as app.py/ws.py
in M5, visual_routes.py, creator_routes.py).
"""

from sqlalchemy.orm import Session, sessionmaker

from app.config.config import Settings


def register_presence_routes(app, settings: Settings, session_factory: sessionmaker) -> None:
    from fastapi import APIRouter, Depends, HTTPException
    from pydantic import BaseModel

    from app.actions import arbiter
    from app.db.models import Character, PresenceRuntimeState, User, WorldClock
    from app.presence import lease, return_summary
    from app.presence.lease import PresenceError

    current_user = app.state.current_user
    db = app.state.db

    router = APIRouter()

    class JoinIn(BaseModel):
        # Body carries ONLY the character + the client instance. Owner and
        # session generation are NEVER client-supplied — they are derived
        # from the authenticated user under the write lock. The optional
        # projection flag is a boolean, never a cursor: #441 PR3 computes the
        # return summary server-side from committed journal events.
        character_id: str
        client_instance_id: str
        return_summary: bool = False

    class AuthorityIn(BaseModel):
        # Heartbeat/leave add the caller's current authority epoch (the
        # fencing token issued by join).
        character_id: str
        client_instance_id: str
        authority_epoch: int

    def _live_user(session: Session, user_id: int) -> User:
        """Re-read the live user row under the write lock (401/403).

        The ``current_user`` dependency already authenticated, but the row is
        re-read inside the serialized transaction so a concurrent
        disable/delete is observed at the moment of the write, not at the
        start of the request.
        """
        live = session.get(User, user_id)
        if live is None:
            raise HTTPException(status_code=401, detail="user not found")
        if live.disabled:
            raise HTTPException(status_code=403, detail="account disabled")
        return live

    def _owned_character(session: Session, user: User, character_id: str) -> Character:
        """Owned character or 404/403 (same rule as the /build ownership gate)."""
        character = (
            session.query(Character)
            .filter_by(world_id=settings.world.world_id, id=character_id)
            .first()
        )
        if character is None:
            raise HTTPException(status_code=404, detail="character not found")
        if character.user_id != user.id:
            raise HTTPException(status_code=403, detail="not your character")
        return character

    def _published_generation(session: Session) -> str:
        """The published runtime generation, or fail closed (503).

        The ticker flock owner is the sole writer of the
        ``presence_runtime_state`` singleton (id=1). Without a published
        generation there is no runtime authority to join/heartbeat/leave
        against, so the route fails closed instead of minting a lease.
        """
        state_row = session.get(PresenceRuntimeState, 1)
        if state_row is None:
            raise PresenceError(
                lease.PRESENCE_UNAVAILABLE, 503, "runtime generation not published"
            )
        return state_row.generation

    def _game_now(session: Session) -> int:
        """Current game time from the world clock (pause keeps it unchanged)."""
        clock_row = (
            session.query(WorldClock)
            .filter_by(world_id=settings.world.world_id)
            .first()
        )
        return int(clock_row.game_timestamp) if clock_row is not None else 0

    def _game_boundary(session: Session) -> tuple[int, int]:
        """(boundary G, event cursor) at the caller's serialized boundary.

        ``game_timestamp`` is the current game time (the lease boundary G);
        ``event_cursor`` is the versioned world-scoped journal watermark
        (``lease.journal_cursor``), never game time. Runs inside the caller's
        ``lease.serialized`` transaction.
        """
        return _game_now(session), lease.journal_cursor(
            session, settings.world.world_id
        )

    @router.post("/presence/join")
    def presence_join(
        body: JoinIn,
        user: User = Depends(current_user),
        session: Session = Depends(db),
    ):
        """Acquire/extend the owner's lease. Creates the presence row on the
        first join; never gates on ``validate_authority`` (join IS the entry
        point that makes a PRESENT lease exist).

        With the optional ``return_summary`` flag the #441 PR3 projection is
        computed INSIDE the serialized transaction right after ``lease.join``
        journalled its event (read-only), but it is attached to the response
        only after the single commit succeeds. Only the acquiring
        ABSENT->PRESENT transition yields a summary; a reconnect/session
        fence gets no field (at-most-once)."""
        # The shared request session already has a read transaction from
        # current_user; serialized() requires a fresh session, so drop it
        # first (the /build route's established pattern).
        session.rollback()
        with lease.serialized(session):
            live_user = _live_user(session, user.id)
            character = _owned_character(session, live_user, body.character_id)
            runtime_generation = _published_generation(session)
            game_timestamp, event_cursor = _game_boundary(session)
            # Watermark before join: rows appended by join are the only ones
            # the projection may treat as "just recorded" (at-most-once).
            prior_event_id = (
                return_summary.latest_event_id(session, character.id)
                if body.return_summary
                else 0
            )
            # Prior authority epoch before this join: settlement below runs
            # only on an ACQUIRING transition (ABSENT->PRESENT or a
            # session-fenced bump), never on a same-lease reconnect/extension.
            prior_epoch = int(
                lease.get_state(session, body.character_id).get("epoch") or 0
            )
            result = lease.join(
                session,
                world_id=settings.world.world_id,
                character_id=body.character_id,
                owner_id=live_user.id,
                session_generation=live_user.session_generation,
                client_instance_id=body.client_instance_id,
                runtime_generation=runtime_generation,
                game_timestamp=game_timestamp,
                event_cursor=event_cursor,
            )
            # #460: an owner who joins (and may leave again before any tick)
            # settles the unstarted AI plan right here, inside the same
            # serialized transaction as the lease write (single commit below).
            # Gated on acquisition: an epoch bump is the only acquiring
            # signal, so reconnects/extensions do not re-settle.
            if int(result["epoch"]) != prior_epoch:
                from app.actions.lifecycle import _settle_taken_over_ai_work

                _settle_taken_over_ai_work(session, character, game_timestamp)
            summary = None
            if body.return_summary:
                join_event, loss_event = return_summary.acquiring_events(
                    session,
                    character_id=character.id,
                    after_event_id=prior_event_id,
                    epoch=result["epoch"],
                )
                if join_event is not None:
                    summary = return_summary.build_return_summary(
                        session,
                        character=character,
                        world_id=settings.world.world_id,
                        loss_event=loss_event,
                        join_event=join_event,
                        game_timestamp=game_timestamp,
                        settings=settings,
                    )
        try:
            session.commit()
        except Exception:
            # A failed commit (e.g. a deferred constraint) leaves the pooled
            # request session holding uncommitted presence/epoch/event state;
            # roll it back so no later request can observe authority that
            # never committed. The error still propagates (500, no summary).
            session.rollback()
            raise
        payload = {"authority_epoch": result["epoch"], **result}
        if summary is not None:
            payload["return_summary"] = summary
        return payload

    @router.post("/presence/heartbeat")
    def presence_heartbeat(
        body: AuthorityIn,
        user: User = Depends(current_user),
        session: Session = Depends(db),
    ):
        """Renew the live lease with the caller's current authority epoch.
        A stale epoch raises ``PresenceError(PRESENCE_STALE)`` which the
        global handler renders as 409."""
        session.rollback()
        with lease.serialized(session):
            live_user = _live_user(session, user.id)
            _owned_character(session, live_user, body.character_id)
            runtime_generation = _published_generation(session)
            arbiter.validate_authority(
                session,
                body.character_id,
                authority_epoch=body.authority_epoch,
                session_generation=live_user.session_generation,
                now_utc=arbiter.utc_now(None),
            )
            result = lease.heartbeat(
                session,
                character_id=body.character_id,
                owner_id=live_user.id,
                session_generation=live_user.session_generation,
                client_instance_id=body.client_instance_id,
                runtime_generation=runtime_generation,
            )
        session.commit()
        return result

    @router.post("/presence/leave")
    def presence_leave(
        body: AuthorityIn,
        user: User = Depends(current_user),
        session: Session = Depends(db),
    ):
        """Detach one participant with the caller's current authority epoch;
        the last detach drops PRESENT→ABSENT. A stale epoch raises
        ``PresenceError(PRESENCE_STALE)`` (409 via the global handler)."""
        session.rollback()
        with lease.serialized(session):
            live_user = _live_user(session, user.id)
            _owned_character(session, live_user, body.character_id)
            runtime_generation = _published_generation(session)
            arbiter.validate_authority(
                session,
                body.character_id,
                authority_epoch=body.authority_epoch,
                session_generation=live_user.session_generation,
                now_utc=arbiter.utc_now(None),
            )
            game_timestamp, event_cursor = _game_boundary(session)
            result = lease.leave(
                session,
                character_id=body.character_id,
                owner_id=live_user.id,
                session_generation=live_user.session_generation,
                client_instance_id=body.client_instance_id,
                runtime_generation=runtime_generation,
                game_timestamp=game_timestamp,
                event_cursor=event_cursor,
            )
        session.commit()
        return result

    @router.get("/presence/{character_id}")
    def presence_state(
        character_id: str,
        user: User = Depends(current_user),
        session: Session = Depends(db),
    ):
        """Owner-only presence read model (``lease.get_state``)."""
        _owned_character(session, user, character_id)
        return lease.get_state(session, character_id)

    @router.get("/characters/{cid}/wishes")
    def character_wish_offers(
        cid: str,
        authority_epoch: int | None = None,
        user: User = Depends(current_user),
        session: Session = Depends(db),
    ):
        """Read-only wish offers for the caller's live PRESENT lease.

        Flag OFF: this router is not registered (404). Flag ON: owned
        character (404/403), then ``arbiter.validate_authority`` (409
        stale/expired via the global handler), then the pure projection --
        no wish, task, receipt or lease row is written and nothing commits.
        """
        from app.actions.lifecycle import wish_offers

        character = _owned_character(session, user, cid)
        state = arbiter.validate_authority(
            session,
            character.id,
            authority_epoch=authority_epoch,
            session_generation=user.session_generation,
            now_utc=arbiter.utc_now(None),
        )
        game_timestamp = _game_now(session)
        offers = wish_offers(
            session,
            settings.world.world_id,
            character,
            authority_epoch=int(state.get("epoch", 0)),
            game_timestamp=game_timestamp,
            settings=settings,
        )
        return {
            "authority_epoch": int(state.get("epoch", 0)),
            "game_timestamp": game_timestamp,
            "offers": offers,
        }

    app.include_router(router)
