"""#452 RED regressions; real Web assets and local API, no simulation writes."""

import json
import re
import subprocess

import pytest
from tests.m307.journey_harness import CATALOG, CHAR1, CHAR1_AUTONOMOUS
from tests.m383.test_settings_browser import WEB
from tests.m440.test_goal_tasks_browser import _button, _enter
from tests.m441 import test_thoughts_browser as browser
from tests.m441.test_thoughts_browser import OFFER, _advance, _calls, _offer_is, _reply, _writes

COORDS = json.loads((WEB / "static/map/coords.json").read_text())["locations"]
PLACES = [{**loc, **COORDS[loc["type"]]} for loc in CATALOG]
SHOP = PLACES[1]
MOVE = ["POST", "/actions", {
    "character_id": CHAR1["id"], "action_type": "MOVE", "params": {"location_id": SHOP["id"]},
}]

thoughts_page = browser.open_page


@pytest.fixture
def open_page(monkeypatch, request):
    call = browser._CDP.call

    def navigate_with_dom_map(self, method, params=None):
        if method == "Page.navigate":
            params = {**params, "url": params["url"].replace("/#/", "/?view3d=0#/")}
        return call(self, method, params)

    monkeypatch.setattr(browser._CDP, "call", navigate_with_dom_map)
    monkeypatch.setattr(browser, "ENTRY_SUFFIX", b"\nexport { presenceClient };\n")
    return request.getfixturevalue("thoughts_page")


def _presence_epoch(page):
    return page.js(
        "(async () => (await import('/static/app.js')).presenceClient.epoch)()",
        await_promise=True,
    )


def _world(open_page, width=1440, height=900, *, flag=True, char=CHAR1, places=PLACES):
    page, _ = open_page(width, height, flag=flag, overrides={
        "GET /locations": _reply(places),
        "GET /characters/by-user/1": _reply([char]),
        "GET /characters/1": _reply(char),
        "POST /actions": _reply({}),
    })
    _click(page, _button("Я освоился", "body"))
    if flag:
        _offer_is(page, OFFER["source_text"])
    return page


def _query(selector):
    return f"document.querySelector({json.dumps(selector)})"


def _click(page, node):
    assert page.js(f"!!({node})"), f"missing control: {node}"
    page.js(f"({node}).click()")


def _zoom(page, label):
    # Match the user-facing Russian name, not a call to setMapLod.
    _click(page, _button(label, ".living-map"))


def _select_shop(page):
    _click(page, _query(f'.location-anchor[aria-label="{SHOP["name"]}"]'))
    assert SHOP["name"] in page.js("document.querySelector('#poi-card').innerText")


def _wait_for_move(page):
    page.wait_js(
        "window.__calls.some(([method, path]) => method === 'POST' && path === '/actions')",
        timeout=5,
    )


def _map_facts(page):
    return page.js("""(() => {
      const marker = document.querySelector('#player-marker');
      const bubble = document.querySelector('#thoughts-bubble');
      return {
        heroes: [...document.querySelectorAll('#player-marker')].map(e => e.dataset.locationId),
        thoughts: document.querySelectorAll('#thoughts-bubble').length,
        placement: bubble?.checkVisibility() ? (marker?.contains(bubble) ? 'marker' : 'HUD')
                                            : 'missing or hidden',
        overflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth)
                  - document.documentElement.clientWidth
      };
    })()""")


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_thoughts_use_hud_except_at_readable_local_hero(open_page, width, height):
    page = _world(open_page, width, height)
    island = _map_facts(page)
    _click(page, _button("Осмотреть окрестности", ".world-stage"))
    region = _map_facts(page)
    _zoom(page, "Локально")
    local = _map_facts(page)
    _select_shop(page)
    _click(page, _query('#poi-card a[href="#/location/2"]'))
    page.wait_js("!!document.querySelector('.place-stage')")
    place = _map_facts(page)

    # /presence/join and heartbeat are transport, not gameplay mutations.
    assert _writes(page) == [], "zoom, select and Place inspection must send zero gameplay POSTs"
    for lod, facts in [("island", island), ("region", region), ("local", local)]:
        assert facts["heroes"] == ["1"], f"{lod}: exactly one hero at the authoritative location"
    assert place["heroes"] == [], "Place must not retain the World marker"
    states = {"island": island, "region": region, "local": local, "Place": place}
    for surface, facts in states.items():
        assert facts["overflow"] == 0, (width, height, surface, facts)
    placements = {surface: (f["thoughts"], f["placement"]) for surface, f in states.items()}
    assert placements == {
        "island": (1, "HUD"), "region": (1, "HUD"), "local": (1, "marker"), "Place": (1, "HUD"),
    }, f"Finding 1: expected one thought in HUD except at the readable local hero: {placements}"


