"""R1 (#499): observable game-screen behavior before the app.js split.

The scenarios execute the complete production ``backend/app/web/app.js`` in the
#307 VM harness.  They deliberately assert rendered DOM and the fetch census,
not source offsets, function counts, or comment-delimited excerpts.  The three
pilot scenarios are reused unchanged from #370 as a baseline for map,
inventory, and appearance; the additional scenarios pin the states and guards
that the old source pins could not protect during a move.
"""

import json

import pytest

from tests.m307.journey_harness import (
    CHAR1,
    USER,
    _base,
    _resp,
    run_scenarios,
)
from tests.m370.test_pilot_shell import SCENARIOS as PILOT_SCENARIOS

CHAR = {
    **CHAR1,
    "name": "P",
    "balance": 100,
    "money": 100,
    "sex": "m",
    "age": 30,
    "outfit_mode": "auto",
}
MODERATOR = {**USER, "role": "moderator"}
OUTFIT_PROMPT = "красное платье для свидания"
TEXT_ONLY_ITEM = '<img src="r1-text-only.png">'
ITEMS = [
    {
        "id": 1,
        "object_type": "jacket",
        "quantity": 1,
        "condition": 90,
        "worn": False,
        "slot": "body",
        "location_id": 1,
    },
    {
        "id": 2,
        "object_type": "food_bread",
        "quantity": 2,
        "condition": 100,
        "location_id": 1,
    },
]


def _responses(user=USER, char=CHAR, inventory=None, hold_inventory=False):
    """Boot plus the read model used by the inventory and appearance screens."""
    d = _base(user=user, char=char)
    extra = {"__hold": True} if hold_inventory else {}
    d["/characters/1/inventory"] = _resp(
        200, ITEMS if inventory is None else inventory, **extra
    )
    d["/market/offers?status=active"] = _resp(200, [])
    d["/visual/preview"] = _resp(200, {"image_base64": "Zm9v"})
    return d


_TOKENS = {
    "__CHAR__": json.dumps(CHAR),
    "__ITEMS__": json.dumps(ITEMS),
}


def _d(template):
    for token, value in _TOKENS.items():
        template = template.replace(token, value)
    return template


# The VM selector engine intentionally supports only simple selectors.  Keep
# the facts projection to those selectors; all values below are observable DOM
# or network facts, not references to production implementation details.
_JS = r"""
function screenFacts() {
  const app = document.getElementById('app');
  const nav = document.querySelector('.world-pill');
  const links = nav ? nav.querySelectorAll('a') : [];
  const active = links.filter((a) => a.getAttribute('aria-current') === 'page');
  const clocks = ['clock', 'shell-clock-mirror', 'world-clock-mirror']
    .map((id) => document.getElementById(id)).filter(Boolean);
  const buttons = document.querySelectorAll('button');
  const anchors = document.querySelectorAll('a');
  const prompt = document.getElementById('appear-outfit-prompt');
  const preview = document.querySelector('.appear-preview-img');
  const cards = document.querySelectorAll('.inv-item');
  const inputs = document.querySelectorAll('input');
  const facts = __facts();
  const previewButton = document.getElementById('appear-preview-go');
  return {
    hash: location.hash,
    text: app ? app.textContent : '',
    loading: !!document.querySelector('.game-state-loading'),
    retry: buttons.some((b) => b.textContent === 'Повторить'),
    hudCount: document.querySelectorAll('.m3-chrome').length,
    dockCount: document.querySelectorAll('.world-pill').length,
    navCount: links.length,
    active: active.map((a) => a.getAttribute('href')),
    clockText: clocks.map((c) => c.textContent),
    adminCount: anchors.filter((a) => a.getAttribute('href') === '#/admin').length,
    topbarCount: document.querySelectorAll('.topbar').length,
    hasWorld: !!document.querySelector('.world-shell'),
    hasInventory: !!document.querySelector('.inventory-game-shell'),
    hasAppearance: !!document.querySelector('.appearance-game-shell'),
    cards: cards.length,
    cardText: cards.map((c) => c.textContent),
    prompt: prompt ? prompt.value : null,
    previewDisabled: previewButton ? !!previewButton.disabled : null,
    previewHidden: preview ? preview.hidden : null,
    previewSrc: preview ? preview.src : null,
    creator: inputs.some((i) => i.getAttribute('placeholder') === 'Имя Фамилия'),
    images: document.querySelectorAll('img').map((i) => i.src || i.getAttribute('src')),
    posts: facts.posts,
    postCount: facts.postCount,
    nonGetHead: facts.nonGetHead,
    fetchCompletions: facts.fetchCompletions,
  };
}
function inventoryReads() {
  return __net.log.filter((e) => e.url === '/characters/1/inventory').length;
}
"""


