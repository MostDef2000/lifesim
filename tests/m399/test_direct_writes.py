"""#399 PR4 A2b-2a — flag-ON fence for the DIRECT ``POST /wear`` route (RED).

Contract this module pins (expected production shape, flag-gated):

* With ``world.presence_authority_enabled`` ON, ``POST /wear`` is an
  authoritative direct-write adapter on the same fence+receipt contract as
  ``POST /actions`` (A2a) and the A2b-1 command routes: the payload carries
  the caller's live fencing epoch (``expected_epoch``, the
  ``authority_epoch`` issued by ``POST /presence/join``) and a stable
  ``idempotency_key``.
* A direct wear with NO joined presence lease is rejected with 409 and the
  item state is unchanged.
* With a live lease the item is toggled exactly once and the outcome is
  recorded in ``CharacterCommandReceipt``; a retry with the same key replays
  the recorded outcome instead of toggling the item back.
* A stale ``expected_epoch`` (lease re-issued after leave/rejoin) is
  rejected with 409 ``PRESENCE_STALE`` and no mutation.
* Flag OFF keeps the legacy behaviour byte-for-byte: no fence fields
  required, no receipt written.

These tests intentionally fail against the pre-A2b-2a tree: ``/wear``
ignores ``expected_epoch``/``idempotency_key``, toggles without any presence
lease and writes no receipt. They are expected RED until the production
fence lands. They reuse the ``arbiter_env`` fixture (real file-backed
SQLite WAL, deterministic clock, flag ON) and the shared auth helpers;
nothing mocks away authority behaviour.

A2b-2b/2c extend the same fence contract to two more direct writers:

* ``POST /market/offers/{offer_id}/buy`` is fenced exactly like ``/wear``:
  flag ON without a joined lease → 409 with the ledger/ownership untouched;
  joined → one purchase + one receipt; same-key retry replays instead of
  buying again; stale epoch → 409 ``PRESENCE_STALE``; flag OFF legacy.
* The dialogue external call (C11) must run OUTSIDE the SQLite writer
  transaction: while the LLM transport is blocked another connection can
  take ``BEGIN IMMEDIATE`` (and a presence revocation can commit), and a
  revocation that lands during the call means no reply, no relationship
  effect and no success receipt is committed.
"""

from __future__ import annotations

import json
import sqlite3
import threading

from sqlalchemy.exc import OperationalError
from tests.helpers import auth_client
from tests.m399.test_arbiter import arbiter_env
from tests.m399.test_command_adapter_routes import _seed_wearable, _worn_state

from app.api import ticker
from app.api.app import create_app
from app.db.models import (
    Account,
    CharacterCommandReceipt,
    DialogueMessage,
    DialogueSession,
    MarketOffer,
    Relationship,
    WorldClock,
    WorldObject,
)
from app.presence import lease as lease_module
from app.presence.lease import PRESENCE_STALE, PRESENCE_UNAVAILABLE, serialized

# Re-export the imported fixture so ruff treats it as a re-export (not an
# unused import / redefinition) — same pattern as test_command_adapter.py.
__all__ = ["arbiter_env"]

_TAB = "tab-a"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _publish_generation(env) -> str:
    """Flock-owner simulation: run the exact production publish path (B2)."""
    return ticker._publish_runtime_generation(env.settings, env.factory)


def _app_client(env, settings=None):
    settings = settings or env.settings
    app = create_app(settings, env.factory)
    return app, auth_client(app, settings, env.owner)


def _flag_off_settings(env):
    return env.settings.model_copy(update={
        "world": env.settings.world.model_copy(
            update={"presence_authority_enabled": False}
        ),
    })


def _join(client, character_id: str) -> int:
    response = client.post("/presence/join", json={
        "character_id": character_id,
        "client_instance_id": _TAB,
    })
    assert response.status_code == 200, response.text
    return response.json()["authority_epoch"]


def _leave(client, character_id: str, epoch: int) -> None:
    response = client.post("/presence/leave", json={
        "character_id": character_id,
        "client_instance_id": _TAB,
        "authority_epoch": epoch,
    })
    assert response.status_code == 200, response.text


def _wear_body(object_id: int, epoch: int, key: str) -> dict:
    return {
        "object_id": object_id,
        "expected_epoch": epoch,
        "idempotency_key": key,
    }


def _receipts(env):
    with env.factory() as session:
        return (
            session.query(CharacterCommandReceipt)
            .filter_by(character_id=env.character_id)
            .all()
        )


def _receipts_for_key(env, key: str):
    return [r for r in _receipts(env) if r.idempotency_key == key]


# ---------------------------------------------------------------------------
# POST /wear under the flag
# ---------------------------------------------------------------------------

