"""#478 PR-7b — meeting: local chat, reminders, player letter auto-reply fix.

Real file-backed SQLite, HTTP-level through the real app. Covers the
approved contract:
- chat_messages + reminders schema (additive; table pins updated in
  tests/db/test_bootstrap.py + tests/m186/test_partnership.py);
- local chat GET/POST /locations/{loc_id}/chat — co-location enforced
  server-side (GET and POST remote 403), forged body sender/location
  ignored (sender = session character), foreign-world location 404,
  pagination cursor + limit validation (422), trimmed body 1..2000 (422),
  Idempotency-Key receipt replay returns one message id, no world events;
- player letter (recipient.user_id is not None) records ONLY the letter —
  no fabricated auto-reply; NPC recipient keeps the deterministic reply;
- reminders: CRUD owner scope (404 missing/wrong-world, 403 foreign,
  delivered delete → 409), due equality/past/future, atomic exactly-once
  claim (concurrent claims disjoint), same-key replay same claimed set,
  arrival-after-claim stays pending, admin pause freezes naturally,
  game clock unchanged by reminder ops, account-deletion cascade.
"""

from __future__ import annotations

import threading
import uuid

import pytest
from sqlalchemy import inspect as sqla_inspect
from sqlalchemy.orm import sessionmaker

from app.api.app import create_app
from app.config.config import load_config
from app.db.models import (
    Character,
    ChatMessage,
    Location,
    Message,
    Reminder,
    User,
    World,
    WorldClock,
    WorldEvent,
    bootstrap,
    create_engine_factory,
)
from tests.helpers import auth_client, make_user

SETTINGS = None


def setup_module(module):
    global SETTINGS
    SETTINGS = load_config("config/default.yaml")


def _idem_header():
    return {"Idempotency-Key": str(uuid.uuid4())}


def _set_clock(factory, wid, *, ts=None, paused=None):
    with factory() as s:
        clock = s.query(WorldClock).filter_by(world_id=wid).first()
        if ts is not None:
            clock.game_timestamp = ts
        if paused is not None:
            clock.is_paused = paused
        s.commit()


def _clock(factory, wid):
    with factory() as s:
        clock = s.query(WorldClock).filter_by(world_id=wid).first()
        return int(clock.game_timestamp), bool(clock.is_paused)


@pytest.fixture()
def env(tmp_path):
    settings = SETTINGS.model_copy(update={
        "persistence": SETTINGS.persistence.model_copy(
            update={"db_path": str(tmp_path / "meeting.db")}
        ),
    })
    engine = create_engine_factory(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    wid = settings.world.world_id
    with factory() as s:
        bootstrap(engine, settings, seed=42)
        owner = make_user(s, "meet_owner", "mo@example.com")
        other = make_user(s, "meet_other", "mt@example.com")
        loc = Location(world_id=wid, type="settlement", name="Деревня",
                       access_level="public")
        loc2 = Location(world_id=wid, type="shop", name="Лавка",
                        access_level="public")
        foreign_world = World(
            id="other_world", seed=7, start_real="2026-01-01T00:00:00Z",
            config_sha256="x")
        s.add_all([loc, loc2, foreign_world])
        s.flush()
        foreign_loc = Location(world_id="other_world", type="settlement",
                               name="Чужой берег", access_level="public")
        s.add(foreign_loc)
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
            "foreign_loc_id": foreign_loc.id,
        }
    app = create_app(settings, factory)
    client = auth_client(app, settings, owner)
    foreign_client = auth_client(app, settings, other)
    return {
        "settings": settings, "engine": engine, "factory": factory,
        "wid": wid, "app": app, "client": client,
        "foreign_client": foreign_client, **ids,
    }


def _move(factory, cid, loc_id):
    with factory() as s:
        ch = s.get(Character, cid)
        ch.location_id = loc_id
        s.commit()


# ---------- schema ----------

def test_schema_additive_tables_and_unchanged_meta(env):
    names = set(sqla_inspect(env["engine"]).get_table_names())
    assert "chat_messages" in names and "reminders" in names
    assert len(names) == 63
    with env["factory"]() as s:
        from sqlalchemy import text

        version = s.execute(
            text("SELECT value FROM schema_meta WHERE key='version'")
        ).scalar()
    assert version == "0.15.0"


# ---------- local chat ----------