def _driver(body):
    return _JS + _d(body)


# Reuse the existing #370 scenario shapes verbatim for the baseline.  The new
# scenarios below add the missing state/guard coverage rather than replacing
# these assertions with source-text counts.
BASELINE_NAMES = {"MAP_INTENT", "INVENTORY_LOCAL", "SHELL_AND_PREVIEW"}
BASELINE = [s for s in PILOT_SCENARIOS if s["name"] in BASELINE_NAMES]

SCENARIOS = BASELINE + [
    {
        "name": "R1_INVENTORY_STATES_RETRY",
        "initialHash": "#/inventory",
        "responses": _responses(hold_inventory=True),
        "driver": _driver(
            "await __settle(); const loading = screenFacts(); "
            "__release('/characters/1/inventory', {status:200, body: __ITEMS__}); "
            "await __settle(); const ready = screenFacts(); "
            "__setResponse('/characters/1/inventory', {status:200, body: []}); "
            "__setHash('#/world'); await __settle(); "
            "__setHash('#/inventory'); await __settle(); const empty = screenFacts(); "
            "__setResponse('/characters/1/inventory', "
            "{status:503, body:{detail:'offline'}}); "
            "__setHash('#/world'); await __settle(); "
            "__setHash('#/inventory'); await __settle(); const failed = screenFacts(); "
            "const failedReads = inventoryReads(); "
            "await __settle(); const noAuto = screenFacts(); "
            "const noAutoReads = inventoryReads(); "
            "__setResponse('/characters/1/inventory', {status:200, body: __ITEMS__}); "
            "__clickButton('Повторить'); await __settle(); const retried = screenFacts(); "
            "const retriedReads = inventoryReads(); "
            "globalThis.__result = {loading, ready, empty, failed, noAuto, retried, "
            "failedReads, noAutoReads, retriedReads};"
        ),
    },
    *[
        {
            "name": f"R1_STALE_READ_{screen}",
            "initialHash": f"#/{screen}",
            "responses": _responses(hold_inventory=True),
            "driver": _driver(
                "await __settle(); const loading = screenFacts(); "
                "__setHash('#/world'); await __settle(); const left = screenFacts(); "
                "__release('/characters/1/inventory', {status:200, body: __ITEMS__}); "
                "await __settle(); const late = screenFacts(); "
                "globalThis.__result = {loading, left, late};"
            ),
        }
        for screen in ("inventory", "appearance")
    ],
    {
        "name": "R1_APPEARANCE_DRAFT_PREVIEW_GUARD",
        "initialHash": "#/appearance",
        "responses": _responses(),
        "driver": _driver(
            "await __settle(); const ready = screenFacts(); "
            "__type('appear-outfit-prompt', 'красное платье для свидания'); "
            "await __settle(); __setHash('#/inventory'); await __settle(); "
            "const away = screenFacts(); __setHash('#/appearance'); await __settle(); "
            "const returned = screenFacts(); "
            "__hold('/visual/preview'); "
            "__clickButton('Сгенерировать предпросмотр'); await __settle(); "
            "const pending = screenFacts(); "
            "__clickButton('Сгенерировать предпросмотр'); await __settle(); "
            "const double = screenFacts(); "
            "__release('/visual/preview', {status:503, body:{detail:'offline'}}); "
            "await __settle(); const failed = screenFacts(); "
            "__setResponse('/visual/preview', {status:200, body:{image_base64:'Zm9v'}}); "
            "await __settle(); const noAutoRetry = screenFacts(); "
            "__clickButton('Сгенерировать предпросмотр'); "
            "await __settle(); const preview = screenFacts(); "
            "__setHash('#/inventory'); await __settle(); const inventory = screenFacts(); "
            "globalThis.__result = {ready, away, returned, pending, double, failed, "
            "noAutoRetry, preview, inventory};"
        ),
    },
    {
        "name": "R1_APPEARANCE_STALE_PREVIEW",
        "initialHash": "#/appearance",
        "responses": _responses(),
        "driver": _driver(
            "await __settle(); __hold('/visual/preview'); "
            "__clickButton('Сгенерировать предпросмотр'); await __settle(); "
            "const pending = screenFacts(); __setHash('#/world'); await __settle(); "
            "const left = screenFacts(); "
            "__release('/visual/preview', {status:200, body:{image_base64:'Zm9v'}}); "
            "await __settle(); const late = screenFacts(); "
            "__setHash('#/appearance'); await __settle(); const returned = screenFacts(); "
            "globalThis.__result = {pending, left, late, returned};"
        ),
    },
    {
        "name": "R1_APPEARANCE_STATES_RETRY",
        "initialHash": "#/appearance",
        "responses": {
            **_responses(),
            "/characters/1": _resp(200, CHAR, __hold=True),
        },
        "driver": _driver(
            "await __settle(); const loading = screenFacts(); "
            "__release('/characters/1', {status:503, body:{detail:'offline'}}); "
            "await __settle(); const failed = screenFacts(); "
            "const charReads = () => __net.log.filter(e => e.url === '/characters/1').length; "
            "const failedReads = charReads(); "
            "__setResponse('/characters/1', {status:200, body: __CHAR__}); "
            "await __settle(); const noAutoReads = charReads(); "
            "__clickButton('Повторить'); await __settle(); const retried = screenFacts(); "
            "const retriedReads = charReads(); "
            "__setResponse('/characters/1/inventory', {status:200, body:[]}); "
            "__setHash('#/inventory'); await __settle(); "
            "__setHash('#/appearance'); await __settle(); const empty = screenFacts(); "
            "globalThis.__result = {loading, failed, retried, empty, "
            "failedReads, noAutoReads, retriedReads};"
        ),
    },
    {
        "name": "R1_NO_CHARACTER_ROUTE",
        "initialHash": "#/inventory",
        "responses": {
            **_responses(),
            "/characters/by-user/1": _resp(200, []),
        },
        "driver": _driver(
            "await __settle(); const result = screenFacts(); "
            "globalThis.__result = {result};"
        ),
    },
    {
        "name": "R1_NO_CHARACTER_UNAVAILABLE",
        "initialHash": "#/inventory",
        "responses": _responses(),
        "driver": _driver(
            "await __settle(); __S.character = null; await __call('viewInventory'); "
            "const inventory = screenFacts(); "
            "__S.character = __CHAR__; await __call('viewAppearance'); "
            "__S.character = null; await __call('viewAppearance'); "
            "const appearance = screenFacts(); "
            "globalThis.__result = {inventory, appearance};"
        ),
    },
    *[
        {
            "name": f"R1_RIGHTS_{user['role']}",
            "initialHash": "#/inventory",
            "responses": _responses(user=user),
            "driver": _driver(
                "await __settle(); const inventory = screenFacts(); "
                "__setHash('#/appearance'); await __settle(); const appearance = screenFacts(); "
                "globalThis.__result = {inventory, appearance};"
            ),
        }
        for user in (USER, MODERATOR)
    ],
    {
        "name": "R1_USER_TEXT_IS_TEXT",
        "initialHash": "#/inventory",
        "responses": _responses(inventory=[{
            "id": 9,
            "object_type": TEXT_ONLY_ITEM,
            "quantity": 1,
            "condition": 50,
            "location_id": 1,
        }]),
        "driver": _driver(
            "await __settle(); const result = screenFacts(); "
            "globalThis.__result = {result};"
        ),
    },
]


