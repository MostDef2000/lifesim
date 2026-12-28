"""#481 PR-2A: common idempotency receipts for player commands.

One durable ``command_receipts`` row per ``(character_id, idempotency_key)``
records the committed HTTP outcome of a command: status, JSON result, game
timestamp and world journal cursor. Same key + same canonical intent replays
the stored outcome; same key + different intent is ``COMMAND_CONFLICT`` (409).
Only committed 2xx business outcomes are recorded -- auth failures, malformed
input, DB errors, lock timeouts and unexpected 5xx never create a receipt.

The canonical intent hash covers the HTTP method, normalized route name,
path parameters, world/character scope and the validated semantic body.
Transport/authority metadata (idempotency key, fencing epoch, session
generation, wall clock) is excluded; semantic fields such as interrupt,
outfit, price, recipient and message content are included.

Helpers:
* ``resolve_key(header_value, body_value)`` -- the ``Idempotency-Key`` header
  (a UUID) and the legacy body ``idempotency_key`` (any string) are accepted;
  both present must match.
* ``writer_txn(session)`` -- short ``BEGIN IMMEDIATE`` writer transaction
  (callers own commit).
* ``execute_command(...)`` -- serialize, revalidate scope, replay or execute
  once, record the receipt in the same transaction, commit once.
* ``replay_or_conflict(...)`` / ``record_receipt(...)`` -- low-level pieces
  for routes that already hold their own writer transaction.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.db.models import CommandReceipt, WorldClock, WorldEvent

COMMAND_CONFLICT = "COMMAND_CONFLICT"
COMMAND_NOT_FOUND = "COMMAND_NOT_FOUND"
INVALID_IDEMPOTENCY_KEY = "invalid_idempotency_key"
IDEMPOTENCY_KEY_MISMATCH = "idempotency_key_mismatch"

# Transport/authority metadata never contributes to the command intent hash.
_TRANSPORT_KEYS = frozenset({
    "idempotency_key",
    "expected_epoch",
    "session_generation",
    "now_utc",
})

MAX_KEY_LENGTH = 255


class ReceiptError(Exception):
    """Domain error carrying a stable code and an HTTP-like status."""

    def __init__(self, code: str, status: int = 409, message: str | None = None):
        self.code = code
        self.status = status
        super().__init__(message or code)


def _clean_key(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ReceiptError(INVALID_IDEMPOTENCY_KEY, 422)
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_KEY_LENGTH:
        raise ReceiptError(INVALID_IDEMPOTENCY_KEY, 422)
    return cleaned


def _canonical_uuid(value: str) -> str | None:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        return None


def resolve_key(header_value: Any, body_value: Any = None) -> str | None:
    """Resolve the command idempotency key from header and legacy body field.

    Header ``Idempotency-Key`` must be a UUID (canonicalized lowercase). The
    legacy body ``idempotency_key`` keeps any non-empty string as-is. When
    both are present they must name the same key.
    """
    header = _clean_key(header_value)
    body = _clean_key(body_value)
    if header is not None:
        canonical_header = _canonical_uuid(header)
        if canonical_header is None:
            raise ReceiptError(INVALID_IDEMPOTENCY_KEY, 422)
        if body is not None:
            canonical_body = _canonical_uuid(body)
            if canonical_body != canonical_header:
                raise ReceiptError(IDEMPOTENCY_KEY_MISMATCH, 409)
            return canonical_header
        return canonical_header
    if body is not None:
        return body
    return None


def _is_transport_key(key: str) -> bool:
    return key in _TRANSPORT_KEYS or key.endswith("_epoch")


def _canonical(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): _canonical(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            if not _is_transport_key(str(key))
        }
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def payload_hash(payload: Any) -> str:
    canonical = json.dumps(
        _canonical(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def intent_hash(
    *,
    method: str,
    route: str,
    path_params: dict | None,
    body: dict | None,
    world_id: str,
    character_id: str,
) -> str:
    """Canonical command-intent digest (method + route + params + scope + body)."""
    return payload_hash({
        "method": str(method).upper(),
        "route": str(route),
        "path_params": _canonical(dict(path_params or {})),
        "world_id": str(world_id),
        "character_id": str(character_id),
        "body": _canonical(dict(body or {})),
    })


@contextmanager
def writer_txn(session: Session):
    """Take SQLite's write lock before the first read; never commit inside."""
    if session.in_transaction():
        raise ReceiptError("SESSION_NOT_FRESH", 409, "fresh session required")
    session.execute(text("BEGIN IMMEDIATE"))
    try:
        yield session
    except BaseException:
        session.rollback()
        raise