@pytest.mark.parametrize("flag", [True, False], ids=["presence-on", "legacy-off"])
def test_autonomous_actions_and_confirmed_move_follow_presence(open_page, flag):
    page = _world(open_page, flag=flag, char=CHAR1_AUTONOMOUS)
    visible_actions = page.js(
        """[...document.querySelectorAll('.world-action-pills button')]
           .filter(b => b.checkVisibility() && !b.disabled).map(b => b.innerText.trim())"""
    )
    _zoom(page, "Район")
    _select_shop(page)
    assert _writes(page) == [], "selecting even an eligible MOVE destination must not POST"
    expected_writes = []
    if flag:
        # api/app.py:1461-1472 requires both authority fields for the confirmed command
        # described in specs/026-living-personality/spec.md §7.
        epoch = _presence_epoch(page)
        assert type(epoch) is int, f"expected a live presence epoch, got {epoch!r}"
    _click(page, _button("Пойти сюда", "#poi-card"))
    if flag:
        _wait_for_move(page)
    actual = ("Поесть" in visible_actions, _writes(page))
    if flag:
        assert len(actual[1]) == 1, actual[1]
        body = actual[1][0][2]
        key = body.get("idempotency_key")
        assert isinstance(key, str) and re.fullmatch(
            rf"move-{CHAR1['id']}-{SHOP['id']}-{epoch}-[0-9]+", key
        ), f"expected an epoch-scoped MOVE submission key, got {key!r}"
        assert type(body.get("expected_epoch")) is int
        expected_writes = [[*MOVE[:2], {
            **MOVE[2], "expected_epoch": epoch, "idempotency_key": key,
        }]]
    expected = (flag, expected_writes)
    assert actual == expected, (
        "Finding 2: AUTONOMOUS must expose World actions and send one confirmed MOVE "
        f"only with presence authority enabled (flag={flag}): {actual}"
    )


def test_two_confirmed_moves_to_same_poi_in_one_epoch_use_distinct_keys(open_page):
    page = _world(open_page)
    epoch = _presence_epoch(page)
    assert type(epoch) is int
    _zoom(page, "Район")
    for submitted in range(2):
        _select_shop(page)
        assert len(_writes(page)) == submitted, "selection alone must not submit another MOVE"
        _click(page, _button("Пойти сюда", "#poi-card"))
        page.wait_js("!document.querySelector('#poi-card')")

    writes = _writes(page)
    assert len(writes) == 2, writes
    assert writes[0][2].get("idempotency_key") != writes[1][2].get("idempotency_key"), writes
    assert writes == [[*MOVE[:2], {
        **MOVE[2], "expected_epoch": epoch,
        "idempotency_key": f"move-{CHAR1['id']}-{SHOP['id']}-{epoch}-{seq}",
    }] for seq in range(2)]