@pytest.fixture(scope="module")
def results():
    return run_scenarios(SCENARIOS)


def _raw(results, name):
    result = results[name]
    assert result.get("ok"), f"{name}: harness error: {result.get('error')}"
    assert result.get("unhandled", []) == [], (
        f"{name}: unhandled errors: {result.get('unhandled')}"
    )
    return result["result"]


def _assert_shell(facts, route):
    assert facts["hash"] == route
    assert facts["hudCount"] == 1
    assert facts["dockCount"] == 1
    assert facts["navCount"] == 9
    assert facts["active"] == [route]
    assert any("День" in text for text in facts["clockText"])
    assert facts["topbarCount"] == 0


def test_map_baseline_is_preserved(results):
    r = _raw(results, "MAP_INTENT")
    assert r["boot"]["charLocId"] == 1
    assert r["selected"]["postCount"] == 0
    assert r["accepted"]["postCount"] == 1
    assert r["accepted"]["posts"][0]["url"] == "/actions"
    assert r["arrived"]["charLocId"] == 2


def test_inventory_baseline_is_preserved(results):
    r = _raw(results, "INVENTORY_LOCAL")
    assert r["boot"]["cardIds"] == ["1", "2", "3"]
    assert r["selected"]["reqCount"] == r["r0"] == r["r1"]
    assert r["wearDouble"]["postCount"] == 1
    assert "надето" in (r["wearConfirmed"]["detailText"] or "")


