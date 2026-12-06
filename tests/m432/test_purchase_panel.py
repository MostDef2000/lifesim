"""#432 purchase panel in Place - RED acceptance (bounded slice).

Design of record: ``docs/design/concepts/unified-ui/358-transaction.html``
(accepted constraints, not a production asset). This module pins the
contract #432 must implement; each test is expected to fail against the
pre-#432 tree and pass only when the panel lands. No skip/xfail.

Pinned contract (the exact narrow surface this suite accepts):

* read-only preview: ``GET /places/{loc_id}/purchase-preview`` resolves the
  caller's living character and returns, for a shop location,
  ``{price, total, balance, stock}`` - integers, quantity 1, no query
  string. It mutates nothing: no balance, ownership, task or event change.
* Place panel: ``renderPlace`` mounts ``section.purchase-panel`` carrying
  ``data-state`` in ``before|accepted|active|completed|refused`` plus the
  children ``#purchase-price``, ``#purchase-total``, ``#purchase-balance``,
  ``#purchase-status`` and ``#purchase-journal``; the buy control's text
  starts with «Купить». Price/total/balance/status/journal are the only
  purchase facts - the panel never reads them from the scene image.
* state machine: ``before -> accepted -> active -> completed|refused`` is
  mapped from the REAL task lifecycle (POST /actions acceptance, then the
  authoritative task status reads). No ``active`` is fabricated between
  polls and no balance/item is shown optimistically.
* one purchase per press: a repeated press while the request is in flight
  (or while the task is accepted/active) creates exactly one task and one
  ledger transfer.
* no mode selector: the panel introduces no AUTONOMOUS/GUIDED/DIRECT
  control (#397) and never POSTs /characters/{id}/control.
* flag OFF: with no presence authority flag the panel emits zero
  ``/presence/*`` traffic (the PR4 client is flag-gated).

VM scenarios run the REAL ``backend/app/web/app.js`` through the #307
harness (``tests/m307/journey_harness.py``); API tests use the real app with
a seeded world (``auth_client``). No production code is changed.
"""

import json
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker
from tests.helpers import auth_client, make_user
from tests.m307.journey_harness import _base, _resp, facts, run_scenarios

from app.actions.lifecycle import activate, progress_tick
from app.api.app import create_app
from app.config.config import load_config
from app.db.models import (
    Account,
    Character,
    CharacterTask,
    Location,
    WorldEvent,
    bootstrap,
    create_engine_factory,
)
from app.world.seed_world import seed_world

ROOT = Path(__file__).resolve().parents[2]
APP_JS = ROOT / "backend/app/web/app.js"
SETTINGS = load_config("config/default.yaml")


# =====================================================================
# A. real-app API tests
# =====================================================================


@pytest.fixture()
def purchase_world(tmp_path):
    """Seeded world + one DIRECT player character standing at the shop."""
    settings = SETTINGS.model_copy(update={
        "persistence": SETTINGS.persistence.model_copy(
            update={"db_path": str(tmp_path / "w.db")}
        )
    })
    engine = create_engine_factory(settings)
    with sessionmaker(bind=engine)() as session:
        bootstrap(engine, settings, seed=42)
        seed_world(session, settings, settings.world.world_id)
        session.commit()
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    app = create_app(settings, factory)
    with factory() as session:
        user = make_user(session, "buyer", "buyer@example.test")
    client = auth_client(app, settings, user)
    r = client.post("/characters", json={"name": "Buyer", "sex": "F", "age": 30})
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    r = client.post(f"/characters/{cid}/control", json={"mode": "DIRECT"})
    assert r.status_code == 200, r.text
    with factory() as session:
        shop = (
            session.query(Location)
            .filter_by(world_id=settings.world.world_id, type="shop")
            .order_by(Location.id)
            .first()
        )
        assert shop is not None
        character = session.get(Character, cid)
        character.location_id = shop.id
        session.commit()
        shop_id = shop.id
    return settings, client, factory, cid, shop_id


