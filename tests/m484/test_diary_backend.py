"""#482 PR-7a — paper diary + letters (backend, real file-backed SQLite).

Covers the approved architecture contract:
- DiaryEntry projection from owned terminal tasks (completed/failed only —
  cancelled/planned/active never), owned diary events (creature interaction,
  relationship formation with confirmed counterpart, attributed movement —
  ambient CREATURE_MOVED excluded), and owned observations with READY render;
- live projection inside the source transaction (rollback removes both),
  idempotent repeated projection, bounded/oldest-first/retry-safe backfill;
- GET /characters/{cid}/diary ownership (401/404/403), closed kind set,
  cursor pagination stability across equal timestamps + newer inserts,
  server-rendered DTO via batched render_event_texts, malformed-source skip;
- letters: GET /messages non-mutating + authoritative unread_count over ALL
  unread (not only newest 100) + provenance False/True/None, legacy
  ?mark_read=true preserved, POST /messages/mark-read ID-scoped conditional
  update (dedupe, foreign/already-read skip, post-capture arrival stays
  unread, idempotent), account-deletion cascade for diary_entries.
"""

from __future__ import annotations

import pytest
from sqlalchemy import update
from sqlalchemy.orm import sessionmaker

from app.api.app import create_app
from app.config.config import load_config
from app.db.models import (
    Character,
    CharacterTask,
    DiaryEntry,
    Location,
    Message,
    Relationship,
    User,
    VisualObservation,
    VisualObservationRender,
    WorldEvent,
    backfill_diary,
    bootstrap,
    create_engine_factory,
    project_diary_event,
    project_diary_task,
)
from app.events.events import EventType, log_event
from tests.helpers import auth_client

SETTINGS = None


def setup_module(module):
    global SETTINGS
    SETTINGS = load_config("config/default.yaml")