def test_fallback_location_selection_is_keyboard_accessible_and_requires_confirmation(open_page):
    # Both fields absent so this test isolates fallback behavior from pair validation.
    places = [{**loc, "x": None, "y": None} if loc == SHOP else loc for loc in PLACES]
    page = _world(open_page, flag=False, places=places)
    scope = ".world-map-fallback"
    choice = f"""[...document.querySelectorAll('{scope} :is(button,a[href],[tabindex],.loc)')]
      .find(el => (el.getAttribute('aria-label') || el.innerText).trim().startsWith('Магазин'))"""
    assert page.js(f"!!({choice})"), "Finding 3: fallback must list the unpositioned shop"
    page.js(f"({choice}).focus()")
    keyboard = page.js(f"document.activeElement === ({choice}) && ({choice}).tabIndex >= 0")
    if keyboard:
        _enter(page)
    else:
        _click(page, choice)  # Diagnose the legacy pointer path too.
    writes = _writes(page)
    card = page.js("document.querySelector('#poi-card')?.innerText")
    assert keyboard and not writes and card and SHOP["name"] in card, (
        "Finding 3: fallback must support keyboard selection and show a confirmation card "
        f"without moving: keyboard={keyboard}, writes={writes}, card={card}"
    )
    _click(page, _button("Пойти сюда", "#poi-card"))
    _wait_for_move(page)
    assert _writes(page) == [MOVE], "Finding 3: only the explicit confirmation sends MOVE"


def _visible_poi_ids(page):
    return set(page.js("""[...document.querySelectorAll('.location-anchor[data-loc-id]')]
      .filter(el => el.checkVisibility()).map(el => Number(el.dataset.locId))"""))


def test_island_aggregates_the_village_instead_of_showing_every_poi(open_page):
    page = _world(open_page, flag=False)
    village = {loc["id"] for loc in PLACES if loc["parent_id"] == 1}
    island = _visible_poi_ids(page) & village
    # If aggregation exposes interactive map symbols, a symbol with no
    # authoritative location ID may drill down but must not offer a MOVE.
    symbols = """.map-anchors :is(button,[role=button]):not([data-loc-id])"""
    for index in range(page.js(f"document.querySelectorAll({symbols!r}).length")):
        # A drill-down may replace the symbol layer; start each click at island.
        _zoom(page, "Остров")
        _click(page, f"document.querySelectorAll({symbols!r})[{index}]")
        assert not page.js(f'!!({_button("Пойти сюда", "#poi-card")})'), (
            "Finding 4: a presentation-only map symbol cannot become a MOVE destination"
        )
    _zoom(page, "Район")
    region = _visible_poi_ids(page) & village
    _zoom(page, "Локально")
    local = _visible_poi_ids(page) & village
    assert _writes(page) == [], "Finding 4: map groups and zoom must not send gameplay POSTs"
    assert len(island) < len(region) <= len(local) and local == village, (
        f"Finding 4: island should aggregate village POIs, revealing detail on zoom: "
        f"island={sorted(island)}, region={sorted(region)}, local={sorted(local)}"
    )


def _shop_zoom_geometry(page):
    return page.js("""(() => {
      const stage = document.querySelector('.map-stage');
      const shop = document.querySelector('.location-anchor[data-loc-id="2"]');
      const [x, y] = getComputedStyle(stage).transformOrigin.split(' ').map(parseFloat);
      const {left, top} = getComputedStyle(shop);
      return {focus: [x, y], shop: [parseFloat(left), parseFloat(top)]};
    })()""")


def test_zoom_uses_selected_poi_without_moving_hero(open_page):
    page = _world(open_page, flag=False)
    _zoom(page, "Район")
    _select_shop(page)
    _zoom(page, "Локально")
    assert _map_facts(page)["heroes"] == ["1"]
    assert _writes(page) == []
    geometry = _shop_zoom_geometry(page)
    assert geometry["focus"] == pytest.approx(geometry["shop"], abs=1), (
        f"Finding 4: use the selected shop as zoom origin instead of the hero: {geometry}"
    )


def test_poll_preserves_zoom_focus_on_selected_poi(open_page):
    page = _world(open_page, flag=False)
    _zoom(page, "Район")
    _select_shop(page)
    _zoom(page, "Локально")
    before = _shop_zoom_geometry(page)
    assert before["focus"] == pytest.approx(before["shop"], abs=1), before
    tasks_path = f"/characters/{CHAR1['id']}/tasks"
    reads = len(_calls(page, tasks_path))

    _advance(page, 6000)

    # The poll reads tasks after refreshing the map, so elapsed time alone cannot pass.
    assert len(_calls(page, tasks_path)) > reads, "the periodic poll must refresh the map"
    assert _map_facts(page)["heroes"] == ["1"]
    assert SHOP["name"] in page.js("document.querySelector('#poi-card')?.innerText || ''")
    after = _shop_zoom_geometry(page)
    assert after["focus"] == pytest.approx(after["shop"], abs=1), (
        f"poll reset the selected POI zoom origin: before={before}, after={after}"
    )
    assert _writes(page) == []


