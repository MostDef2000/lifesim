"""R1 real-Chromium acceptance of the actually loaded production client.

Chromium loads ``app.js`` and ``style.css`` from the working tree into the
#441 fixture page. The API replies are imitated at fetch, not the browser,
router, DOM, CSS or screen code.
"""

import pytest

from tests.m307.journey_harness import CHAR1, _base
from tests.m370.test_pilot_browser import _click, _q
from tests.m441.test_thoughts_browser import _api, _calls, _reply
from tests.m441.test_thoughts_browser import open_page as open_page

CHAR = {
    **CHAR1,
    "name": "P",
    "balance": 100,
    "money": 100,
    "sex": "m",
    "age": 30,
    "outfit_mode": "auto",
}
PNG_1X1 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8A"
    "AQUBAScY42YAAAAASUVORK5CYII="
)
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


def _browser_api():
    """Method-keyed responses for the m441 local HTTP fixture server."""
    data = _api(False)
    for path, response in _base(char=CHAR).items():
        if path != "/world":  # #441 supplies the feature-flagged world snapshot.
            data[f"GET {path}"] = _reply(response["body"], response["status"])
    data.update({
        "GET /characters/1": _reply(CHAR),
        "GET /characters/1/inventory": _reply(ITEMS),
        "GET /market/offers?status=active": _reply([]),
        "POST /visual/preview": _reply({"image_base64": PNG_1X1}),
    })
    return data


def _shell(page, ready_selector):
    page.wait_js(
        f"document.readyState === 'complete' && "
        f"!!document.querySelector({ready_selector!r})",
        timeout=10,
    )
    return page.js("""(() => {
      const nav = document.querySelector('.world-pill');
      const links = nav ? [...nav.querySelectorAll('a')] : [];
      const active = links.filter((a) => a.getAttribute('aria-current') === 'page');
      const clocks = [...document.querySelectorAll(
        '#clock, #shell-clock-mirror, #world-clock-mirror')];
      return {
        hash: location.hash,
        hudCount: document.querySelectorAll('.m3-chrome').length,
        dockCount: document.querySelectorAll('.world-pill').length,
        inventoryPanels: document.querySelectorAll('.inv-shell').length,
        legacyTopbars: document.querySelectorAll('.topbar').length,
        navCount: links.length,
        namedLinks: links.every((a) => a.getAttribute('aria-label')),
        active: active.map((a) => a.getAttribute('href')),
        clocks: clocks.map((c) => ({id: c.id, text: c.textContent})),
        admin: [...document.querySelectorAll('a')]
          .some((a) => a.getAttribute('href') === '#/admin'),
        text: document.querySelector('#app').innerText,
        loading: !!document.querySelector('.game-state-loading'),
      };
    })()""")


def _writes(page):
    return [row[:2] for row in _calls(page) if row[0] not in {"GET", "HEAD"}]


def _assert_shell(facts, route):
    assert facts["hash"] == route
    assert facts["hudCount"] == 1, facts
    assert facts["dockCount"] == 1, facts
    assert facts["inventoryPanels"] == int(route == "#/inventory"), facts
    assert facts["legacyTopbars"] == 0, facts
    assert facts["navCount"] == 9, facts
    assert facts["namedLinks"], facts
    assert facts["active"] == [route], facts
    clocks = {clock["id"]: clock["text"] for clock in facts["clocks"]}
    assert len(clocks) == len(facts["clocks"]), facts  # Mirrors may coexist, IDs may not.
    assert "День" in clocks["clock"], facts
    assert set(clocks.values()) == {clocks["clock"]}, facts
    assert not facts["admin"], facts  # Player session.
    assert facts["loading"] is False, facts


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_loaded_client_map_inventory_appearance_and_preview(open_page, width, height):
    page, _ = open_page(width, height, flag=False, overrides=_browser_api())

    world = _shell(page, ".world-shell")
    _assert_shell(world, "#/world")
    assert "Мир" in world["text"]
    assert _calls(page, "/world") != []

    _click(page, _q('.world-pill a[href="#/inventory"]'))
    inventory = _shell(page, ".inventory-game-shell .inv-item")
    _assert_shell(inventory, "#/inventory")
    assert "jacket" in inventory["text"]
    assert _calls(page, "/characters/1/inventory") != []
    assert _calls(page, "/market/offers?status=active") != []
    assert _writes(page) == []

    before_appearance = len(_calls(page))
    _click(page, _q('.world-pill a[href="#/appearance"]'))
    appearance = _shell(page, ".appearance-game-shell .appearance-shell")
    _assert_shell(appearance, "#/appearance")
    assert "Текущий образ" in appearance["text"]
    appearance_reads = [
        row[1] for row in _calls(page)[before_appearance:]
        if row[0] == "GET" and row[1] in ("/characters/1", "/characters/1/inventory")
    ]
    assert appearance_reads == ["/characters/1", "/characters/1/inventory"]

    # Type through Chromium's input pipeline, then navigate away and back.
    prompt = _q("#appear-outfit-prompt")
    page.js(f"{prompt}.focus()")
    page.call("Input.insertText", {"text": "красное платье для свидания"})
    assert page.js(f"{prompt}.value") == "красное платье для свидания"
    _click(page, _q('.world-pill a[href="#/inventory"]'))
    page.wait_js("!!document.querySelector('.inventory-game-shell .inv-item')", timeout=10)
    _click(page, _q('.world-pill a[href="#/appearance"]'))
    page.wait_js("!!document.querySelector('#appear-outfit-prompt')", timeout=10)
    assert page.js(f"{prompt}.value") == "красное платье для свидания"

    # Preview is a read-only visual operation: no wear, outfit, or purchase
    # request may be emitted, and the authoritative worn state stays unchanged.
    _click(page, _q("#appear-preview-go"))
    page.wait_js(
        "document.querySelector('.appear-preview-img')?.naturalWidth > 0 "
        "&& !document.querySelector('.appear-preview-img').hidden",
        timeout=10,
    )
    assert _writes(page) == [["POST", "/visual/preview"]]
    assert page.js("document.querySelectorAll('.badge.worn').length") == 0
    assert page.errors_since() == []