def test_appearance_baseline_is_preserved(results):
    r = _raw(results, "SHELL_AND_PREVIEW")
    assert r["world"]["pillCount"] == 1
    assert r["inventory"]["pillCount"] == 1
    assert r["boot"]["pillCount"] == 1
    assert r["preview"]["previewHidden"] is False
    assert not any(p["url"] == "/wear" for p in r["preview"]["posts"])
    assert "надето" not in (r["inv"]["jacketText"] or "")


def test_inventory_loading_empty_error_and_explicit_retry(results):
    r = _raw(results, "R1_INVENTORY_STATES_RETRY")
    _assert_shell(r["loading"], "#/inventory")
    assert r["loading"]["loading"] is True
    _assert_shell(r["ready"], "#/inventory")
    assert r["ready"]["cards"] == 2
    assert "Пусто" in r["empty"]["text"]
    assert r["empty"]["cards"] == 0
    assert r["failed"]["retry"] is True
    assert r["noAuto"]["retry"] is True
    assert r["failedReads"] == r["noAutoReads"], "failure must not auto-replay"
    assert r["retried"]["retry"] is False
    assert r["retried"]["cards"] == 2
    assert r["retriedReads"] == r["noAutoReads"] + 1


@pytest.mark.parametrize("screen", ["inventory", "appearance"])
def test_late_response_cannot_repaint_after_leaving(results, screen):
    r = _raw(results, f"R1_STALE_READ_{screen}")
    assert r["loading"]["loading"] is True
    assert r["left"]["hasWorld"] is True
    assert r["left"]["hash"] == "#/world"
    response = {"url": "/characters/1/inventory", "status": 200}
    assert response not in r["left"]["fetchCompletions"]
    assert response in r["late"]["fetchCompletions"]
    assert r["late"]["hash"] == "#/world"
    assert r["late"]["hasWorld"] is True
    assert r["late"]["hasInventory"] is False
    assert r["late"]["hasAppearance"] is False
    assert r["late"]["cards"] == 0