def test_purchase_preview_reports_price_total_balance_stock_without_mutation(
    purchase_world,
):
    """RED: the preview route does not exist yet (current answer: 404)."""
    settings, client, factory, cid, shop_id = purchase_world
    wid = settings.world.world_id
    char_before = client.get(f"/characters/{cid}").json()
    inv_before = client.get(f"/characters/{cid}/inventory").json()
    with factory() as session:
        events_before = session.query(WorldEvent).filter_by(world_id=wid).count()
        tasks_before = session.query(CharacterTask).count()

    r = client.get(f"/places/{shop_id}/purchase-preview")

    assert r.status_code == 200, (
        f"GET /places/{shop_id}/purchase-preview must exist: "
        f"{r.status_code} {r.text}"
    )
    data = r.json()
    assert {"price", "total", "balance", "stock"} <= set(data), data
    assert data["price"] == settings.economy.prices["food_bread"]
    assert data["total"] == data["price"]  # quantity 1
    assert data["balance"] == char_before["balance"]
    assert data["stock"] == settings.economy.shop_stock["food_bread"]

    char_after = client.get(f"/characters/{cid}").json()
    inv_after = client.get(f"/characters/{cid}/inventory").json()
    with factory() as session:
        events_after = session.query(WorldEvent).filter_by(world_id=wid).count()
        tasks_after = session.query(CharacterTask).count()
    assert char_after["balance"] == char_before["balance"]
    assert inv_after == inv_before
    assert events_after == events_before
    assert tasks_after == tasks_before


def test_buy_item_completes_once_with_one_ledger_transfer(purchase_world):
    """Grounding: one accepted BUY_ITEM task -> one transfer, one event."""
    settings, client, factory, cid, shop_id = purchase_world
    wid = settings.world.world_id
    price = settings.economy.prices["food_bread"]
    with factory() as session:
        acc = session.query(Account).filter_by(
            owner_type="character", owner_id=cid).one()
        balance_before = acc.balance

    r = client.post("/actions", json={"character_id": cid, "action_type": "BUY_ITEM"})
    assert r.status_code == 201, r.text
    task_id = r.json()["task_id"]

    with factory() as session:
        character = session.get(Character, cid)
        activate(session, character, 0, settings)
        task = session.get(CharacterTask, task_id)
        assert task.status == "active"
        progress_tick(session, wid, task.ends_at, settings)
        session.commit()
        assert session.get(CharacterTask, task_id).status == "completed"
        acc = session.query(Account).filter_by(
            owner_type="character", owner_id=cid).one()
        assert acc.balance == balance_before - price
        purchases = (
            session.query(WorldEvent)
            .filter_by(world_id=wid, event_type="PURCHASE", actor_id=cid)
            .all()
        )
        assert len(purchases) == 1

    inv = client.get(f"/characters/{cid}/inventory").json()
    assert any(o["object_type"] == "food_bread" for o in inv)


def test_buy_item_refusal_keeps_balance_and_item(purchase_world):
    """Grounding: a refused purchase changes neither balance nor inventory."""
    settings, client, factory, cid, shop_id = purchase_world
    with factory() as session:
        acc = session.query(Account).filter_by(
            owner_type="character", owner_id=cid).one()
        acc.balance = 0
        session.commit()
    inv_before = client.get(f"/characters/{cid}/inventory").json()

    r = client.post("/actions", json={"character_id": cid, "action_type": "BUY_ITEM"})

    assert r.status_code == 422, r.text
    assert client.get(f"/characters/{cid}").json()["balance"] == 0
    assert client.get(f"/characters/{cid}/inventory").json() == inv_before


# =====================================================================
# B. VM scenarios - the real app.js through the #307 harness
# =====================================================================

USER = {"id": 1, "username": "u", "email": "e@x", "role": "player", "sessionTag": "A"}

CHAR_SHOP = {
    "id": "1", "name": "P", "location_id": 2, "needs": {},
    "control_mode": "DIRECT", "is_owner": True, "balance": 1000,
}
CHAR_SHOP_AFTER = {**CHAR_SHOP, "balance": 120}

LOC_HOME = {"id": 1, "name": "Посёлок", "type": "settlement", "x": 45, "y": 50,
            "parent_id": None, "occupants": []}
LOC_SHOP = {"id": 2, "name": "Магазин", "type": "shop", "x": 50, "y": 45,
            "parent_id": 1, "occupants": []}
CATALOG = [LOC_HOME, LOC_SHOP]
WORLD = {"id": 1, "seed": 42, "game_timestamp": 1500, "day": 2}