def test_local_chat_co_location_get_and_post_denied_remote(env):
    client, loc2 = env["client"], env["loc2_id"]
    _move(env["factory"], env["main_id"], loc2)
    r = client.get(f"/locations/{env['loc_id']}/chat")
    assert r.status_code == 403, r.text
    r = client.post(f"/locations/{env['loc_id']}/chat",
                    json={"body": "привет"}, headers=_idem_header())
    assert r.status_code == 403, r.text
    # co-located at loc2 works for its own channel
    r = client.post(f"/locations/{loc2}/chat",
                    json={"body": "  на месте  "}, headers=_idem_header())
    assert r.status_code == 201, r.text
    mid = r.json()["message_id"]
    got = client.get(f"/locations/{loc2}/chat")
    assert got.status_code == 200
    assert [m["id"] for m in got.json()["messages"]] == [mid]
    assert got.json()["messages"][0]["body"] == "на месте"
    assert got.json()["messages"][0]["sender_character_id"] == env["main_id"]


def test_local_chat_forged_body_fields_ignored_and_foreign_world_404(env):
    client = env["client"]
    r = client.post(f"/locations/{env['loc_id']}/chat", json={
        "body": "чужое имя", "sender_character_id": env["foreign_id"],
        "location_id": env["loc2_id"], "world_id": "other_world",
    }, headers=_idem_header())
    assert r.status_code == 201, r.text
    with env["factory"]() as s:
        row = s.get(ChatMessage, r.json()["message_id"])
        assert row.sender_character_id == env["main_id"]
        assert row.location_id == env["loc_id"]
        assert row.world_id == env["wid"]
    # foreign-world location is 404 for GET and POST
    assert client.get(f"/locations/{env['foreign_loc_id']}/chat").status_code == 404
    r = client.post(f"/locations/{env['foreign_loc_id']}/chat",
                    json={"body": "x"}, headers=_idem_header())
    assert r.status_code == 404, r.text
    # missing location also 404
    assert client.get("/locations/99999/chat").status_code == 404


def test_local_chat_validation_limits(env):
    client = env["client"]
    loc = env["loc_id"]
    for bad in ("", "   ", "x" * 2001):
        r = client.post(f"/locations/{loc}/chat", json={"body": bad},
                        headers=_idem_header())
        assert r.status_code == 422, (len(bad), r.status_code)
    ok = client.post(f"/locations/{loc}/chat", json={"body": "x" * 2000},
                     headers=_idem_header())
    assert ok.status_code == 201
    for query in ("?limit=0", "?limit=101"):
        assert client.get(f"/locations/{loc}/chat{query}").status_code == 422
    assert client.get(f"/locations/{loc}/chat?cursor=-1").status_code == 422
    assert client.get(f"/locations/{loc}/chat?limit=abc").status_code == 422


def test_local_chat_pagination_cursor(env):
    client, factory, loc = env["client"], env["factory"], env["loc_id"]
    with factory() as s:
        for i in range(60):
            s.add(ChatMessage(
                world_id=env["wid"], location_id=loc,
                sender_character_id=env["main_id"], body=f"m{i}",
                game_timestamp=i,
            ))
        s.commit()
    r = client.get(f"/locations/{loc}/chat")
    assert r.status_code == 200
    data = r.json()
    msgs = data["messages"]
    assert len(msgs) == 50
    assert [m["body"] for m in msgs] == [f"m{i}" for i in range(10, 60)]
    assert msgs == sorted(msgs, key=lambda m: m["id"])
    cursor = data["next_cursor"]
    assert cursor == msgs[-1]["id"]
    with factory() as s:
        for i in range(60, 65):
            s.add(ChatMessage(
                world_id=env["wid"], location_id=loc,
                sender_character_id=env["foreign_id"], body=f"m{i}",
                game_timestamp=i,
            ))
        s.commit()
    nxt = client.get(f"/locations/{loc}/chat?cursor={cursor}&limit=3").json()
    assert [m["body"] for m in nxt["messages"]] == ["m60", "m61", "m62"]
    assert nxt["next_cursor"] == nxt["messages"][-1]["id"]
    rest = client.get(f"/locations/{loc}/chat?cursor={nxt['next_cursor']}&limit=100").json()
    assert [m["body"] for m in rest["messages"]] == ["m63", "m64"]
    assert rest["next_cursor"] == rest["messages"][-1]["id"]
    empty = client.get(f"/locations/{loc}/chat?cursor={rest['next_cursor']}").json()
    assert empty["messages"] == []