def test_default_map_does_not_expose_quality_and_motion_controls(open_page):
    page = _world(open_page, 390, 844, flag=False)
    map_text = page.js("document.querySelector('.living-map').innerText")
    expanded = page.js("""[...document.querySelectorAll(
        '.map-quality :is(button.active, button[aria-pressed], input)')]
      .filter(el => el.checkVisibility() && !el.closest('details:not([open])'))
      .map(el => el.innerText || el.parentElement.innerText)""")
    english = re.search(r"\b(?:High|Balanced|Low-Mobile|Reduced Motion)\b", map_text)
    assert not expanded and not english, (
        "Finding 4: map quality/motion controls should be compact and localized: "
        f"{expanded or map_text}"
    )
    page.js("location.hash = '#/settings'")
    page.wait_js("!!document.querySelector('.settings-shell')")
    assert page.js("document.querySelectorAll('input[name=settings-preset]').length") == 3
    assert "Уменьшенное движение" in page.js("document.querySelector('.settings-shell').innerText")


def test_missing_y_on_required_poi_uses_accessible_map_fallback(open_page):
    places = [{**loc, "y": None} if loc == SHOP else loc for loc in PLACES]
    page = _world(open_page, flag=False, places=places)
    fallback = page.js("document.querySelector('.world-map-fallback')?.innerText")
    assert fallback and SHOP["name"] in fallback, (
        f"Finding 5: required POI with x but no y must use fallback, got {fallback!r}"
    )


@pytest.mark.parametrize("axis", ["x", "y"])
def test_unpositioned_current_location_is_not_projected_at_zero(open_page, axis):
    # Keep every required map anchor valid. Only the hero's own location
    # lacks a coordinate, so this exercises the marker guard, not mapReady.
    home = {"id": 8, "type": "house", "name": "Дом", **COORDS["home"], axis: None}
    page = _world(open_page, char={**CHAR1, "location_id": home["id"]}, places=[*PLACES, home])
    _zoom(page, "Локально")
    facts = _map_facts(page)
    assert facts["heroes"] == [] and facts["placement"] == "HUD", (
        f"Finding 5: missing {axis} must not create a projected hero marker or anchor thoughts: "
        f"{facts}"
    )


def test_poi_filter_requires_complete_numeric_coordinate_pairs():
    # As in m308, run the real pure helper, not a parallel JS implementation.
    # Use real authored points as controls, including (0, 0) as a valid edge.
    source = (WEB / "app.js").read_text()
    block = source[source.index("function mapDistance("):source.index("function mapNpcMarkers(")]
    locs = [
        *PLACES,
        {**SHOP, "id": 91, "x": 0, "y": 0},
        {**SHOP, "id": 92, "y": None},
        {k: v for k, v in {**SHOP, "id": 93}.items() if k != "y"},
        {**SHOP, "id": 94, "y": "unknown"},
    ]
    runner = """
      const vm = require('node:vm');
      const {block, locs} = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
      const context = {S: {mapLod: 'island'}, locs};
      const ids = vm.runInNewContext(block + '\\nvisibleMapLocations(locs, null).map(l => l.id)',
                                     context);
      console.log(JSON.stringify(ids));
    """
    result = subprocess.run(
        ["node", "-e", runner], input=json.dumps({"block": block, "locs": locs}),
        text=True, capture_output=True, timeout=15,
    )
    assert result.returncode == 0, f"Production POI helper did not execute: {result.stderr}"
    visible = set(json.loads(result.stdout))
    assert 91 in visible, "Finding 5: zero is a valid numeric coordinate"
    assert not (invalid := visible & {92, 93, 94}), (
        f"Finding 5: invalid pairs must not be sent to map projection: POI IDs {sorted(invalid)}"
    )