PREVIEW = {"price": 880, "total": 880, "balance": 1000, "stock": 3}
PREVIEW_AFTER = {**PREVIEW, "balance": 120}

ACCEPTED = {"task_id": 43201, "task_type": "BUY_ITEM", "status": "planned"}

TASK_BUY = {
    "id": 43201, "task_type": "BUY_ITEM", "status": "planned", "target_id": None,
    "source": "player", "created_at": 100, "started_at": None, "ends_at": None,
    "completed_at": None, "parameters": {"object_id": 1, "price": 880},
}
TASK_BUY_ACTIVE = {**TASK_BUY, "status": "active", "started_at": 1500,
                  "ends_at": 1510}
TASK_BUY_DONE = {**TASK_BUY, "status": "completed", "started_at": 1500,
                "ends_at": 1510, "completed_at": 1510}
TASK_BUY_FAILED = {**TASK_BUY, "status": "failed", "started_at": 1500,
                  "ends_at": 1510, "completed_at": 1510}

INV_EMPTY = []
INV_BREAD = [{"id": 77, "object_type": "food_bread", "quantity": 1,
              "location_id": 2, "condition": 100, "worn": False, "slot": None}]


def _tasks(planned=(), active=(), recent=()):
    return _resp(200, {
        "planned": list(planned),
        "active": list(active),
        "recent_terminal": list(recent),
    })


def _action(task):
    return _resp(200, {
        "task_id": task["id"], "task_type": task["task_type"],
        "status": task["status"], "source": task["source"],
        "started_at": task["started_at"], "ends_at": task["ends_at"],
    })


_TOKENS = {
    "__CHAR_SHOP__": json.dumps(CHAR_SHOP),
    "__CHAR_AFTER__": json.dumps(CHAR_SHOP_AFTER),
    "__PREVIEW__": json.dumps(PREVIEW),
    "__PREVIEW_AFTER__": json.dumps(PREVIEW_AFTER),
    "__ACCEPTED__": json.dumps(ACCEPTED),
    "__INV_EMPTY__": json.dumps(INV_EMPTY),
    "__INV_BREAD__": json.dumps(INV_BREAD),
    "__TASKS_EMPTY__": json.dumps(_tasks()),
    "__TASKS_ACTIVE__": json.dumps(_tasks(active=[TASK_BUY_ACTIVE])),
    "__TASKS_DONE__": json.dumps(_tasks(recent=[TASK_BUY_DONE])),
    "__TASKS_FAILED__": json.dumps(_tasks(recent=[TASK_BUY_FAILED])),
    "__ACTION_ACTIVE__": json.dumps(_action(TASK_BUY_ACTIVE)),
    "__ACTION_DONE__": json.dumps(_action(TASK_BUY_DONE)),
    "__ACTION_FAILED__": json.dumps(_action(TASK_BUY_FAILED)),
}


def _d(template):
    for token, value in _TOKENS.items():
        template = template.replace(token, value)
    return template


def _base_shop(char=None, tasks=None, preview=None):
    """Boot + Place read model + purchase-preview + inventory."""
    d = _base(user=USER, char=char or CHAR_SHOP, catalog=CATALOG, tasks=tasks)
    d["/places/2/purchase-preview"] = _resp(200, preview or PREVIEW)
    d["/characters/1/inventory"] = _resp(200, INV_EMPTY)
    return d