def test_local_chat_receipt_replay_one_message(env):
    client, factory, loc = env["client"], env["factory"], env["loc_id"]
    headers = _idem_header()
    body = {"body": "один раз"}
    r1 = client.post(f"/locations/{loc}/chat", json=body, headers=headers)
    r2 = client.post(f"/locations/{loc}/chat", json=body, headers=headers)
    assert r1.status_code == 201 and r2.status_code == 201
    assert r1.json()["message_id"] == r2.json()["message_id"]
    with factory() as s:
        rows = s.query(ChatMessage).filter_by(
            location_id=loc, body="один раз").all()
    assert len(rows) == 1
    conflict = client.post(f"/locations/{loc}/chat",
                           json={"body": "другой текст"}, headers=headers)
    assert conflict.status_code == 409
    # no world events for chat
    with factory() as s:
        assert s.query(WorldEvent).filter_by(world_id=env["wid"]).count() == 0


# ---------- player letter auto-reply fix ----------

def test_player_letter_has_no_fabricated_auto_reply_but_npc_does(env):
    client, factory = env["client"], env["factory"]
    # player recipient: record ONLY the letter
    r = client.post("/messages", json={
        "to_character_id": env["foreign_id"], "body": "письмо игроку"},
        headers=_idem_header())
    assert r.status_code == 200, r.text
    sent_id = r.json()["message_id"]
    with factory() as s:
        rows = s.query(Message).filter(
            Message.world_id == env["wid"],
            Message.body == "письмо игроку",
            Message.is_auto_reply == False,  # noqa: E712
        ).all()
        assert [m.id for m in rows] == [sent_id]
        replies = s.query(Message).filter_by(
            world_id=env["wid"], from_character_id=env["foreign_id"]).all()
        assert replies == []
    # NPC recipient keeps the deterministic auto-reply
    r = client.post("/messages", json={
        "to_character_id": env["npc_id"], "body": "письмо жителю"},
        headers=_idem_header())
    assert r.status_code == 200, r.text
    with factory() as s:
        replies = s.query(Message).filter_by(
            world_id=env["wid"], from_character_id=env["npc_id"],
            is_auto_reply=True).all()
        assert len(replies) == 1
        assert replies[0].to_character_id == env["main_id"]


# ---------- reminders ----------

def test_reminders_owner_scope_and_crud(env):
    client, foreign_client, cid = env["client"], env["foreign_client"], env["main_id"]
    r = client.post(f"/characters/{cid}/reminders",
                    json={"text": "  купить хлеб  ", "due_game_ts": 100})
    assert r.status_code == 201, r.text
    rid = r.json()["reminder_id"]
    assert r.json()["text"] == "купить хлеб"
    # validation
    assert client.post(f"/characters/{cid}/reminders",
                       json={"text": "", "due_game_ts": 1}).status_code == 422
    assert client.post(f"/characters/{cid}/reminders",
                       json={"text": "x" * 2001, "due_game_ts": 1}).status_code == 422
    assert client.post(f"/characters/{cid}/reminders",
                       json={"text": "ok", "due_game_ts": -1}).status_code == 422
    assert client.post(f"/characters/{cid}/reminders",
                       json={"text": "ok", "due_game_ts": "abc"}).status_code == 422
    # ownership
    assert client.post("/characters/missing/reminders",
                       json={"text": "x", "due_game_ts": 1}).status_code == 404
    assert foreign_client.get(f"/characters/{cid}/reminders").status_code == 403
    assert foreign_client.post(f"/characters/{cid}/reminders",
                               json={"text": "x", "due_game_ts": 1}).status_code == 403
    assert foreign_client.delete(f"/characters/{cid}/reminders/{rid}").status_code == 403
    # list pending
    lst = client.get(f"/characters/{cid}/reminders")
    assert lst.status_code == 200
    assert [p["id"] for p in lst.json()["pending"]] == [rid]
    assert lst.json()["delivered"] == []
    # delete pending
    assert client.delete(f"/characters/{cid}/reminders/{rid}").status_code == 200
    assert client.get(f"/characters/{cid}/reminders").json()["pending"] == []
    assert client.delete(f"/characters/{cid}/reminders/{rid}").status_code == 404