def world_game_timestamp(session: Session, world_id: str) -> int:
    clock = (
        session.query(WorldClock)
        .filter_by(world_id=world_id)
        .first()
    )
    return int(clock.game_timestamp) if clock is not None else 0


def world_event_cursor(session: Session, world_id: str) -> int:
    with session.no_autoflush:
        watermark = (
            session.query(func.max(WorldEvent.id))
            .filter(WorldEvent.world_id == world_id)
            .scalar()
        )
    return int(watermark) if watermark is not None else 0


def get_receipt(
    session: Session, character_id: str, idempotency_key: str
) -> CommandReceipt | None:
    return (
        session.query(CommandReceipt)
        .filter_by(character_id=character_id, idempotency_key=idempotency_key)
        .one_or_none()
    )


def replay_or_conflict(
    session: Session,
    *,
    character_id: str,
    owner_id: int,
    world_id: str,
    key: str,
    payload_hash: str,
) -> tuple[int, Any] | None:
    """Stored ``(http_status, result)`` for same key+intent, else None.

    A receipt minted for another owner/world or with a different intent hash
    is ``COMMAND_CONFLICT`` (409); it is never disclosed or overwritten.
    """
    row = get_receipt(session, character_id, key)
    if row is None:
        return None
    if (
        row.owner_id != owner_id
        or row.world_id != world_id
        or row.payload_hash != payload_hash
    ):
        raise ReceiptError(COMMAND_CONFLICT, 409)
    try:
        result = json.loads(row.outcome_json)
    except (TypeError, ValueError):
        result = None
    return int(row.http_status), result


def record_receipt(
    session: Session,
    *,
    character_id: str,
    owner_id: int,
    world_id: str,
    key: str,
    payload_hash: str,
    route: str,
    http_status: int,
    content: Any,
    game_timestamp: int | None = None,
    event_cursor: int | None = None,
) -> CommandReceipt:
    """Persist the committed outcome in the caller's transaction (flush only)."""
    session.flush()
    if game_timestamp is None:
        game_timestamp = world_game_timestamp(session, world_id)
    if event_cursor is None:
        event_cursor = world_event_cursor(session, world_id)
    row = CommandReceipt(
        character_id=character_id,
        owner_id=owner_id,
        world_id=world_id,
        idempotency_key=key,
        payload_hash=payload_hash,
        route=route,
        http_status=int(http_status),
        outcome_json=json.dumps(
            content, sort_keys=True, ensure_ascii=False, default=str
        ),
        game_timestamp=int(game_timestamp),
        event_cursor=int(event_cursor),
        created_at=time.time(),
    )
    session.add(row)
    session.flush()
    return row


def execute_command(
    session: Session,
    *,
    method: str,
    route: str,
    path_params: dict | None,
    body: dict | None,
    idempotency_key: str | None,
    resolve: Callable[[Session], tuple[str, int, str]],
    execute: Callable[[Session], tuple[int, Any]],
) -> tuple[int, Any]:
    """Serialize + revalidate + replay-or-execute-once + record + commit.

    ``resolve(session)`` revalidates the live owner/world/character inside the
    write transaction and returns ``(character_id, owner_id, world_id)``.
    ``execute(session)`` performs the mutation once and returns
    ``(http_status, content)``. Only 2xx outcomes persist a receipt; non-2xx
    returns and any exception roll back with no receipt.
    """
    if session.in_transaction():
        session.rollback()
    with writer_txn(session):
        character_id, owner_id, world_id = resolve(session)
        digest = intent_hash(
            method=method,
            route=route,
            path_params=path_params,
            body=body,
            world_id=world_id,
            character_id=character_id,
        )
        if idempotency_key is not None:
            replayed = replay_or_conflict(
                session,
                character_id=character_id,
                owner_id=owner_id,
                world_id=world_id,
                key=idempotency_key,
                payload_hash=digest,
            )
            if replayed is not None:
                session.rollback()
                return replayed
        status, content = execute(session)
        status = int(status)
        if 200 <= status < 300:
            session.flush()
            if idempotency_key is not None:
                record_receipt(
                    session,
                    character_id=character_id,
                    owner_id=owner_id,
                    world_id=world_id,
                    key=idempotency_key,
                    payload_hash=digest,
                    route=route,
                    http_status=status,
                    content=content,
                )
            session.commit()
        else:
            session.rollback()
        return status, content