def test_wear_flag_on_without_join_rejected_without_mutation(arbiter_env):
    env = arbiter_env
    obj_id = _seed_wearable(env, "jacket", worn=False)
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        response = client.post("/wear", json=_wear_body(obj_id, 1, "wear-no-lease"))
    finally:
        client.close()

    assert response.status_code == 409, response.text
    assert response.json()["detail"] in {PRESENCE_STALE, PRESENCE_UNAVAILABLE}
    assert _worn_state(env, obj_id) is False, (
        "a direct wear without a presence lease must not mutate the item"
    )
    assert _receipts(env) == []


def test_wear_flag_on_joined_fence_succeeds_and_records_receipt(arbiter_env):
    env = arbiter_env
    obj_id = _seed_wearable(env, "jacket", worn=False)
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        response = client.post("/wear", json=_wear_body(obj_id, epoch, "wear-1"))
    finally:
        client.close()

    assert response.status_code in (200, 201), response.text
    assert _worn_state(env, obj_id) is True
    assert len(_receipts_for_key(env, "wear-1")) == 1, (
        "accepted wear must record exactly one receipt"
    )


def test_wear_flag_on_same_key_retry_toggles_once(arbiter_env):
    env = arbiter_env
    obj_id = _seed_wearable(env, "jacket", worn=False)
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        first = client.post("/wear", json=_wear_body(obj_id, epoch, "wear-retry"))
        second = client.post("/wear", json=_wear_body(obj_id, epoch, "wear-retry"))
    finally:
        client.close()

    assert first.status_code in (200, 201), first.text
    assert second.status_code in (200, 201), second.text
    assert _worn_state(env, obj_id) is True, (
        "same-key retry must not toggle the item back"
    )
    assert len(_receipts_for_key(env, "wear-retry")) == 1, (
        "exactly one receipt for the wear command key"
    )


def test_wear_flag_on_stale_epoch_rejected_without_mutation(arbiter_env):
    env = arbiter_env
    obj_id = _seed_wearable(env, "jacket", worn=False)
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        first_epoch = _join(client, env.character_id)
        _leave(client, env.character_id, first_epoch)
        # Rejoin bumps the lease epoch, so first_epoch is now stale.
        _join(client, env.character_id)
        stale = client.post("/wear", json=_wear_body(obj_id, first_epoch, "wear-stale"))
    finally:
        client.close()

    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"] == PRESENCE_STALE
    assert _worn_state(env, obj_id) is False
    assert _receipts_for_key(env, "wear-stale") == []


# ---------------------------------------------------------------------------
# Flag OFF control
# ---------------------------------------------------------------------------

def test_wear_flag_off_legacy_behavior_unchanged(arbiter_env):
    env = arbiter_env
    obj_id = _seed_wearable(env, "jacket", worn=False)
    app, client = _app_client(env, _flag_off_settings(env))
    try:
        response = client.post("/wear", json={"object_id": obj_id})
    finally:
        client.close()

    assert response.status_code == 200, response.text
    assert response.json()["worn"] is True
    assert _worn_state(env, obj_id) is True
    assert _receipts(env) == [], "legacy path must not write a receipt"


# ---------------------------------------------------------------------------
# POST /market/offers/{id}/buy under the flag (A2b-2b)
# ---------------------------------------------------------------------------

_PRICE = 30
_START_BALANCE = 100


def _character_account(session, env, owner_id: str, balance: int) -> Account:
    acc = (
        session.query(Account)
        .filter_by(owner_type="character", owner_id=owner_id)
        .first()
    )
    if acc is None:
        acc = Account(
            id=f"acc_{owner_id}", world_id=env.world_id,
            owner_type="character", owner_id=owner_id,
            balance=balance, created_at=0,
        )
        session.add(acc)
    else:
        acc.balance = balance
    return acc


def _seed_market(env, *, price: int = _PRICE, balance: int = _START_BALANCE):
    """Buyer (owner-a) with funds, seller (npc-a) with one active offer."""
    with env.factory() as session:
        _character_account(session, env, env.character_id, balance)
        _character_account(session, env, env.npc_id, 0)
        item = WorldObject(
            world_id=env.world_id,
            object_type="jacket",
            owner_character_id=env.npc_id,
            location_id=1,
            quantity=1,
            object_metadata="{}",
        )
        session.add(item)
        session.flush()
        offer = MarketOffer(
            world_id=env.world_id,
            seller_character_id=env.npc_id,
            object_id=item.id,
            price=price,
            status="active",
            created_at=0,
        )
        session.add(offer)
        session.commit()
        return offer.id, item.id


def _market_state(env, offer_id: int, object_id: int):
    with env.factory() as session:
        offer = session.get(MarketOffer, offer_id)
        item = session.get(WorldObject, object_id)
        buyer = (
            session.query(Account)
            .filter_by(owner_type="character", owner_id=env.character_id)
            .one()
        )
        return offer.status, item.owner_character_id, buyer.balance