_JS = r"""
function elById(id) { return document.getElementById(id); }
function qAll(sel) { return document.querySelectorAll(sel); }
function numOf(text) {
  const m = String(text == null ? '' : text).match(/\d+/g);
  return m ? Number(m.join('')) : null;
}
function buyButton() {
  return qAll('button').find((b) => b.textContent.indexOf('Купить') === 0) || null;
}
function pressBuy() {
  const b = buyButton();
  if (!b || b.disabled) return false;
  b.click();
  return true;
}
function purchaseFacts() {
  const root = document.querySelector('.purchase-panel');
  const status = elById('purchase-status');
  const journal = elById('purchase-journal');
  const buy = buyButton();
  const upper = (root ? root.textContent : '').toUpperCase();
  const f = __facts();
  return {
    hasPanel: !!root,
    state: root ? root.getAttribute('data-state') : null,
    statusState: status ? status.getAttribute('data-state') : null,
    statusText: status ? status.textContent : null,
    price: elById('purchase-price') ? numOf(elById('purchase-price').textContent) : null,
    total: elById('purchase-total') ? numOf(elById('purchase-total').textContent) : null,
    balance: elById('purchase-balance') ? numOf(elById('purchase-balance').textContent) : null,
    hasJournal: !!journal,
    journalCount: journal ? journal.children.length : null,
    journalText: journal ? journal.textContent : null,
    hasBuy: !!buy,
    buyText: buy ? buy.textContent : null,
    buyDisabled: buy ? !!buy.disabled : null,
    hasModeSelector: ['AUTONOMOUS', 'GUIDED', 'DIRECT'].some((w) => upper.indexOf(w) >= 0),
    hasSelect: !!(root && root.querySelector('select')),
    previewGets: __net.log.filter((e) => e.url.indexOf('/places/') === 0
      && (e.opts.method || 'GET').toUpperCase() === 'GET').length,
    presenceCalls: __net.log.filter((e) => e.url.indexOf('/presence') === 0).length,
    postCount: f.postCount,
    posts: f.posts,
    nonGetHead: f.nonGetHead,
  };
}
"""


def _driver(body):
    return _JS + _d(body)


SCENARIOS = [
    # The panel mounts in Place for a shop and reads the preview only.
    {
        "name": "PANEL_MOUNTED",
        "initialHash": "#/location/2",
        "responses": _base_shop(),
        "driver": _driver(
            "await __settle(); "
            "globalThis.__result = { panel: purchaseFacts() };"
        ),
    },
    # before -> accepted -> active -> completed from REAL task status reads.
    {
        "name": "STATE_MACHINE",
        "initialHash": "#/location/2",
        "responses": {
            **_base_shop(),
            "/actions": _resp(201, ACCEPTED),
            "/actions/43201": _action(TASK_BUY),
        },
        "driver": _driver(
            "await __settle(); const before = purchaseFacts(); "
            "pressBuy(); await __settle(); const accepted = purchaseFacts(); "
            "__setResponse('/characters/1/tasks', __TASKS_ACTIVE__); "
            "__setResponse('/actions/43201', __ACTION_ACTIVE__); "
            "await __call('pollEvents'); __advance(6000); await __settle(); "
            "const active = purchaseFacts(); "
            "__setResponse('/characters/1/tasks', __TASKS_DONE__); "
            "__setResponse('/actions/43201', __ACTION_DONE__); "
            "__setResponse('/characters/1', {status:200, body: __CHAR_AFTER__}); "
            "__setResponse('/characters/1/inventory', {status:200, body: __INV_BREAD__}); "
            "__setResponse('/places/2/purchase-preview', "
            "{status:200, body: __PREVIEW_AFTER__}); "
            "await __call('pollEvents'); __advance(6000); await __settle(); "
            "const completed = purchaseFacts(); "
            "globalThis.__result = { before, accepted, active, completed };"
        ),
    },
    # A task that fails at completion: refused, balance and item unchanged.
    {
        "name": "REFUSAL",
        "initialHash": "#/location/2",
        "responses": {
            **_base_shop(),
            "/actions": _resp(201, ACCEPTED),
            "/actions/43201": _action(TASK_BUY),
        },
        "driver": _driver(
            "await __settle(); pressBuy(); await __settle(); "
            "const accepted = purchaseFacts(); "
            "__setResponse('/characters/1/tasks', __TASKS_FAILED__); "
            "__setResponse('/actions/43201', __ACTION_FAILED__); "
            "await __call('pollEvents'); __advance(6000); await __settle(); "
            "const refused = purchaseFacts(); "
            "globalThis.__result = { accepted, refused };"
        ),
    },
    # A held request + repeated presses: exactly one POST /actions.
    {
        "name": "DOUBLE_SUBMIT",
        "initialHash": "#/location/2",
        "responses": {
            **_base_shop(),
            "/actions": _resp(201, ACCEPTED),
            "/actions/43201": _action(TASK_BUY),
        },
        "driver": _driver(
            "await __settle(); __hold('/actions'); "
            "pressBuy(); await __settle(); const first = purchaseFacts(); "
            "pressBuy(); await __settle(); const second = purchaseFacts(); "
            "const held = __heldCount('/actions'); "
            "__release('/actions', {status:201, body: __ACCEPTED__}); "
            "await __settle(); const released = purchaseFacts(); "
            "pressBuy(); await __settle(); const afterAccepted = purchaseFacts(); "
            "globalThis.__result = { first, second, held, released, afterAccepted };"
        ),
    },
    # Flag OFF: panel traffic contains zero /presence/* calls.
    {
        "name": "PRESENCE_SILENT",
        "initialHash": "#/location/2",
        "responses": {
            **_base_shop(),
            "/actions": _resp(201, ACCEPTED),
            "/actions/43201": _action(TASK_BUY),
        },
        "driver": _driver(
            "await __settle(); const mounted = purchaseFacts(); "
            "pressBuy(); await __settle(); "
            "await __call('pollEvents'); __advance(6000); await __settle(); "
            "const after = purchaseFacts(); "
            "globalThis.__result = { mounted, after };"
        ),
    },
]


