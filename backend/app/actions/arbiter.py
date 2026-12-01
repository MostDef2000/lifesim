"""#399 PR3 step 3 — serialized task-authority arbiter helpers.

Flag-gated glue used by the writable task paths. The dormant presence service
(``app.presence.lease``) owns the durable lease and the idempotent command
receipts; this module only adds the thin ``CharacterTaskAuthority`` fencing and
the caller-authority validation that the PR3 step-3 gate needs. Nothing here
commits or takes a lock: the outer caller owns the single commit, exactly like
the lease module.
"""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy.orm import Session

from app.db.models import CharacterTask, CharacterTaskAuthority
from app.presence import lease


def flag_enabled(settings: Any) -> bool:
    """True when ``world.presence_authority_enabled`` is on for this settings."""
    world = getattr(settings, "world", None)
    return bool(getattr(world, "presence_authority_enabled", False))


def utc_now(now_utc: float | None) -> float:
    """Resolve the caller-supplied UTC stamp, else the lease default clock."""
    if now_utc is not None:
        return float(now_utc)
    try:
        return lease._DEFAULT_CLOCK.now_utc()
    except Exception:  # pragma: no cover - defensive clock fallback
        return time.time()


def validate_authority(
    session: Session,
    character_id: str,
    *,
    authority_epoch: int | None,
    session_generation: str | None,
    now_utc: float | None,
) -> dict[str, Any]:
    """Fail closed unless the caller holds the live PRESENT lease.

    A missing argument, a stale epoch, a stale session generation or an expired
    lease all raise ``PresenceError`` before any mutation. The check is a pure
    read (``lease.get_state``) so it never changes the outer transaction.
    """
    if authority_epoch is None or session_generation is None:
        raise lease.PresenceError(
            lease.PRESENCE_UNAVAILABLE, 409, "authority required"
        )
    now = utc_now(now_utc)
    state = lease.get_state(session, character_id)
    if state.get("state") != lease.STATE_PRESENT:
        raise lease.PresenceError(
            lease.PRESENCE_UNAVAILABLE, 409, "no present lease"
        )
    if int(state.get("epoch", 0)) != int(authority_epoch):
        raise lease.PresenceError(
            lease.PRESENCE_STALE, 409, "authority epoch mismatch"
        )
    if state.get("session_generation") != session_generation:
        raise lease.PresenceError(
            lease.PRESENCE_STALE, 409, "session generation mismatch"
        )
    expires_at = state.get("expires_at")
    if expires_at is None or expires_at <= now:
        raise lease.PresenceError(
            lease.PRESENCE_EXPIRED, 409, "lease expired"
        )
    return state


def stamp_authority(
    session: Session,
    task: CharacterTask,
    *,
    character_id: str,
    authority_epoch: int,
    source: str,
    now_utc: float,
) -> CharacterTaskAuthority:
    """Attach the fencing row that marks ``task`` as arbiter-authorized."""
    row = CharacterTaskAuthority(
        task_id=task.id,
        character_id=character_id,
        authority_epoch=int(authority_epoch),
        source=source,
        created_at=float(now_utc),
    )
    session.add(row)
    session.flush()
    return row