def test_appearance_draft_survives_and_preview_is_guarded_and_isolated(results):
    r = _raw(results, "R1_APPEARANCE_DRAFT_PREVIEW_GUARD")
    _assert_shell(r["ready"], "#/appearance")
    assert r["ready"]["cards"] == 0
    assert r["away"]["hasInventory"] is True
    assert r["returned"]["prompt"] == OUTFIT_PROMPT
    assert r["returned"]["nonGetHead"] == []
    assert r["pending"]["postCount"] == 1
    assert r["pending"]["previewDisabled"] is True
    assert r["pending"]["previewHidden"] is True
    assert r["double"]["postCount"] == 1, "double preview click must be a no-op"
    assert "Предпросмотр не удался" in r["failed"]["text"]
    assert r["failed"]["previewHidden"] is True
    assert r["failed"]["previewDisabled"] is False
    assert r["failed"]["prompt"] == OUTFIT_PROMPT
    assert r["noAutoRetry"]["postCount"] == 1, "failure must not auto-replay a POST"
    assert r["preview"]["previewHidden"] is False
    assert r["preview"]["previewSrc"] == "data:image/png;base64,Zm9v"
    assert "не сохранён" in r["preview"]["text"]
    assert [p["url"] for p in r["inventory"]["nonGetHead"]] == ["/visual/preview"] * 2
    assert all(p["body"]["mode"] == "full_body_outfit" for p in r["preview"]["posts"])
    assert all(p["body"]["appearance_prompt"] == OUTFIT_PROMPT for p in r["preview"]["posts"])
    assert "надето" not in "".join(r["inventory"]["cardText"])


def test_appearance_late_preview_is_discarded_after_leaving(results):
    r = _raw(results, "R1_APPEARANCE_STALE_PREVIEW")
    assert r["pending"]["postCount"] == 1
    assert r["left"]["hash"] == "#/world"
    response = {"url": "/visual/preview", "status": 200}
    assert response not in r["left"]["fetchCompletions"]
    assert response in r["late"]["fetchCompletions"]
    assert r["late"]["hash"] == "#/world"
    assert r["late"]["hasAppearance"] is False
    assert r["late"]["previewHidden"] is None
    assert "Предпросмотр не удался" not in r["late"]["text"]
    _assert_shell(r["returned"], "#/appearance")
    assert r["returned"]["previewHidden"] is True
    assert "Предпросмотр не удался" not in r["returned"]["text"]


def test_appearance_loading_empty_error_and_explicit_retry(results):
    r = _raw(results, "R1_APPEARANCE_STATES_RETRY")
    _assert_shell(r["loading"], "#/appearance")
    assert r["loading"]["loading"] is True
    assert r["failed"]["retry"] is True
    assert r["failed"]["hasAppearance"] is True
    _assert_shell(r["failed"], "#/appearance")
    assert r["failedReads"] == r["noAutoReads"]
    assert r["retriedReads"] == r["noAutoReads"] + 1
    _assert_shell(r["retried"], "#/appearance")
    assert r["retried"]["retry"] is False
    assert "Текущий образ" in r["retried"]["text"]
    _assert_shell(r["empty"], "#/appearance")
    assert "Ничего не надето" in r["empty"]["text"]
    assert "Гардероб пуст" in r["empty"]["text"]


def test_no_character_route_is_not_an_empty_inventory(results):
    r = _raw(results, "R1_NO_CHARACTER_ROUTE")["result"]
    assert r["hash"] == "#/create"
    assert r["creator"] is True
    assert "Пусто — купите" not in r["text"]


def test_no_character_screens_are_honest_unavailable_states(results):
    r = _raw(results, "R1_NO_CHARACTER_UNAVAILABLE")
    assert "Инвентарь недоступен" in r["inventory"]["text"]
    assert "Пусто — купите" not in r["inventory"]["text"]
    assert "Образ недоступен" in r["appearance"]["text"]
    assert "Ничего не надето" not in r["appearance"]["text"]


@pytest.mark.parametrize("role,admin_count", [("player", 0), ("moderator", 1)])
def test_player_and_moderator_navigation_rights(results, role, admin_count):
    r = _raw(results, f"R1_RIGHTS_{role}")
    for screen in ("inventory", "appearance"):
        _assert_shell(r[screen], f"#/{screen}")
        assert r[screen]["adminCount"] == admin_count


def test_user_supplied_markup_is_rendered_as_text(results):
    r = _raw(results, "R1_USER_TEXT_IS_TEXT")["result"]
    assert TEXT_ONLY_ITEM in r["text"]
    assert "r1-text-only.png" not in r["images"]