def _buy(client, offer_id: int, body: dict):
    return client.post(f"/market/offers/{offer_id}/buy", json=body)


def test_market_buy_flag_on_without_join_rejected_without_mutation(arbiter_env):
    env = arbiter_env
    offer_id, object_id = _seed_market(env)
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        response = _buy(client, offer_id, {})
    finally:
        client.close()

    assert response.status_code == 409, response.text
    status, owner, balance = _market_state(env, offer_id, object_id)
    assert status == "active", "an unfenced buy must not close the offer"
    assert owner == env.npc_id, "an unfenced buy must not move the item"
    assert balance == _START_BALANCE, "an unfenced buy must not move money"
    assert _receipts(env) == []


def test_market_buy_flag_on_joined_fence_succeeds_once(arbiter_env):
    env = arbiter_env
    offer_id, object_id = _seed_market(env)
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        response = _buy(client, offer_id, {
            "expected_epoch": epoch, "idempotency_key": "buy-1",
        })
    finally:
        client.close()

    assert response.status_code in (200, 201), response.text
    status, owner, balance = _market_state(env, offer_id, object_id)
    assert status == "sold"
    assert owner == env.character_id
    assert balance == _START_BALANCE - _PRICE
    assert len(_receipts_for_key(env, "buy-1")) == 1, (
        "accepted buy must record exactly one receipt"
    )


def test_market_buy_flag_on_same_key_retry_does_not_buy_twice(arbiter_env):
    env = arbiter_env
    offer_id, object_id = _seed_market(env)
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        epoch = _join(client, env.character_id)
        body = {"expected_epoch": epoch, "idempotency_key": "buy-retry"}
        first = _buy(client, offer_id, body)
        second = _buy(client, offer_id, body)
    finally:
        client.close()

    assert first.status_code in (200, 201), first.text
    assert second.status_code in (200, 201), (
        f"same-key retry must replay the recorded outcome: {second.text}"
    )
    status, owner, balance = _market_state(env, offer_id, object_id)
    assert status == "sold"
    assert owner == env.character_id
    assert balance == _START_BALANCE - _PRICE, (
        "same-key retry must not charge the buyer twice"
    )
    assert len(_receipts_for_key(env, "buy-retry")) == 1


def test_market_buy_flag_on_stale_epoch_rejected_without_mutation(arbiter_env):
    env = arbiter_env
    offer_id, object_id = _seed_market(env)
    _publish_generation(env)
    app, client = _app_client(env)
    try:
        first_epoch = _join(client, env.character_id)
        _leave(client, env.character_id, first_epoch)
        # Rejoin bumps the lease epoch, so first_epoch is now stale.
        _join(client, env.character_id)
        stale = _buy(client, offer_id, {
            "expected_epoch": first_epoch, "idempotency_key": "buy-stale",
        })
    finally:
        client.close()

    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"] == PRESENCE_STALE
    status, owner, balance = _market_state(env, offer_id, object_id)
    assert status == "active"
    assert owner == env.npc_id
    assert balance == _START_BALANCE
    assert _receipts_for_key(env, "buy-stale") == []


def test_market_buy_flag_off_legacy_behavior_unchanged(arbiter_env):
    env = arbiter_env
    offer_id, object_id = _seed_market(env)
    app, client = _app_client(env, _flag_off_settings(env))
    try:
        response = _buy(client, offer_id, {})
    finally:
        client.close()

    assert response.status_code == 200, response.text
    status, owner, balance = _market_state(env, offer_id, object_id)
    assert status == "sold"
    assert owner == env.character_id
    assert balance == _START_BALANCE - _PRICE
    assert _receipts(env) == [], "legacy path must not write a receipt"


# ---------------------------------------------------------------------------
# Dialogue external call (C11): the LLM transport runs outside the writer lock
# ---------------------------------------------------------------------------

_BLOCKED_REPLY = "blocked transport reply"


