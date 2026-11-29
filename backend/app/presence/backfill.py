"""Dormant presence backfill CLI (032 / #399 PR2).

One-shot, additive migration for a genuine pre-#399 database: create the five
presence/authority tables (idempotent, ``checkfirst``) and, on ``--apply``,
insert one ``ABSENT`` ``CharacterPresence`` row per owner character that does
not already have one.

Like the lease service this module is NOT wired into app startup, API routes,
the ticker, or the engine. It never updates existing presence rows and never
touches tasks, task authority, event history, biography, or game time. A dry
run performs schema preparation only and writes no data.

Usage::

    python -m app.presence.backfill --db PATH [--dry-run | --apply]

``--dry-run`` is the default. The JSON report has exactly ``scanned``,
``inserted``, ``skipped`` and ``invalid``; in a dry run ``inserted`` is the
number of rows that ``--apply`` would write.
"""

from __future__ import annotations

import argparse
import json
import sys

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.db.models import (
    Base,
    Character,
    CharacterCommandReceipt,
    CharacterPresence,
    CharacterPresenceEvent,
    CharacterPresenceParticipant,
    CharacterTaskAuthority,
    User,
    World,
)
from app.presence.lease import STATE_ABSENT

# A backfilled row is the deterministic "owned but never joined" baseline:
# ABSENT, epoch 0, a fixed legacy runtime marker, and a sentinel updated_at.
LEGACY_RUNTIME_GENERATION = "legacy"
LEGACY_UPDATED_AT = 0

# Only the five NEW tables are created on an existing DB. Referenced tables
# (characters/worlds/users/tasks) must already exist on a pre-#399 DB.
_PRESENCE_TABLES = (
    CharacterPresence.__table__,
    CharacterPresenceParticipant.__table__,
    CharacterPresenceEvent.__table__,
    CharacterTaskAuthority.__table__,
    CharacterCommandReceipt.__table__,
)


def _ensure_schema(engine: Engine) -> None:
    """Create only the five presence/authority tables; idempotent."""
    Base.metadata.create_all(
        bind=engine,
        tables=list(_PRESENCE_TABLES),
        checkfirst=True,
    )


def backfill(session: Session, apply: bool = False) -> dict[str, int]:
    """Backfill ``CharacterPresence`` rows for owner characters missing one.

    Owner characters are ``Character.user_id IS NOT NULL``. Each such row
    without a presence record becomes ``state=ABSENT``, ``epoch=0``,
    ``runtime_generation="legacy"``, carrying its ``owner_id``/``world_id``
    and ``updated_at=0``. NPCs (``user_id IS NULL``) and characters that
    already have a presence row are skipped; owner rows whose world/user
    reference is missing are counted ``invalid`` and left untouched.

    Read-only unless ``apply`` is true (a dry run reports the would-be count
    and writes nothing). Existing rows are never mutated. The caller owns the
    transaction: rows are flushed, not committed, so a caller may drive the
    commit (the CLI does).
    """
    scanned = 0
    inserted = 0
    skipped = 0
    invalid = 0

    existing = {cid for (cid,) in session.query(CharacterPresence.character_id).all()}
    world_ids = {wid for (wid,) in session.query(World.id).all()}
    user_ids = {uid for (uid,) in session.query(User.id).all()}

    rows = session.query(Character.id, Character.world_id, Character.user_id).all()
    for character_id, world_id, user_id in rows:
        scanned += 1
        if user_id is None:
            skipped += 1  # NPC: absence of a presence row already means ABSENT
            continue
        if character_id in existing:
            skipped += 1  # never touch an existing row
            continue
        if not world_id or world_id not in world_ids or user_id not in user_ids:
            invalid += 1  # dangling owner/world reference; leave for a human
            continue
        if apply:
            session.add(
                CharacterPresence(
                    character_id=character_id,
                    world_id=world_id,
                    owner_id=user_id,
                    state=STATE_ABSENT,
                    epoch=0,
                    runtime_generation=LEGACY_RUNTIME_GENERATION,
                    updated_at=LEGACY_UPDATED_AT,
                )
            )
        inserted += 1

    if apply and inserted:
        session.flush()
    return {
        "scanned": scanned,
        "inserted": inserted,
        "skipped": skipped,
        "invalid": invalid,
    }


def _summary(report: dict[str, int], applied: bool) -> str:
    mode = "apply" if applied else "dry-run"
    would = "inserted" if applied else "would_insert"
    return (
        f"{mode}: scanned={report['scanned']} "
        f"{would}={report['inserted']} "
        f"skipped={report['skipped']} invalid={report['invalid']}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.presence.backfill",
        description=(
            "Create presence tables and backfill owner characters as ABSENT."
        ),
    )
    parser.add_argument("--db", required=True, help="path to the SQLite database")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="report only, write nothing (default)",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="create tables and insert missing ABSENT rows",
    )
    args = parser.parse_args(argv)

    apply = bool(args.apply)
    engine = create_engine(f"sqlite:///{args.db}")
    try:
        _ensure_schema(engine)
        with Session(engine) as session:
            report = backfill(session, apply=apply)
            if apply:
                session.commit()
    finally:
        engine.dispose()

    print(json.dumps(report, sort_keys=True))
    print(_summary(report, apply))
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["backfill", "main"]