@pytest.fixture(scope="module")
def vm_results():
    return run_scenarios(SCENARIOS)


# ---------- static pin ----------

def test_app_js_pins_purchase_panel():
    """RED: app.js carries no purchase panel or preview call today."""
    src = APP_JS.read_text(encoding="utf-8")
    for marker in (
        "purchase-panel", "purchase-preview", "purchase-price",
        "purchase-total", "purchase-balance", "purchase-status",
        "purchase-journal",
    ):
        assert marker in src, f"app.js must define {marker!r}"


# ---------- VM acceptance ----------

def test_place_mounts_purchase_panel(vm_results):
    p = facts(vm_results, "PANEL_MOUNTED")["panel"]
    assert p["hasPanel"], "renderPlace must mount section.purchase-panel at a shop"
    assert p["state"] == "before"
    assert p["price"] == PREVIEW["price"]
    assert p["total"] == PREVIEW["total"]
    assert p["balance"] == PREVIEW["balance"]
    assert p["statusText"]
    assert p["hasJournal"] and p["journalCount"] == 0
    assert p["hasBuy"] and p["buyText"].startswith("Купить")
    assert p["previewGets"] >= 1, "the panel must read the preview endpoint"
    assert p["postCount"] == 0, "mounting the panel mutates nothing"


def test_state_machine_maps_real_task_lifecycle(vm_results):
    r = facts(vm_results, "STATE_MACHINE")
    assert r["before"]["state"] == "before"
    assert r["accepted"]["state"] == "accepted"
    assert r["accepted"]["state"] != "active", "no fabricated active after acceptance"
    assert r["active"]["state"] == "active"
    assert r["completed"]["state"] == "completed"
    # no optimistic balance: only the confirmed read changes it
    assert r["accepted"]["balance"] == 1000
    assert r["active"]["balance"] == 1000
    assert r["completed"]["balance"] == 120
    assert r["completed"]["journalCount"] >= 1


def test_refusal_keeps_balance_and_item(vm_results):
    r = facts(vm_results, "REFUSAL")
    assert r["accepted"]["state"] == "accepted"
    assert r["refused"]["state"] == "refused"
    assert r["refused"]["statusText"]
    assert r["refused"]["balance"] == 1000
    assert r["refused"]["price"] == 880


def test_double_submit_creates_one_purchase(vm_results):
    r = facts(vm_results, "DOUBLE_SUBMIT")
    assert r["held"] == 1, "a second press while in flight must send nothing"
    assert r["first"]["buyDisabled"] is True
    assert r["released"]["state"] == "accepted"
    action_posts = [p for p in r["afterAccepted"]["posts"] if p["url"] == "/actions"]
    assert len(action_posts) == 1
    assert action_posts[0]["body"]["action_type"] == "BUY_ITEM"


def test_panel_has_no_mode_selector(vm_results):
    p = facts(vm_results, "PANEL_MOUNTED")["panel"]
    assert p["hasPanel"]
    assert p["hasModeSelector"] is False
    assert p["hasSelect"] is False
    control_posts = [x for x in p["nonGetHead"] if "/control" in x["url"]]
    assert control_posts == []


def test_flag_off_panel_emits_no_presence_traffic(vm_results):
    r = facts(vm_results, "PRESENCE_SILENT")
    assert r["mounted"]["hasPanel"]
    assert r["mounted"]["presenceCalls"] == 0
    assert r["after"]["presenceCalls"] == 0, (
        "flag OFF must keep the PR4 presence client silent"
    )
