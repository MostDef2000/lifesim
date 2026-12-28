"""Acknowledged world snapshots and committed command recovery."""

import json
import time

from fastapi import Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api import command_receipts as receipts
from app.db.models import CharacterReturnCheckpoint, CharacterTask, Location, User, WorldEvent

SCAN_LIMIT = 500
MAX_CURSOR = 2**63 - 1


class CheckpointIn(BaseModel):
    event_id: int = Field(ge=0, le=MAX_CURSOR)


def _task_view(task):
    return {
        "id": task.id,
        "task_type": task.task_type,
        "status": task.status,
        "started_at": task.started_at,
        "ends_at": task.ends_at,
        "completed_at": task.completed_at,
    }


def _completed_task_id(row):
    try:
        payload = json.loads(row.payload)
    except (ValueError, TypeError):
        return None
    value = payload.get("task_id") if isinstance(payload, dict) else None
    return value if type(value) is int and 0 < value <= MAX_CURSOR else None


def register_return_routes(app, revalidate_owner, relevance_filter, render_qualifying_events):
    current_user = app.state.current_user
    db = app.state.db

    def open_snapshot(session):
        # A SELECT alone does not open a SQLite read transaction in legacy mode.
        session.rollback()
        session.execute(text("BEGIN"))

    def checkpoint_for(session, character):
        return session.query(CharacterReturnCheckpoint).filter_by(
            character_id=character.id, owner_id=character.user_id, world_id=character.world_id,
        ).one_or_none()

    @app.get("/characters/{cid}/return-summary")
    def return_summary(
        cid: str,
        since: int | None = Query(None, ge=0, le=MAX_CURSOR),
        through: int | None = Query(None, ge=0, le=MAX_CURSOR),
        limit: int = Query(5, ge=1, le=20),
        user: User = Depends(current_user),
        session: Session = Depends(db),
    ):
        user_id, generation = user.id, user.session_generation
        open_snapshot(session)
        character = revalidate_owner(session, user_id, generation, cid)
        world_id = character.world_id
        latest = receipts.world_event_cursor(session, world_id)
        through = latest if through is None else through
        checkpoint = checkpoint_for(session, character)
        first = since is None and checkpoint is None
        since = (checkpoint.event_id if checkpoint else 0) if since is None else since
        cursor, more = since, False
        events, completed_ids = [], []
        if since > through or through > latest:
            state = "incomplete"
        elif first:
            state = "first"
            cursor = through
        else:
            query = session.query(WorldEvent).filter(
                WorldEvent.world_id == world_id, WorldEvent.id > since, WorldEvent.id <= through,
            )
            # Bound physical journal traversal even if very few rows are relevant.
            ids = [row.id for row in query.with_entities(WorldEvent.id)
                   .order_by(WorldEvent.id).limit(SCAN_LIMIT).all()]
            if ids:
                cursor = ids[-1]
                rows = query.filter(
                    WorldEvent.id <= cursor, relevance_filter(cid),
                ).order_by(WorldEvent.id).all()
                rendered = render_qualifying_events(session, rows)
                events = rendered[:limit]
                if len(rendered) > limit:
                    cursor = events[-1]["id"]
                completed_ids = [
                    task_id for row in rows
                    if row.id <= cursor and row.event_type == "TASK_COMPLETED"
                    and row.actor_id == cid
                    if (task_id := _completed_task_id(row)) is not None
                ]
                more = len(rendered) > limit or (len(ids) == SCAN_LIMIT and cursor < through)
            else:
                cursor = through
            state = "returned" if events or completed_ids else ("incomplete" if more else "empty")

        tasks = {"active": [], "planned": [], "completed": []}
        for task in session.query(CharacterTask).filter(
            CharacterTask.character_id == cid,
            (CharacterTask.status.in_(("active", "planned")))
            | ((CharacterTask.status == "completed") & CharacterTask.id.in_(completed_ids)),
        ).order_by(CharacterTask.id):
            tasks[task.status].append(_task_view(task))
        location = session.query(Location).filter_by(
            id=character.location_id, world_id=world_id,
        ).one_or_none()
        return {
            "state": state,
            "boundary": "acknowledged_snapshot",
            "through": through,
            "next": cursor,
            "has_more": more,
            "game_timestamp": receipts.world_game_timestamp(session, world_id),
            "hero": {
                "alive": character.alive,
                "location": {"id": location.id, "name": location.name} if location else None,
            },
            "tasks": tasks,
            "events": events,
        }

    @app.post("/characters/{cid}/return-checkpoint")
    def return_checkpoint(
        cid: str,
        body: CheckpointIn,
        user: User = Depends(current_user),
        session: Session = Depends(db),
    ):
        user_id, generation = user.id, user.session_generation
        session.rollback()
        with receipts.writer_txn(session):
            character = revalidate_owner(session, user_id, generation, cid)
            world_id = character.world_id
            if body.event_id > receipts.world_event_cursor(session, world_id):
                raise HTTPException(422, "checkpoint beyond world journal")
            row = session.get(CharacterReturnCheckpoint, cid)
            if row is not None and (row.owner_id, row.world_id) != (user_id, world_id):
                raise HTTPException(409, "checkpoint scope mismatch")
            if row is None or body.event_id > row.event_id:
                game_timestamp = receipts.world_game_timestamp(session, world_id)
                if row is None:
                    row = CharacterReturnCheckpoint(
                        character_id=cid, owner_id=user_id, world_id=world_id,
                    )
                row.event_id = body.event_id
                row.game_timestamp = game_timestamp
                row.acknowledged_at = time.time()
                session.add(row)
            result = {"event_id": row.event_id, "game_timestamp": row.game_timestamp}
            session.commit()
        return result

    @app.get("/characters/{cid}/commands/{idempotency_key}")
    def command_result(
        cid: str,
        idempotency_key: str,
        user: User = Depends(current_user),
        session: Session = Depends(db),
    ):
        headers = {"Cache-Control": "no-store"}
        user_id, generation = user.id, user.session_generation
        open_snapshot(session)
        try:
            character = revalidate_owner(session, user_id, generation, cid)
        except HTTPException as exc:
            raise HTTPException(exc.status_code, exc.detail, headers=headers) from exc
        row = receipts.get_receipt(session, cid, idempotency_key)
        if row is None or row.owner_id != user_id or row.world_id != character.world_id:
            raise HTTPException(404, receipts.COMMAND_NOT_FOUND, headers=headers)
        return JSONResponse({
            "state": "committed",
            "http_status": row.http_status,
            "result": json.loads(row.outcome_json),
            "game_timestamp": row.game_timestamp,
            "event_cursor": row.event_cursor,
        }, headers=headers)