def test_reminders_claim_due_equality_past_future_and_pause_freeze(env):
    client, factory, cid = env["client"], env["factory"], env["main_id"]
    _set_clock(factory, env["wid"], ts=100, paused=False)
    ids = {}
    for due in (50, 100, 150):
        r = client.post(f"/characters/{cid}/reminders",
                        json={"text": f"due-{due}", "due_game_ts": due})
        ids[due] = r.json()["reminder_id"]
    # missing key → 422
    assert client.post(f"/characters/{cid}/reminders/due", json={}).status_code == 422
    headers = _idem_header()
    claimed = client.post(f"/characters/{cid}/reminders/due", json={},
                          headers=headers)
    assert claimed.status_code == 200, claimed.text
    got = claimed.json()["claimed"]
    assert [c["due_game_ts"] for c in got] == [50, 100]
    assert {c["id"] for c in got} == {ids[50], ids[100]}
    # future reminder stays pending; delivered delete → 409
    pending = client.get(f"/characters/{cid}/reminders").json()["pending"]
    assert [p["id"] for p in pending] == [ids[150]]
    assert client.delete(f"/characters/{cid}/reminders/{ids[50]}").status_code == 409
    # arrival-after-claim stays pending and is claimed by the next claim
    late = client.post(f"/characters/{cid}/reminders",
                       json={"text": "late", "due_game_ts": 100}).json()["reminder_id"]
    nxt = client.post(f"/characters/{cid}/reminders/due", json={},
                      headers=_idem_header()).json()["claimed"]
    assert [c["id"] for c in nxt] == [late]
    # pause freeze: game clock frozen at 100 → due 150 not due
    _set_clock(factory, env["wid"], paused=True)
    before_clock = _clock(factory, env["wid"])
    while_paused = client.post(f"/characters/{cid}/reminders/due", json={},
                               headers=_idem_header()).json()
    assert while_paused["claimed"] == []
    assert _clock(factory, env["wid"]) == before_clock
    # clock unchanged by all reminder ops
    assert _clock(factory, env["wid"]) == (100, True)


def test_reminders_claim_replay_same_key_same_set(env):
    client, factory, cid = env["client"], env["factory"], env["main_id"]
    _set_clock(factory, env["wid"], ts=200)
    a = client.post(f"/characters/{cid}/reminders",
                    json={"text": "a", "due_game_ts": 10}).json()["reminder_id"]
    b = client.post(f"/characters/{cid}/reminders",
                    json={"text": "b", "due_game_ts": 20}).json()["reminder_id"]
    headers = _idem_header()
    first = client.post(f"/characters/{cid}/reminders/due", json={},
                        headers=headers)
    assert first.status_code == 200
    claimed_ids = [c["id"] for c in first.json()["claimed"]]
    assert claimed_ids == [a, b]
    # a new due reminder arrives; replaying the SAME key returns the original
    # claimed set with no double claim — the new row stays pending
    c = client.post(f"/characters/{cid}/reminders",
                    json={"text": "c", "due_game_ts": 30}).json()["reminder_id"]
    replay = client.post(f"/characters/{cid}/reminders/due", json={},
                         headers=headers)
    assert replay.status_code == 200
    assert [x["id"] for x in replay.json()["claimed"]] == claimed_ids
    pending = client.get(f"/characters/{cid}/reminders").json()["pending"]
    assert [p["id"] for p in pending] == [c]
    with factory() as s:
        row = s.get(Reminder, c)
        assert row.delivered_at is None


