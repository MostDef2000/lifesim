"""PR-4B living island against production web assets in Chromium."""

import json
import math
from pathlib import Path

from tests.m307.journey_harness import CATALOG
from tests.m441.test_thoughts_browser import _reply
from tests.m479.test_browser import (
    DEBUG,
    _click,
    _no_script_errors,
    _pointer,
    _ready,
    _screenshot,
    chromium,
)

__all__ = ["chromium"]

SCRATCH = Path("/tmp/opencode/lifesim-pr4b")
VIEW = f"{DEBUG}.getViewContext()"
PIER = '[data-anchor="location:7"]'
CATALOG_WITH_PLAYER = [
    {**CATALOG[0], "occupants": [
        *CATALOG[0]["occupants"], {"id": "201", "name": "Пётр", "kind": "player"},
    ]},
    *CATALOG[1:],
]


def _object(loc, kind, key):
    return {"id": 100 + loc, "location_id": loc, "object_type": kind, "name": kind,
            "visual_instance_id": key, "appearance_version": 1}


FIXTURES = {
    "GET /locations": _reply(CATALOG_WITH_PLAYER),
    "GET /locations/2/objects": _reply([_object(2, "food_bread", "shop-bread")]),
    "GET /locations/7/objects": _reply([_object(7, "wood_crate", "pier-crate")]),
}
EVENTS = [{"id": 48001, "location_id": 2, "event_type": "OBJECT_BURNING",
           "text": "Горит ящик", "game_timestamp": 1500, "payload": {"object_id": 105}}]


def _zoom(page, distance, *, at=None):
    # Deliver a wheel to the actual camera handler. A pin is an inert overlay;
    # its projected point is useful as a wheel anchor for the pier close-up.
    page.js(f"""(() => {{
        const canvas = document.querySelector('.world3d-canvas');
        const point = {json.dumps(at)} ? document.querySelector({json.dumps(at)}) : canvas;
        const box = point.getBoundingClientRect();
        const deltaY = Math.log({distance} / {VIEW}.distance) / 0.0015;
        canvas.dispatchEvent(new WheelEvent('wheel', {{
            deltaY, clientX: box.left + box.width / 2, clientY: box.top + box.height / 2,
            bubbles: true, cancelable: true,
        }}));
    }})()""")


def _assert_stable_band(page, band):
    frames = page.js(f"{DEBUG}.frameCount")
    page.js("new Promise(resolve => setTimeout(resolve, 300))", await_promise=True)
    page.wait_js(f"{DEBUG}.frameCount >= {frames + 2}")
    assert page.js(f"[{VIEW}.band, {VIEW}.lodPending]") == [band, None]


def _assert_shop_marker(page):
    assert page.js("""(() => {
        const label = document.querySelector('[data-anchor="location:2"]');
        const marker = document.querySelector('.world3d-event-marker[data-location-id="2"]');
        if (label.hidden || marker.hidden) return false;
        const a = label.getBoundingClientRect(), b = marker.getBoundingClientRect();
        const x = (b.left + b.right) / 2, y = (b.top + b.bottom) / 2;
        const nearCorner = [a.left, a.right].some(cx => [a.top, a.bottom].some(cy =>
            Math.hypot(cx - x, cy - y) <= 23));
        const hitsMarker = document.elementFromPoint(x, y) === marker;
        const overlaps = [...document.querySelectorAll('.world3d-anchor:not([hidden])')]
            .some(node => {
                const r = node.getBoundingClientRect();
                return b.left < r.right && b.right > r.left && b.top < r.bottom && b.bottom > r.top;
            });
        return nearCorner && hitsMarker && !overlaps;
    })()""")


def _assert_hero_space(page):
    assert page.js(f"""(() => {{
        const bounds = {VIEW}.heroElevation.screenBounds;
        const visible = [...document.querySelectorAll('.world3d-anchor:not([hidden])')];
        return bounds && visible.some(n => n.dataset.anchor === 'location:1') &&
          visible.every(n => {{
            const r = n.getBoundingClientRect();
            return r.right <= bounds.left || r.left >= bounds.right ||
              r.bottom <= bounds.top || r.top >= bounds.bottom;
          }});
    }})()""")


def _assert_clearance(page):
    items = page.js(f"""(() => {{
        const e = {VIEW}.entities;
        return [...e.characters.filter(c => c.visible).map(c => ['char:' + c.id, c.x, c.z]),
                ...e.objects.filter(o => o.visible).map(o => [o.key, o.x, o.z])];
    }})()""")
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            distance = math.hypot(items[i][1] - items[j][1], items[i][2] - items[j][2])
            assert distance >= 0.8 - 1e-6, (items[i][0], items[j][0], distance)