class _BlockingTransport:
    """LLM transport that parks inside ``complete`` until the test releases it."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def complete(self, prompt, schema_hint, *, max_chars=None):
        self.entered.set()
        if not self.release.wait(timeout=10):
            raise TimeoutError("test transport was never released")
        return json.dumps({"reply": _BLOCKED_REPLY})


def _llm_on_settings(env):
    return env.settings.model_copy(update={
        "llm": env.settings.llm.model_copy(
            update={"enabled": True, "transport": "stub"}
        ),
    })


def _seed_dialogue_session(env, session_id: str) -> None:
    with env.factory() as session:
        session.add(DialogueSession(
            id=session_id,
            world_id=env.world_id,
            user_id=env.owner.id,
            character_id=env.character_id,
            npc_id=env.npc_id,
            location_id=1,
            started_at=0,
            ended_at=None,
            context={},
        ))
        session.commit()


def _post_in_thread(client, url: str, body: dict):
    result: dict = {}

    def run() -> None:
        try:
            result["response"] = client.post(url, json=body)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the caller
            result["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, result


def _writer_lock_free(env) -> bool:
    """Can a second connection take SQLite's write lock right now?"""
    conn = sqlite3.connect(env.settings.persistence.db_path, timeout=0.1)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def _revoke_presence(env, runtime_generation: str) -> bool:
    """Presence leave in a serialized transaction with a short busy timeout.

    Same production ``lease.leave`` the ``/presence/leave`` route runs; the
    100 ms busy timeout makes a held writer lock fail fast instead of waiting
    out the app engine's 15 s connect timeout.
    """

    with env.factory() as session:
        # busy_timeout is a per-connection pragma; drop the read transaction
        # opened by session.connection() before serialized() requires a fresh
        # session.
        session.connection().exec_driver_sql("PRAGMA busy_timeout = 100")
        session.rollback()
        try:
            with serialized(session):
                clock = (
                    session.query(WorldClock)
                    .filter_by(world_id=env.world_id)
                    .first()
                )
                game_timestamp = (
                    int(clock.game_timestamp) if clock is not None else 0
                )
                lease_module.leave(
                    session,
                    character_id=env.character_id,
                    owner_id=env.owner_id,
                    session_generation=env.owner.session_generation,
                    client_instance_id=_TAB,
                    runtime_generation=runtime_generation,
                    game_timestamp=game_timestamp,
                    event_cursor=game_timestamp // 10,
                )
            session.commit()
            return True
        except OperationalError:
            session.rollback()
            return False


def _npc_replies(env, session_id: str):
    with env.factory() as session:
        return (
            session.query(DialogueMessage)
            .filter_by(session_id=session_id, sender="npc")
            .all()
        )


def _relationships(env):
    with env.factory() as session:
        return session.query(Relationship).filter_by(world_id=env.world_id).all()


def test_dialogue_transport_does_not_hold_writer_lock(arbiter_env, monkeypatch):
    env = arbiter_env
    _publish_generation(env)
    _seed_dialogue_session(env, "dlg-lock")
    transport = _BlockingTransport()
    monkeypatch.setattr("app.ai.transports.build_transport", lambda llm: transport)
    app, client = _app_client(env, _llm_on_settings(env))
    try:
        epoch = _join(client, env.character_id)
        thread, result = _post_in_thread(client, "/dialogue/dlg-lock/message", {
            "content": "Привет",
            "expected_epoch": epoch,
            "idempotency_key": "dlg-lock",
        })
        try:
            assert transport.entered.wait(timeout=10), (
                "the LLM transport was never reached"
            )
            assert _writer_lock_free(env), (
                "the dialogue request holds the SQLite writer lock while the "
                "external LLM call is in flight"
            )
        finally:
            transport.release.set()
            thread.join(timeout=10)
        assert "error" not in result, result.get("error")
        response = result["response"]
        assert response.status_code == 200, response.text
        replies = _npc_replies(env, "dlg-lock")
        assert [m.content for m in replies] == [_BLOCKED_REPLY], (
            "the reply must commit once the transport returns"
        )
    finally:
        client.close()


def test_dialogue_revoked_during_transport_commits_nothing(
    arbiter_env, monkeypatch,
):
    env = arbiter_env
    generation = _publish_generation(env)
    _seed_dialogue_session(env, "dlg-revoke")
    transport = _BlockingTransport()
    monkeypatch.setattr("app.ai.transports.build_transport", lambda llm: transport)
    app, client = _app_client(env, _llm_on_settings(env))
    try:
        epoch = _join(client, env.character_id)
        thread, result = _post_in_thread(
            client, "/dialogue/dlg-revoke/message", {
                "content": "Привет",
                "expected_epoch": epoch,
                "idempotency_key": "dlg-revoke",
            },
        )
        try:
            assert transport.entered.wait(timeout=10), (
                "the LLM transport was never reached"
            )
            assert _revoke_presence(env, generation), (
                "presence revocation must complete while the LLM call is in "
                "flight (no writer lock held)"
            )
        finally:
            transport.release.set()
            thread.join(timeout=10)
        assert "error" not in result, result.get("error")
        response = result["response"]
        assert response.status_code == 409, (
            f"a revoked lease must reject the reply commit: {response.text}"
        )
        assert _npc_replies(env, "dlg-revoke") == [], (
            "no reply message may commit after revocation"
        )
        assert _relationships(env) == [], "no relationship effect after revocation"
        assert _receipts_for_key(env, "dlg-revoke") == [], (
            "no success receipt may commit after revocation"
        )
    finally:
        client.close()