def test_reminders_claim_concurrent_exactly_once(env):
    client, factory, cid = env["client"], env["factory"], env["main_id"]
    _set_clock(factory, env["wid"], ts=300)
    due_ids = []
    for i in range(4):
        due_ids.append(client.post(
            f"/characters/{cid}/reminders",
            json={"text": f"c{i}", "due_game_ts": 10 + i},
        ).json()["reminder_id"])

    results = []
    barrier = threading.Barrier(2)

    # the worker needs the User (owner) object from the factory
    with factory() as s:
        owner = s.get(User, env["owner_id"])

    def worker_user():
        c = auth_client(env["app"], env["settings"], owner)
        barrier.wait()
        r = c.post(f"/characters/{cid}/reminders/due", json={},
                   headers=_idem_header())
        results.append((r.status_code, r.json()))

    threads = [threading.Thread(target=worker_user) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 2
    assert all(code == 200 for code, _ in results), results
    sets = [[x["id"] for x in body["claimed"]] for _, body in results]
    flat = [i for ids in sets for i in ids]
    assert sorted(flat) == sorted(due_ids), sets
    assert len(flat) == len(set(flat)), sets  # disjoint / no double claim
    with factory() as s:
        pending = s.query(Reminder).filter_by(
            character_id=cid, delivered_at=None).all()
    assert pending == []


def test_reminder_create_receipt_replay(env):
    """#478 review: create is receipt-wrapped — same Idempotency-Key replay
    returns the SAME reminder id with ONE row; a different body with the same
    key is COMMAND_CONFLICT (409); legacy body idempotency_key works too."""
    client, factory, cid = env["client"], env["factory"], env["main_id"]
    headers = _idem_header()
    body = {"text": "повтор", "due_game_ts": 10}
    r1 = client.post(f"/characters/{cid}/reminders", json=body, headers=headers)
    r2 = client.post(f"/characters/{cid}/reminders", json=body, headers=headers)
    assert r1.status_code == 201 and r2.status_code == 201
    assert r1.json() == r2.json()
    rid = r1.json()["reminder_id"]
    with factory() as s:
        rows = s.query(Reminder).filter_by(character_id=cid, text="повтор").all()
        assert [row.id for row in rows] == [rid]
    conflict = client.post(f"/characters/{cid}/reminders",
                           json={"text": "другой", "due_game_ts": 10},
                           headers=headers)
    assert conflict.status_code == 409
    # legacy body idempotency_key path (no header)
    legacy = {"text": "тело", "due_game_ts": 12, "idempotency_key": "body-key-1"}
    r3 = client.post(f"/characters/{cid}/reminders", json=legacy)
    r4 = client.post(f"/characters/{cid}/reminders", json=legacy)
    assert r3.status_code == 201 and r4.status_code == 201
    assert r3.json() == r4.json()
    with factory() as s:
        assert s.query(Reminder).filter_by(
            character_id=cid, text="тело").count() == 1


def test_reminder_delete_vs_claim_race(env):
    """#478 review: delete runs in the writer transaction with a conditional
    DELETE WHERE delivered_at IS NULL. A concurrent claim/delete race has
    exactly one winner: (delete 200 + claimed without the row) OR
    (claim 200 with the row + delete 409); never both, never 500."""
    client, factory, cid = env["client"], env["factory"], env["main_id"]
    _set_clock(factory, env["wid"], ts=400, paused=False)
    with factory() as s:
        owner = s.get(User, env["owner_id"])
    for trial in range(6):
        r = client.post(f"/characters/{cid}/reminders",
                        json={"text": f"race-{trial}", "due_game_ts": 10})
        assert r.status_code == 201, r.text
        rid = r.json()["reminder_id"]
        barrier = threading.Barrier(2)
        results = {}

        def claim_worker():
            c = auth_client(env["app"], env["settings"], owner)
            try:
                barrier.wait()
                resp = c.post(f"/characters/{cid}/reminders/due",
                              json={}, headers=_idem_header())
                results["claim"] = (resp.status_code, resp.json())
            finally:
                c.close()

        def delete_worker():
            c = auth_client(env["app"], env["settings"], owner)
            try:
                barrier.wait()
                resp = c.delete(f"/characters/{cid}/reminders/{rid}")
                results["delete"] = (resp.status_code, resp.json())
            finally:
                c.close()

        threads = [threading.Thread(target=claim_worker),
                   threading.Thread(target=delete_worker)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        claim_status, claim_body = results["claim"]
        delete_status, _ = results["delete"]
        assert claim_status == 200, results
        claimed_ids = [x["id"] for x in claim_body["claimed"]]
        assert delete_status in (200, 409), results
        with factory() as s:
            row = s.query(Reminder).filter_by(id=rid).first()
        if delete_status == 200:
            assert rid not in claimed_ids, results
            assert row is None, results
        else:
            assert rid in claimed_ids, results
            assert row is not None and row.delivered_at is not None, results


def test_reminders_account_deletion_cascade(env):
    client, factory, cid = env["client"], env["factory"], env["main_id"]
    _set_clock(factory, env["wid"], ts=50)
    r = client.post(f"/locations/{env['loc_id']}/chat",
                    json={"body": "до удаления"}, headers=_idem_header())
    assert r.status_code == 201
    r = client.post(f"/characters/{cid}/reminders",
                    json={"text": "до удаления", "due_game_ts": 10})
    assert r.status_code == 201
    with factory() as s:
        assert s.query(ChatMessage).filter_by(sender_character_id=cid).count() == 1
        assert s.query(Reminder).filter_by(character_id=cid).count() == 1
    deleted = client.post("/auth/account/delete",
                          json={"confirm": "meet_owner"})
    assert deleted.status_code == 200, deleted.text
    with factory() as s:
        assert s.query(ChatMessage).filter_by(sender_character_id=cid).count() == 0
        assert s.query(Reminder).filter_by(character_id=cid).count() == 0
        # no other reminder rows were created by this test
        assert s.query(Reminder).count() == 0