def _assert_labels(page):
    result = page.js(f"""(() => {{
        const overlay = document.querySelector('.world3d-anchors').getBoundingClientRect();
        const entities = {VIEW}.entities;
        const projections = entities.characters.map(c => ({{
            key: c.key, role: c.role, body: c.projection?.body,
            bounds: [c.projection?.bodyBounds, c.projection?.ringBounds].filter(Boolean),
        }}));
        const toPage = (b) => ({{ left: overlay.left + b.left, right: overlay.left + b.right,
            top: overlay.top + b.top, bottom: overlay.top + b.bottom }});
        const visible = [...document.querySelectorAll('.world3d-anchor:not([hidden])')]
            .filter(n => n.checkVisibility());
        const labels = visible.map(n => {{
            const r = n.getBoundingClientRect();
            const cx = (r.left + r.right) / 2, cy = (r.top + r.bottom) / 2;
            const hit = document.elementFromPoint(cx, cy);
            return {{ key: n.dataset.anchor, cls: n.className,
                left: r.left, right: r.right, top: r.top, bottom: r.bottom,
                cx, cy, hits: hit === n }};
        }});
        const overlaps = [];
        for (const label of labels) {{
            for (const proj of projections) {{
                for (const raw of proj.bounds) {{
                    const b = toPage(raw);
                    if (label.left < b.right - 0.5 && label.right > b.left + 0.5
                        && label.top < b.bottom - 0.5 && label.bottom > b.top + 0.5) {{
                        overlaps.push([label.key, proj.key]);
                    }}
                }}
            }}
        }}
        const occupantDistances = [];
        for (const label of labels) {{
            const proj = projections.find(p => p.key === label.key);
            if (!proj || proj.role === 'hero' || !proj.body) continue;
            occupantDistances.push([label.key, Math.hypot(
                label.cx - (overlay.left + proj.body.x),
                label.cy - (overlay.top + proj.body.y))]);
        }}
        return {{ overlaps, labels, occupantDistances }};
    }})()""")
    assert result["overlaps"] == [], result["overlaps"]
    for label in result["labels"]:
        assert label["hits"], label["key"]
    for key, distance in result["occupantDistances"]:
        assert distance <= 40, (key, distance)


def _pan_pier(page, pin):
    x, y = 700, 644
    page.wait_js(f"document.querySelector({pin!r}).checkVisibility()")
    px, py = page.js(f"""(() => {{
      const r = document.querySelector({pin!r}).getBoundingClientRect();
      return [r.left + r.width / 2, r.top + r.height / 2];
    }})()""")
    end_x, end_y = x + 580 - px, y + 430 - py
    _pointer(page, "mousePressed", x, y, button="left", buttons=1, clickCount=1)
    _pointer(page, "mouseMoved", end_x, end_y, button="left", buttons=1)
    _pointer(page, "mouseReleased", end_x, end_y, button="left", clickCount=1)
    frame = page.js(f"{DEBUG}.frameCount")
    page.wait_js(f"{DEBUG}.frameCount > {frame}")


def _capture_pier_detail(page, pin):
    # Lower the pitch to show the pilings, then pan the shoreline into frame.
    x, y = 700, 644
    _pointer(page, "mousePressed", x, y, button="right", buttons=2, clickCount=1)
    _pointer(page, "mouseMoved", x, y - 40, button="right", buttons=2)
    _pointer(page, "mouseReleased", x, y - 40, button="right", clickCount=1)
    page.wait_js(f"{VIEW}.pitch < 0.75")
    frame = page.js(f"{DEBUG}.frameCount")
    page.wait_js(f"{DEBUG}.frameCount > {frame}")
    _pan_pier(page, pin)
    _screenshot(page, 1440, 900, "pier-detail", scratch=SCRATCH, prefix="round5")