@pytest.fixture()
def env(tmp_path):
    settings = SETTINGS.model_copy(update={
        "persistence": SETTINGS.persistence.model_copy(
            update={"db_path": str(tmp_path / "diary.db")}
        ),
    })
    engine = create_engine_factory(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    wid = settings.world.world_id
    with factory() as s:
        bootstrap(engine, settings, seed=42)
        owner = User(username="diary_owner", email="do@example.com",
                     password_hash=None, role="user", created_at=0)
        other = User(username="diary_other", email="dot@example.com",
                     password_hash=None, role="user", created_at=0)
        s.add_all([owner, other])
        s.flush()
        loc = Location(world_id=wid, type="settlement", name="Деревня",
                       access_level="public")
        loc2 = Location(world_id=wid, type="house", name="Дом",
                        access_level="public")
        s.add_all([loc, loc2])
        s.flush()
        main = Character(
            id="plr_main", world_id=wid, user_id=owner.id, type="player",
            first_name="Иван", last_name="Петров", birth_date="1990-01-01",
            age=36, sex="M", alive=True, location_id=loc.id,
            created_at=0, updated_at=0,
        )
        foreign = Character(
            id="plr_foreign", world_id=wid, user_id=other.id, type="player",
            first_name="Чужой", last_name="Игрок", birth_date="1991-01-01",
            age=35, sex="M", alive=True, location_id=loc.id,
            created_at=0, updated_at=0,
        )
        npc = Character(
            id="npc_anna", world_id=wid, user_id=None, type="npc",
            first_name="Анна", last_name="Ким", birth_date="1995-01-01",
            age=31, sex="F", alive=True, location_id=loc.id,
            created_at=0, updated_at=0,
        )
        s.add_all([main, foreign, npc])
        s.commit()
        ids = {
            "owner_id": owner.id, "other_id": other.id,
            "main_id": main.id, "foreign_id": foreign.id,
            "npc_id": npc.id, "loc_id": loc.id, "loc2_id": loc2.id,
        }
    app = create_app(settings, factory)
    client = auth_client(app, settings, owner)
    foreign_client = auth_client(app, settings, other)
    return {
        "settings": settings, "engine": engine, "factory": factory,
        "wid": wid, "app": app, "client": client,
        "foreign_client": foreign_client, **ids,
    }


def _complete_task(factory, cid, *, ts=100, task_type="EAT"):
    with factory() as s:
        task = CharacterTask(
            character_id=cid, priority=1, task_type=task_type,
            status="active", source="player", parameters="{}",
            created_at=1,
        )
        s.add(task)
        s.flush()
        task.status = "completed"
        task.completed_at = ts
        s.flush()
        s.commit()
        return task.id


def _fail_task(factory, cid, *, ts=120, task_type="DRINK", ends_at=None):
    with factory() as s:
        task = CharacterTask(
            character_id=cid, priority=1, task_type=task_type,
            status="active", source="player", parameters="{}",
            created_at=1, ends_at=ts if ends_at is None else ends_at,
        )
        s.add(task)
        s.flush()
        task.status = "failed"
        task.completed_at = ts
        s.flush()
        s.commit()
        return task.id


def _entries(factory, wid, cid="plr_main"):
    with factory() as s:
        return (
            s.query(DiaryEntry)
            .filter_by(world_id=wid, character_id=cid)
            .order_by(DiaryEntry.id)
            .all()
        )


# ---------- ownership + API contract ----------

def test_diary_auth_and_ownership(env):
    from fastapi.testclient import TestClient

    anon = TestClient(env["app"])
    assert anon.get("/characters/plr_main/diary").status_code == 401
    assert env["client"].get("/characters/nope/diary").status_code == 404
    assert env["client"].get("/characters/plr_foreign/diary").status_code == 403
    assert env["foreign_client"].get("/characters/plr_main/diary").status_code == 403
    # kind/limit validation
    assert env["client"].get("/characters/plr_main/diary?kind=bogus").status_code == 422
    assert env["client"].get("/characters/plr_main/diary?limit=0").status_code == 422
    assert env["client"].get("/characters/plr_main/diary?limit=101").status_code == 422


# ---------- task projection ----------

def test_task_projection_terminal_only_and_idempotent(env):
    factory, wid = env["factory"], env["wid"]
    # cancelled with timestamps must NEVER project
    with factory() as s:
        cancelled = CharacterTask(
            character_id="plr_main", priority=1, task_type="WORK",
            status="cancelled", source="player", parameters="{}",
            created_at=1, completed_at=50, ends_at=55,
        )
        s.add(cancelled)
        s.flush()
        s.commit()
    assert _entries(factory, wid) == []

    completed_id = _complete_task(factory, "plr_main", ts=100, task_type="EAT")
    failed_id = _fail_task(
        factory, "plr_main", ts=120, task_type="DRINK", ends_at=999)
    entries = _entries(factory, wid)
    assert [(e.kind, e.source_type, e.source_id, e.game_timestamp) for e in entries] == [
        ("task_completed", "task", completed_id, 100),
        ("task_failed", "task", failed_id, 120),
    ]
    # repeated projection idempotent
    with factory() as s:
        task = s.get(CharacterTask, completed_id)
        project_diary_task(s, task)
        project_diary_task(s, task)
        s.commit()
        assert s.query(DiaryEntry).filter_by(
            source_type="task", source_id=completed_id).count() == 1
    # NPC task never projects
    _complete_task(factory, "npc_anna", ts=130)
    assert len(_entries(factory, wid)) == 2


def test_fail_task_stamps_completed_at_and_projector_skips_legacy_failed(env):
    from app.actions.lifecycle import fail_task

    factory, wid = env["factory"], env["wid"]
    with factory() as s:
        char = s.get(Character, "plr_main")
        task = CharacterTask(
            character_id="plr_main", priority=1, task_type="WORK",
            status="active", source="player", parameters="{}",
            created_at=1, ends_at=500,
        )
        s.add(task)
        s.flush()
        fail_task(s, wid, char, task, 555, "test failure")
        s.commit()
        task_id = task.id
    with factory() as s:
        task = s.get(CharacterTask, task_id)
        assert task.status == "failed" and task.completed_at == 555
        entry = s.query(DiaryEntry).filter_by(
            source_type="task", source_id=task_id).one()
        assert entry.kind == "task_failed" and entry.game_timestamp == 555
    # legacy failed row (completed_at NULL, ends_at present) is skipped
    with factory() as s:
        legacy = CharacterTask(
            character_id="plr_main", priority=1, task_type="DRINK",
            status="failed", source="player", parameters="{}",
            created_at=2, ends_at=700, completed_at=None,
        )
        s.add(legacy)
        s.flush()
        legacy_id = legacy.id
        s.commit()
    with factory() as s:
        assert s.query(DiaryEntry).filter_by(
            source_type="task", source_id=legacy_id).count() == 0


# ---------- event projection ----------

def test_event_projection_rules_and_ambient_excluded(env):
    factory, wid = env["factory"], env["wid"]
    with factory() as s:
        # ambient CREATURE_MOVED never projects
        log_event(s, wid, 100, EventType.CREATURE_MOVED, actor_id=None,
                  payload={"state": "roaming", "name": "Эксила"})
        # owned CREATURE_INTERACTED projects
        inter_id = log_event(
            s, wid, 110, EventType.CREATURE_INTERACTED, actor_id="plr_main",
            payload={"action": "pet", "name": "Эксила"})
        # NPC actor interaction never projects (not owned)
        log_event(s, wid, 111, EventType.CREATURE_INTERACTED,
                  actor_id="npc_anna", payload={"action": "pet"})
        # RELATIONSHIP_FORMED without counterpart payload never projects
        log_event(s, wid, 112, EventType.RELATIONSHIP_FORMED,
                  actor_id="plr_main", payload={})
        rel_id = log_event(
            s, wid, 113, EventType.RELATIONSHIP_FORMED, actor_id="plr_main",
            target_id="npc_anna", payload={"target_id": "npc_anna"})
        # attributed CHARACTER_MOVED projects; mismatched payload excluded
        moved_id = log_event(
            s, wid, 114, EventType.CHARACTER_MOVED, actor_id="plr_main",
            payload={"character_id": "plr_main"})
        log_event(s, wid, 115, EventType.CHARACTER_MOVED, actor_id="plr_main",
                  payload={"character_id": "npc_anna"})
        session_event = s.get(WorldEvent, inter_id)
        s.commit()
        # repeated projection idempotent
        project_diary_event(s, session_event)
        s.commit()
    entries = _entries(factory, wid)
    assert [(e.kind, e.source_id, e.game_timestamp) for e in entries] == [
        ("creature_interacted", inter_id, 110),
        ("relationship_formed", rel_id, 113),
        ("character_moved", moved_id, 114),
    ]


def test_event_rollback_removes_source_and_entry(env):
    factory, wid = env["factory"], env["wid"]
    with factory() as s:
        event_id = log_event(
            s, wid, 200, EventType.CREATURE_INTERACTED,
            actor_id="plr_main", payload={"action": "call"})
        # visible inside the transaction
        assert s.query(DiaryEntry).filter_by(
            source_type="event", source_id=event_id).count() == 1
        s.rollback()
    with factory() as s:
        assert s.get(WorldEvent, event_id) is None
        assert s.query(DiaryEntry).filter_by(
            source_type="event", source_id=event_id).count() == 0


# ---------- observation projection ----------

def _make_obs(factory, wid, cid, render_status="pending", dedupe="a", *,
              scope="private:" + "plr_main"):
    with factory() as s:
        render = VisualObservationRender(
            world_id=wid, dedupe_key=(dedupe * 64)[:64], scope_key=scope,
            status=render_status, snapshot={}, visible_state_hash="h" * 64,
            provenance={}, attempt=1,
            storage_path=("x/%s.png" % dedupe) if render_status == "ready" else None,
        )
        s.add(render)
        s.flush()
        obs = VisualObservation(
            world_id=wid, observer_character_id=cid,
            dedupe_key=(dedupe * 64)[:64], target_kind="location",
            target_id="1", area={}, camera={}, snapshot={},
            visible_state_hash="h" * 64, asset_id=render.id,
            captured_game_ts=321, access_scope="private",
        )
        s.add(obs)
        s.flush()
        s.commit()
        return obs.id, render.id


def test_observation_projection_ready_only_and_shared_render(env):
    factory, wid = env["factory"], env["wid"]
    obs_pending, render_pending = _make_obs(
        factory, wid, "plr_main", "pending", "p")
    assert _entries(factory, wid) == []
    with factory() as s:
        s.execute(update(VisualObservationRender)
                  .where(VisualObservationRender.id == render_pending)
                  .values(status="failed", storage_path="x/f.png"))
        s.commit()
    assert _entries(factory, wid) == []
    obs_ready, render_ready = _make_obs(
        factory, wid, "plr_main", "pending", "r")
    # ready transition through Core UPDATE (no prior SELECT -> do_orm_execute hook)
    with factory() as s:
        s.execute(update(VisualObservationRender)
                  .where(VisualObservationRender.id == render_ready)
                  .values(status="ready", storage_path="x/r.png"))
        s.commit()
    entries = _entries(factory, wid)
    assert [(e.kind, e.source_type, e.source_id, e.game_timestamp) for e in entries] == [
        ("observation_saved", "observation", obs_ready, 321),
    ]
    # shared render: second observation on same ready render gets its own entry
    with factory() as s:
        s.add(VisualObservation(
            world_id=wid, observer_character_id="plr_main",
            dedupe_key="s" * 64, target_kind="location", target_id="1",
            area={}, camera={}, snapshot={}, visible_state_hash="h" * 64,
            asset_id=render_ready, captured_game_ts=322,
            access_scope="public",
        ))
        s.commit()
    ids = [e.source_id for e in _entries(factory, wid)]
    assert len(ids) == 2 and ids[0] == obs_ready and ids[1] != obs_ready


# ---------- backfill ----------

def test_backfill_bounded_oldest_first_conflict_safe_retry_safe(env):
    factory, wid = env["factory"], env["wid"]
    # Create source rows without live diary entries: clear after creation.
    with factory() as s:
        e1 = log_event(s, wid, 10, EventType.CREATURE_INTERACTED,
                       actor_id="plr_main", payload={"action": "pet"})
        t1 = CharacterTask(
            character_id="plr_main", priority=1, task_type="EAT",
            status="completed", source="player", parameters="{}",
            created_at=1, completed_at=20,
        )
        t2 = CharacterTask(
            character_id="plr_main", priority=1, task_type="DRINK",
            status="failed", source="player", parameters="{}",
            created_at=1, ends_at=999, completed_at=30,
        )
        s.add_all([t1, t2])
        s.flush()
        s.query(DiaryEntry).delete()
        s.commit()
        t1_id, t2_id = t1.id, t2.id
    # pre-seed one conflicting diary row (conflict-safe skip)
    with factory() as s:
        s.add(DiaryEntry(
            world_id=wid, character_id="plr_main", kind="character_moved",
            source_type="event", source_id=e1, game_timestamp=10,
        ))
        s.commit()
    with factory() as s:
        first = backfill_diary(s, wid, max_rows=1, batch_size=1)
        s.commit()
    assert first == {"inserted": 1, "complete": False}
    with factory() as s:
        all_rows = s.query(DiaryEntry).order_by(DiaryEntry.game_timestamp).all()
        # oldest-first: ts=10 conflict row exists; ts=20 task inserted first
        assert [r.source_id for r in all_rows if r.source_type == "task"] == [t1_id]
    with factory() as s:
        rest = backfill_diary(s, wid, max_rows=10, batch_size=10)
        s.commit()
        assert rest["complete"] is True
        assert rest["inserted"] == 1
    with factory() as s:
        again = backfill_diary(s, wid, max_rows=10, batch_size=10)
        assert again == {"inserted": 0, "complete": True}
        kinds = [r.kind for r in s.query(DiaryEntry).order_by(DiaryEntry.id)]
        assert sorted(kinds) == [
            "character_moved", "task_completed", "task_failed",
        ]
    assert {t1_id, t2_id} <= {
        r.source_id for r in _entries(factory, wid) if r.source_type == "task"}


# ---------- diary API rendering + pagination ----------

def test_diary_api_render_and_pagination_stable(env):
    factory, wid = env["factory"], env["wid"]
    client = env["client"]
    for _ in range(3):
        _complete_task(factory, "plr_main", ts=500, task_type="EAT")
    page1 = client.get("/characters/plr_main/diary?limit=2").json()
    assert len(page1["items"]) == 2
    assert all(item["kind"] == "task_completed" for item in page1["items"])
    assert [item["id"] for item in page1["items"]] == sorted(
        [item["id"] for item in page1["items"]], reverse=True)
    assert page1["next_cursor"] == page1["items"][-1]["id"]
    first_ids = [item["id"] for item in page1["items"]]
    # a newer insert with equal timestamp must not disturb cursor page 2
    _complete_task(factory, "plr_main", ts=500, task_type="DRINK")
    page2 = client.get(
        f"/characters/plr_main/diary?limit=2&cursor={page1['next_cursor']}").json()
    assert len(page2["items"]) == 1
    assert page2["items"][0]["id"] not in first_ids
    assert page2["next_cursor"] is None
    all_ids = first_ids + [page2["items"][0]["id"]]
    assert len(set(all_ids)) == 3
    sample = page1["items"][0]
    assert set(sample) == {"id", "kind", "game_timestamp", "title", "body"}
    assert sample["title"] and ("еда" in sample["body"] or "питьё" in sample["body"])
    # missing source row is skipped, never invented
    with factory() as s:
        s.add(DiaryEntry(
            world_id=wid, character_id="plr_main", kind="character_moved",
            source_type="event", source_id=999999, game_timestamp=999,
        ))
        s.commit()
    full = client.get("/characters/plr_main/diary?limit=100").json()["items"]
    assert len(full) == 4
    assert all(item["kind"] == "task_completed" for item in full)
    # kind filter
    only_failed = client.get(
        "/characters/plr_main/diary?kind=task_failed").json()
    assert only_failed["items"] == [] and only_failed["next_cursor"] is None
    assert client.get(
        "/characters/plr_main/diary?kind=task_failed&limit=100").status_code == 200


def test_diary_api_event_text_rendered_once(env, monkeypatch):
    factory, wid = env["factory"], env["wid"]
    client = env["client"]
    with factory() as s:
        event_id = log_event(
            s, wid, 700, EventType.CREATURE_INTERACTED,
            actor_id="plr_main", payload={"action": "pet", "name": "Эксила"})
        s.commit()
    calls = []
    from app.events import texts
    real = texts.render_event_texts

    def counted(session, events):
        calls.append([e.id for e in events])
        return real(session, events)

    monkeypatch.setattr(texts, "render_event_texts", counted)
    r = client.get("/characters/plr_main/diary?kind=creature_interacted")
    assert r.status_code == 200
    data = r.json()
    assert len(calls) == 1 and calls[0] == [event_id]
    assert len(data["items"]) == 1
    assert "Эксила" in data["items"][0]["body"]


# ---------- letters ----------

def _message(factory, wid, from_id, to_id, body, *, ts=10, read_at=None,
             is_auto_reply=False):
    with factory() as s:
        msg = Message(
            world_id=wid, from_character_id=from_id,
            to_character_id=to_id, body=body, created_at=ts,
            read_at=read_at, is_auto_reply=is_auto_reply,
        )
        s.add(msg)
        s.flush()
        s.commit()
        return msg.id


def test_inbox_read_only_unread_count_over_100_and_provenance(env):
    factory, wid = env["factory"], env["wid"]
    # 105 unread incoming: inbox window is newest 100, unread_count is ALL 105
    with factory() as s:
        s.add_all([
            Message(world_id=wid, from_character_id="npc_anna",
                    to_character_id="plr_main", body=f"m{i}",
                    created_at=i,
                    is_auto_reply=(None if i == 104 else (i == 103)))
            for i in range(105)
        ])
        s.commit()
    r = env["client"].get("/messages")
    assert r.status_code == 200
    data = r.json()
    assert len(data["messages"]) == 100
    assert data["unread_count"] == 105
    assert data["unread_marked"] == 0
    # default GET never mutates read state
    with factory() as s:
        assert s.query(Message).filter_by(
            to_character_id="plr_main", read_at=None).count() == 105
    # provenance distinguishable (authored False / auto True / unknown None)
    r2 = env["client"].get("/messages").json()
    by_id = {m["id"]: m for m in r2["messages"]}
    assert any(m["is_auto_reply"] is None for m in by_id.values())
    assert any(m["is_auto_reply"] is True for m in by_id.values())
    assert any(m["is_auto_reply"] is False for m in by_id.values())
    # send via POST /messages preserves receipts + writes provenance flags
    with factory() as s:
        rel_a, rel_b = sorted(["plr_main", "npc_anna"])
        s.add(Relationship(world_id=wid, character_a=rel_a, character_b=rel_b,
                           updated_at=0))
        s.commit()
    sent = env["client"].post("/messages", json={
        "to_character_id": "npc_anna", "body": "Привет"})
    assert sent.status_code == 200, sent.text
    inbox = env["client"].get("/messages").json()
    auto = [m for m in inbox["messages"] if m["body"].startswith("Привет")]
    assert auto and auto[0]["is_auto_reply"] is True
    with factory() as s:
        own = s.query(Message).filter_by(
            to_character_id="npc_anna", body="Привет").one()
        assert own.is_auto_reply is False


def test_legacy_mark_read_true_preserved(env):
    factory, wid = env["factory"], env["wid"]
    for i in range(3):
        _message(factory, wid, "npc_anna", "plr_main", f"old{i}", ts=i)
    r = env["client"].get("/messages?mark_read=true")
    assert r.status_code == 200
    data = r.json()
    assert data["unread_marked"] == 3
    assert data["unread_count"] == 0
    with factory() as s:
        assert s.query(Message).filter_by(
            to_character_id="plr_main", read_at=None).count() == 0


def test_mark_read_id_scoped_idempotent_and_post_capture_arrival(env):
    factory, wid = env["factory"], env["wid"]
    unread_ids = [
        _message(factory, wid, "npc_anna", "plr_main", f"u{i}", ts=i)
        for i in range(3)
    ]
    read_id = _message(factory, wid, "npc_anna", "plr_main", "already",
                       ts=5, read_at=77)
    foreign_id = _message(factory, wid, "npc_anna", "plr_foreign", "foreign",
                          ts=6)
    # capture displayed inbox ids
    displayed = [m["id"] for m in env["client"].get("/messages").json()["messages"]]
    assert set(unread_ids) <= set(displayed)
    # a new letter arrives AFTER capture -> stays unread
    arrival_id = _message(factory, wid, "npc_anna", "plr_main", "arrival", ts=99)
    ids = [unread_ids[0], unread_ids[0], unread_ids[1], foreign_id, read_id]
    r = env["client"].post("/messages/mark-read", json={"ids": ids})
    assert r.status_code == 200, r.text
    assert r.json() == {"marked": 2, "unread_count": 2}  # third displayed + arrival
    with factory() as s:
        assert s.get(Message, unread_ids[0]).read_at is not None
        assert s.get(Message, unread_ids[1]).read_at is not None
        assert s.get(Message, unread_ids[2]).read_at is None
        assert s.get(Message, foreign_id).read_at is None
        assert s.get(Message, read_id).read_at == 77
        assert s.get(Message, arrival_id).read_at is None
    # idempotent repeat
    r2 = env["client"].post("/messages/mark-read", json={"ids": ids})
    assert r2.json() == {"marked": 0, "unread_count": 2}
    # validation
    assert env["client"].post("/messages/mark-read", json={"ids": []}).status_code == 422
    assert env["client"].post("/messages/mark-read", json={
        "ids": list(range(1, 102))}).status_code == 422
    assert env["client"].post("/messages/mark-read", json={
        "ids": [0]}).status_code == 422
    with factory() as s:
        s.execute(update(Message).where(Message.id == arrival_id)
                  .values(read_at=None))
        s.commit()


def test_account_deletion_cascades_diary_entries(env):
    factory = env["factory"]
    _complete_task(factory, "plr_main", ts=10)
    _complete_task(factory, "plr_foreign", ts=11)
    with factory() as s:
        assert s.query(DiaryEntry).filter_by(character_id="plr_main").count() == 1
        assert s.query(DiaryEntry).filter_by(character_id="plr_foreign").count() == 1
    r = env["client"].post("/auth/account/delete",
                           json={"confirm": "diary_owner"})
    assert r.status_code == 200, r.text
    with factory() as s:
        assert s.get(Character, "plr_main") is None
        assert s.query(DiaryEntry).filter_by(character_id="plr_main").count() == 0
        # other user's diary survives
        assert s.query(DiaryEntry).filter_by(character_id="plr_foreign").count() == 1