def test_living_island_entities_lod_poll_and_disposal(chromium):
    """Given a populated island, zoom and polling preserve the live scene and camera."""
    page = chromium(1440, 900, overrides=FIXTURES, events=EVENTS)
    _ready(page)
    expected_anchors = [f"location:{loc['id']}" for loc in CATALOG]
    assert page.js("""[...document.querySelectorAll('.world3d-location')]
                      .map(node => node.dataset.anchor).sort()""") == expected_anchors
    assert page.js(f"{VIEW}.band") == "far"
    forms = page.js(f"{VIEW}.entities.forms")
    assert [forms[k] for k in ("visibleClusters", "visiblePiers", "visibleHouses")] == [1, 1, 0]
    hero_y = page.js(f"{VIEW}.heroElevation")
    assert hero_y["roofTop"] is None
    assert math.isclose(hero_y["surfaceY"], hero_y["bottom"], abs_tol=0.001)
    pier = forms["pierPositions"][0]
    assert pier["locationId"] == 7 and pier["anchorX"] <= 10 < pier["shore"] < pier["waterEnd"]
    assert 5.9 < pier["waterEnd"] - pier["anchorX"] < 7 and pier["pilings"] >= 4
    assert pier["anchorHeight"] >= 0.2 and pier["waterHeight"] < 0
    assert math.isclose(pier["z"], (CATALOG[6]["y"] / 100) * 48 - 24, abs_tol=0.001)
    assert math.isclose(pier["deckY"] - pier["anchorHeight"], 0.3, abs_tol=0.001)
    assert math.isclose(pier["pilingBottom"], -0.02, abs_tol=0.01)
    # Pilings sit proud of the deck side faces in a lit timber material.
    assert math.isclose(pier["pilingLateral"], pier["halfWidth"] + 0.06, abs_tol=0.001)
    assert pier["pilingOuter"] > pier["halfWidth"] + 0.05
    assert pier["pilingLit"] > 0
    page.wait_js("""!!document.querySelector(
        '.world3d-event-marker.critical[data-location-id="2"]:not([hidden])'
    )?.checkVisibility()""")
    assert page.js(f"{VIEW}.entities.markers")[0]["text"] == "!"
    _assert_shop_marker(page)
    _assert_hero_space(page)
    _screenshot(page, 1440, 900, "desktop", scratch=SCRATCH, prefix="round5")

    _click(page, ".world3d-portrait")
    page.wait_js(f"{VIEW}.band === 'mid'")
    forms = page.js(f"{VIEW}.entities.forms")
    assert forms["visibleHouses"] == 5
    expected = page.js("""(async () => {
      const { layoutPosition } = await import('/static/world3d/layout.js');
      return window.__api['GET /locations'].body.filter(l => l.parent_id === 1)
        .map(l => ({locationId: l.id, ...layoutPosition(l)}));
    })()""", await_promise=True)
    expected_houses = page.js("""(async () => {
      const { formDescriptors } = await import('/static/world3d/materials.js');
      return formDescriptors(window.__api['GET /locations'].body)
        .filter(f => f.kind === 'house')
        .map(f => ({locationId: f.locationId, x: f.x, z: f.z,
                    halfW: f.width / 2, halfD: f.depth / 2}));
    })()""", await_promise=True)
    for actual, want, anchor in zip(forms["housePositions"], expected_houses, expected,
                                    strict=True):
        assert actual["locationId"] == want["locationId"] == anchor["locationId"]
        assert math.isclose(actual["x"], want["x"], abs_tol=0.061)
        assert math.isclose(actual["z"], want["z"], abs_tol=0.001)
        assert actual["z"] <= anchor["z"] - 1.2 + 0.002
        assert actual["z"] + actual["halfD"] <= anchor["z"] - 0.2 + 0.002
        assert actual["wallLight"] > 0 and actual["roofLight"] > 0
    assert not page.js(f"{VIEW}.entities.characters.some(c => c.detailVisible)")
    for distance in (79, 77, 80):
        _zoom(page, distance)
        _assert_stable_band(page, "mid")
    _zoom(page, 48)
    _zoom(page, 34)
    page.wait_js(f"{VIEW}.band === 'near'")
    for distance in (37, 35, 40):
        _zoom(page, distance)
        _assert_stable_band(page, "near")
    chars = {entry["key"]: entry for entry in page.js(f"{VIEW}.entities.characters")}
    assert chars["character:1"]["role"] == "hero"
    npc, player = chars["character:101"], chars["character:201"]
    assert [npc["role"], player["role"]] == ["npc", "player"]
    assert npc["visible"] and player["visible"]
    assert (npc["x"], npc["z"]) != (player["x"], player["z"])
    hero = chars["character:1"]
    assert [hero["shape"], player["shape"], npc["shape"]] == [
        "OctahedronGeometry", "CylinderGeometry", "OctahedronGeometry",
    ]
    assert len({hero["color"], player["color"], npc["color"]}) == 3
    assert npc["baseRingVisible"] and not player["baseRingVisible"]
    assert all(c["detailVisible"] and math.isclose(c["ringLift"], 0.05, abs_tol=0.001)
               for c in (npc, player))
    assert npc["surfaceY"] > npc["terrainY"] + 0.2
    assert math.isclose(npc["baseY"], npc["surfaceY"] + 0.05, abs_tol=0.001)
    assert math.isclose(npc["ringY"], npc["baseY"], abs_tol=0.001)
    assert math.hypot(npc["x"] - hero["x"], npc["z"] - hero["z"]) > 0.9

    def inside_house(item):
        return any(abs(item["x"] - h["x"]) <= h["halfW"] and
                   abs(item["z"] - h["z"]) <= h["halfD"] for h in forms["housePositions"])

    assert not any(inside_house(c) for c in chars.values())
    page.wait_js("""!!document.querySelector(
        '.world3d-occupant[data-anchor="character:201"]:not([hidden])'
    )?.checkVisibility()""")
    page.wait_js(f"{VIEW}.entities.objects.some(x => "
                 "x.key === 'object:shop-bread' && x.locationId === 2 && x.visible)")
    bread = page.js(f"{VIEW}.entities.objects.find(o => o.key === 'object:shop-bread')")
    assert bread["size"] >= 0.7
    shop_anchor = (bread["anchorX"], bread["anchorZ"])
    assert math.hypot(bread["x"] - shop_anchor[0], bread["z"] - shop_anchor[1]) <= 2.5
    # Bread sits between the shop front wall (anchor - 0.55) and its pin.
    assert shop_anchor[1] - 0.55 < bread["z"] < shop_anchor[1]
    assert math.hypot(bread["x"] - hero["x"], bread["z"] - hero["z"]) > 1.5
    assert not inside_house(bread)
    assert math.isclose(bread["bottom"], bread["surfaceY"], abs_tol=0.001)
    for entity in page.js(f"{VIEW}.entities.characters.filter(c => c.role !== 'hero')"):
        assert math.hypot(entity["x"] - entity["anchorX"],
                          entity["z"] - entity["anchorZ"]) <= 2.5 + 1e-6
        assert 0.9 - 1e-6 <= entity["z"] - entity["anchorZ"] <= 1.6 + 1e-6
    _assert_clearance(page)
    _assert_labels(page)
    _assert_hero_space(page)
    _screenshot(page, 1440, 900, "settlement", scratch=SCRATCH, prefix="round5")

    _zoom(page, 50)
    page.wait_js(f"{VIEW}.band === 'mid'")
    _zoom(page, 90)
    _zoom(page, 115)
    page.wait_js(f"{VIEW}.band === 'far'")
    _click(page, PIER)
    page.wait_js(f"{VIEW}.entities.objects.some(x => x.key === 'object:pier-crate')")
    page.press("Escape", "Escape", 27)
    pin = '[data-pin="location:7"]'
    _pan_pier(page, pin)
    _zoom(page, 70, at=pin)
    _zoom(page, 43, at=pin)
    _zoom(page, 32, at=pin)
    page.wait_js(f"{VIEW}.band === 'near' && {VIEW}.entities.objects.some(x => "
                 "x.key === 'object:pier-crate' && x.locationId === 7 && x.visible)")
    crate = page.js(f"{VIEW}.entities.objects.find(o => o.key === 'object:pier-crate')")
    assert crate["size"] >= 0.7 and crate["edgeVisible"] and crate["color"] != bread["color"]
    assert pier["anchorX"] < crate["x"] < pier["waterEnd"]
    assert abs(crate["z"] - pier["z"]) < pier["halfWidth"]
    assert math.isclose(crate["bottom"], pier["deckY"], abs_tol=0.001)
    _assert_clearance(page)
    _screenshot(page, 1440, 900, "pier", scratch=SCRATCH, prefix="round5")
    _capture_pier_detail(page, pin)

    camera = ("target", "yaw", "pitch", "distance", "band")
    before = page.js(VIEW)
    page.js("""window.__api['GET /locations'].body[6].name = 'Новый причал';""")
    page.wait_js(f"document.querySelector({PIER!r}).textContent === 'Новый причал'")
    after = page.js(VIEW)
    assert {key: after[key] for key in camera} == {key: before[key] for key in camera}
    # Band transitions and polls must not start repeated same-location reads.
    reads = page.js("""window.__calls.filter(([method, path]) =>
        method === 'GET' && /\\/objects$/.test(path)).map(([, path]) => path)""")
    assert len(reads) == len(set(reads)) <= len(CATALOG), reads

    # Promote an existing avatar to hero without leaving a second mesh/label.
    page.js(f"""{DEBUG}.applySnapshot(null, window.__api['GET /locations'].body,
        {{id: '201', name: 'Пётр', location_id: 2}}, null)""")
    promoted = [c for c in page.js(f"{VIEW}.entities.characters") if c["id"] == "201"]
    assert [c["role"] for c in promoted] == ["hero"]
    assert page.js("""document.querySelectorAll('[data-anchor="character:201"]').length""") == 1
    assert all(math.isclose(promoted[0][a], expected[0][a], abs_tol=0.001) for a in ("x", "z"))
    elevation = page.js(f"{VIEW}.heroElevation")
    # Hero at the shop now stands on the frontage, not on its roof.
    assert elevation["roofTop"] is None
    assert math.isclose(elevation["bottom"], elevation["surfaceY"], abs_tol=0.001)
    # A MOVE segment can still cross a footprint; keep the overlap guard.
    page.js(f"""(() => {{
        const house = {json.dumps(forms["housePositions"][0])};
        const ends = [-2, 2].map((dx, i) => ({{ id: 8+i, type: 'yard',
            x: (house.x + dx + 40) * 2, y: (house.z + 24) / 0.48 }}));
        {DEBUG}.applySnapshot({{game_timestamp: 5}},
            [...window.__api['GET /locations'].body, ...ends],
            {{id: '201', name: 'Пётр', location_id: 8}},
            {{active: [{{ task_type: 'MOVE', started_at: 0, ends_at: 10,
                parameters: {{path: [8, 9]}} }}]}});
    }})()""")
    overlap = page.js(f"{VIEW}.heroElevation")
    assert overlap["bottom"] > overlap["roofTop"] > overlap["surfaceY"]

    page.js(f"""window.__left = {DEBUG};
                window.__worldHost = document.querySelector('.world3d-host');
                location.hash = '#/events';""")
    page.wait_js("!document.querySelector('.world3d-host') && !window.__worldHost.__world3d")
    frozen = page.js("window.__left.frameCount")
    page.js("new Promise(resolve => setTimeout(resolve, 300))", await_promise=True)
    assert page.js("window.__left.frameCount") == frozen
    assert not page.js("!!document.querySelector('.world3d-canvas, .world3d-event-marker')")
    _no_script_errors(page)


def test_living_island_mobile(chromium):
    page = chromium(390, 844, overrides=FIXTURES, events=EVENTS)
    _ready(page)
    _click(page, ".world3d-portrait")
    view = page.js(VIEW)
    assert view["distance"] <= 72 < 78 < view["effectiveDistance"]
    geometry = page.js("""(() => {
        const c = document.querySelector('.world3d-canvas');
        return c.clientWidth / c.clientHeight;
    })()""")
    assert math.isclose(view["effectiveDistance"], view["distance"] * max(1, 0.98 / geometry),
                        rel_tol=0.002)
    _assert_stable_band(page, "far")
    _zoom(page, 44)
    _zoom(page, 32)
    page.wait_js(f"{VIEW}.band === 'mid' && "
                 f"{VIEW}.entities.objects.some(x => x.key === 'object:shop-bread' && x.visible)")
    assert page.js(f"{VIEW}.distance < 36 && {VIEW}.effectiveDistance > 42")
    _screenshot(page, 390, 844, "mobile", scratch=SCRATCH, prefix="round5")
    _zoom(page, 22)
    _zoom(page, 15)
    page.wait_js(f"{VIEW}.band === 'near'")
    _no_script_errors(page)


def test_item_consumption_refreshes_cached_objects(chromium):
    """An item event without a location still refreshes the selected location's objects."""
    page = chromium(1440, 900, overrides=FIXTURES, events=EVENTS)
    _ready(page)
    page.wait_js(f"{VIEW}.entities.markers.length > 0")
    _click(page, '[data-anchor="location:2"]')
    shop = f"{VIEW}.entities.objects.some(o => o.key === 'object:shop-bread')"
    page.wait_js(shop)
    reads = """window.__calls.filter(([method, path]) =>
        method === 'GET' && path === '/locations/2/objects').length"""
    assert page.js(reads) == 1
    page.js("window.__api['GET /locations/2/objects'].body = []")
    page.emit_world_events([{"id": 48002, "event_type": "ITEM_CONSUMED", "location_id": None,
                            "text": "Съедено", "game_timestamp": 1500, "payload": {}}])
    page.wait_js(f"{reads} === 2 && !({shop})")
    _no_script_errors(page)
