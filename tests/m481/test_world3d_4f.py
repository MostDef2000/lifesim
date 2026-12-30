"""PR-4F browser acceptance against production assets and a recorded API fixture."""

import json
import math
import os
import time
from pathlib import Path

import pytest
from tests.m307.journey_harness import CATALOG, CHAR1, DIALOGUE_START, NPC_IVAN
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
from tests.m481.test_world3d_4c import _click_text
from tests.m481.test_world3d_4e import (
    ACTIONS,
    ANCHOR2,
    ANCHOR7,
    BASE,
    HUD_SELECTORS,
    QUOTES,
    ROUTE,
    VIEW,
    WORLD_FAST,
    _frames,
    _hover_anchor,
    _hover_quoted,
    _wheel_zoom,
)

__all__ = ["chromium"]

FRAME = f"{DEBUG}.getInteractionFrame"
SCRATCH = Path(os.environ.get("LIFESIM_PR4F_SCRATCH", "/tmp/opencode/lifesim-pr4f"))


def _intersects(a, b):
    return (a["left"] < b["right"] and a["right"] > b["left"]
            and a["top"] < b["bottom"] and a["bottom"] > b["top"])


def _host_rect(page, selector):
    return page.js(f"""(() => {{
      const host = document.querySelector('.world3d-host');
      const el = document.querySelector({selector!r});
      if (!host || !el || el.hidden || el.getClientRects().length === 0) return null;
      const h = host.getBoundingClientRect(), r = el.getBoundingClientRect();
      return {{ left: r.left - h.left, right: r.right - h.left,
                top: r.top - h.top, bottom: r.bottom - h.top,
                width: r.width, height: r.height }};
    }})()""")


def _stable_hud_placement(page, selector):
    sample = f"""(() => {{
        const host = document.querySelector('.world3d-host').getBoundingClientRect();
        const rect = n => {{
          const r = n.getBoundingClientRect();
          return {{ left: r.left - host.left, right: r.right - host.left,
                    top: r.top - host.top, bottom: r.bottom - host.top, width: r.width }};
        }};
        const node = document.querySelector({selector!r});
        const hud = [...document.querySelectorAll({HUD_SELECTORS!r})]
          .filter(n => n.checkVisibility()).map(rect)
          .filter(r => r.right > r.left && r.bottom > r.top);
        return [{DEBUG}.frameCount, node?.checkVisibility() ? rect(node) : null, hud];
    }})()"""
    deadline = time.monotonic() + 10
    previous_frame, previous_box = None, None
    # Placement can use the preceding frame's obstacles; require two rendered samples.
    while time.monotonic() < deadline:
        frame, box, hud = page.js(sample)
        if box and hud and not any(_intersects(box, rect) for rect in hud):
            if frame != previous_frame and box == previous_box:
                return box, hud
            previous_frame, previous_box = frame, box
        else:
            previous_frame, previous_box = None, None
        time.sleep(0.05)
    raise AssertionError(f"{selector} did not settle clear of HUD: {box=}, {hud=}")


def _reload_world(page):
    """Fresh page boot: clears diagnostics status/measurement for later frames."""
    page.call("Page.reload", {"ignoreCache": True})
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            if page.js("""document.readyState === 'complete'
              && !!document.querySelector('.world-shell')
              && document.querySelector('.world3d-host')?.__world3d?.frameCount > 2"""):
                return
        except AssertionError:
            pass
        time.sleep(0.05)
    raise AssertionError("reload did not reach a ready 3D world")


@pytest.mark.parametrize("query", ["", "?view3d=1"])
def test_3d_mounts_by_default_and_explicitly(chromium, query):
    """Given World, when no opt-out is sent, then the 3D canvas renders."""
    page = chromium(1440, 900, query)
    _ready(page)
    assert page.js("document.querySelector('.world3d-canvas').checkVisibility()")
    assert not page.js("document.querySelector('.map-card').checkVisibility()")
    _no_script_errors(page)


@pytest.mark.parametrize("failure", ["fail_init", "fail_vendor"])
def test_failure_keeps_dom_map_without_remount_loop(chromium, failure):
    """Given a failed backend or module load, then the DOM map remains usable."""
    page = chromium(1440, 900, "", **{failure: True})
    page.wait_js("document.querySelector('.world3d-unavailable')?.checkVisibility()")
    _click(page, ".map-card .anchor[data-loc-id]")
    page.wait_js("!!document.querySelector('#poi-card')")
    page.js("location.hash = '#/location/1'")
    page.wait_js("!!document.querySelector('.place-shell')")
    page.js("location.hash = '#/world'")
    page.wait_js("document.querySelector('.world-shell .map-card')?.checkVisibility()")
    assert not page.js("!!document.querySelector('.world3d-host')")
    assert page.js("""performance.getEntriesByType('resource').filter(
        entry => entry.name.endsWith('/vendor/three/three.webgpu.js')).length""") == 1
    _no_script_errors(page)


def _frame_at(page, selector):
    return page.js(f"""(() => {{
      const box = document.querySelector({selector!r}).getBoundingClientRect();
      return {FRAME}({{ x: (box.left + box.right) / 2, y: (box.top + box.bottom) / 2 }});
    }})()""")


def test_frame_matches_render_and_card_delegates_actions(chromium):
    page = chromium(1440, 900, "", overrides=BASE)
    _ready(page)
    page.wait_js(f"document.querySelector({ANCHOR2!r})?.checkVisibility()")
    frame = _frame_at(page, ANCHOR2)
    assert frame["version"] == 1
    assert set(frame["camera"]) == {
        "position", "target", "yaw", "pitch", "distance", "projectionMatrix",
    }
    for key in ("position", "target"):
        assert set(frame["camera"][key]) == {"x", "y", "z"}
        assert all(map(math.isfinite, frame["camera"][key].values()))
    assert len(frame["camera"]["projectionMatrix"]) == 16
    assert all(map(math.isfinite, frame["camera"]["projectionMatrix"]))
    assert all(math.isfinite(frame["camera"][key]) for key in ("yaw", "pitch", "distance"))
    assert frame["hit"]["entityId"] == "location:2"
    assert len(frame["hit"]["point"]) == 3 and all(map(math.isfinite, frame["hit"]["point"]))
    assert math.isfinite(frame["hit"]["depth"]) and frame["hit"]["depth"] > 0
    assert frame["viewport"] == page.js("""(() => {
      const {width, height} = document.querySelector('.world3d-canvas').getBoundingClientRect();
      return {width, height};
    })()""")
    assert page.js(f"""(() => {{
      const box = document.querySelector('.world3d-canvas').getBoundingClientRect();
      return JSON.stringify({FRAME}().hit) === JSON.stringify(
        {FRAME}({{x: box.left + box.width / 2, y: box.top + box.height / 2}}).hit);
    }})()""")
    assert page.js(f"{FRAME}({{x: -50, y: -50}}).hit") is None
    assert page.js(f"""(() => {{
      const locations = Array.from(document.querySelectorAll(
        '.world3d-location:not([hidden]), .world3d-pin:not([hidden])'),
        n => n.dataset.anchor || n.dataset.pin);
      const meshes = {VIEW}.entities.characters.filter(c => c.visible && c.projection?.body)
        .map(c => c.key);
      const actual = {FRAME}().visibleEntityIds;
      const expected = [...new Set([...locations, ...meshes])].sort();
      return JSON.stringify(actual) === JSON.stringify(expected);
    }})()""")
    _frames(page)
    assert page.js(f"{FRAME}().frameRevision") > frame["frameRevision"]
    assert page.js(f"{FRAME}().frameRevision === {DEBUG}.frameCount")

    page.js(f"{DEBUG}.selectEntity('character:1')")
    assert page.js("!!document.querySelector('.world3d-card')")
    assert not page.js("!!document.querySelector('.world3d-card-slot')")
    assert page.js(f"""(() => {{
      window.__hooks = [];
      window.world3dHooks.onEntitySelected = entity => window.__hooks.push([entity]);
      window.world3dHooks.onEntityAction = (entity, action) =>
        window.__hooks.push([entity, action]);
      {DEBUG}.selectEntity('character:1');
      const slot = document.querySelector('.world3d-card-slot');
      if (!slot || slot.childElementCount) return false;
      const button = document.createElement('button');
      button.dataset.entityAction = 'inspect';
      const label = document.createElement('span');
      label.textContent = 'Inspect';
      button.append(label);
      slot.append(button);
      label.click();
      return true;
    }})()""")
    name = page.js("window.__api['GET /characters/1'].body.name")
    hero = {
        "key": "character:1", "kind": "character", "id": "1", "name": name,
        "locationId": 1, "here": True, "role": "hero",
    }
    assert page.js("window.__hooks") == [[hero], [hero, "inspect"]]
    _no_script_errors(page)


def test_recorded_garden_to_pier(chromium):
    """Scenario: Garden to pier
      Given an idle hero at the garden and a reachable pier
      When the traveler hovers, fixes and confirms the pier route
      Then exactly one MOVE carries the quote context and the hero advances
      And zoom at the near limit opens the lens at the hit entity mid-route
      And after arrival the pier conversation reuses the scene and camera
    """
    garden = {"id": 8, "name": "Сад", "type": "garden", "x": 44, "y": 53,
              "parent_id": 1, "occupants": []}
    pier = {**CATALOG[-1], "occupants": [NPC_IVAN]}
    catalog = [*CATALOG[:-1], pier, garden]
    start_char = {**CHAR1, "location_id": garden["id"]}
    end_char = {**start_char, "location_id": pier["id"]}
    quote_context = {"origin_location_id": 8, "destination_id": 7,
                     "price": 0, "path_hash": "garden-pier"}
    quote = {"destination_id": 7, "origin_id": 8, "path": [8, 7], "price": 0,
             "price_unit": "free", "eta_game_minutes": 45, "obstacles": [],
             "alternatives": [], "quote_context": quote_context}
    observations = "/visual/observations"
    overrides = {
        **BASE, "GET /world": _reply({**WORLD_FAST, "is_paused": True}),
        "GET /locations": _reply(catalog),
        "GET /locations/8/objects": _reply([]),
        "GET /characters/1": _reply(start_char),
        "GET /characters/by-user/1": _reply([start_char]),
        "POST /travel/quote": _reply({"detail": "ROUTE_UNREACHABLE"}, 422),
        f"POST {observations}": _reply({"observation": {"id": "1", "status": "failed"}}),
        "POST /dialogue/start": _reply(DIALOGUE_START),
    }
    page = chromium(1920, 1080, "", overrides=overrides)
    _ready(page)
    frame_dir = SCRATCH / "frames"
    manifest = {}

    def record(number, name, state):
        _frames(page, 2)
        facts = page.js(f"""({{
          frame: {FRAME}(), route: {ROUTE}.state, view: {VIEW}.view, band: {VIEW}.band,
        }})""")
        _screenshot(page, 1920, 1080, name, scratch=frame_dir, prefix=number)
        manifest[number] = {"file": f"{number}-{name}.png", "state": state, **facts}
        (frame_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        (SCRATCH / "request-sequence.json").write_text(
            json.dumps(page.js("window.__calls"), ensure_ascii=False, indent=2) + "\n")

    def stub(key, body):
        page.js(f"window.__api[{key!r}] = {json.dumps(_reply(body))}")

    def snapshot(char, timestamp, tasks):
        world = {**WORLD_FAST, "is_paused": True, "game_timestamp": timestamp}
        for key, body in (("GET /world", world), ("GET /characters/1", char),
                          ("GET /characters/by-user/1", [char]),
                          ("GET /characters/1/tasks", tasks)):
            stub(key, body)
        page.js(f"{DEBUG}.applySnapshot(...{json.dumps([world, catalog, char, tasks])})")
        _frames(page, 2)

    record("03", "world", "whole island")
    camera = manifest["03"]["frame"]["camera"]
    _click(page, ".world3d-help-btn")
    record("45", "help", "mouse and keyboard help")
    page.press("Escape", "Escape", 27)
    page.wait_js("document.querySelector('.world3d-help').hidden")
    page.wait_js("Number(document.querySelector('.world3d-diag-fps').textContent) > 0")
    record("47", "diag", "live diagnostics")
    # Frame 48 is captured immediately after 47 on the unchanged far/island
    # baseline; a fresh page then clears the measurement so frames 06-11 show
    # the idle diagnostics panel.
    _click(page, ".world3d-diag-measure")
    assert "Идёт запись" in page.js("document.querySelector('.world3d-diag-status').textContent")
    record("48", "measure", "measurement running")
    assert manifest["48"]["band"] == "far", manifest["48"]
    assert manifest["48"]["route"] == "idle", manifest["48"]
    assert manifest["48"]["frame"]["camera"] == camera, manifest["48"]["frame"]["camera"]
    assert manifest["48"]["frame"]["camera"]["distance"] == 115
    _reload_world(page)
    _ready(page)
    _wheel_zoom(page, 70)
    page.wait_js(f"{VIEW}.band === 'mid'")
    record("06", "region", "settlement and surroundings")
    assert manifest["06"]["frame"]["camera"]["distance"] < camera["distance"]
    _wheel_zoom(page, 115)
    page.wait_js(f"document.querySelector({ANCHOR7!r})?.checkVisibility()")
    _click(page, ANCHOR7)
    page.wait_js("!!document.querySelector('#poi-card')")
    page.wait_js("document.querySelector('#poi-card')?.classList.contains('world3d-card-placed')")
    record("07", "place", "pier selected from afar")
    card, hud = _stable_hud_placement(page, "#poi-card")
    label = _host_rect(page, ANCHOR7)
    footprint = page.js(f"{DEBUG}.projectFootprint('location:7')")
    assert card and label and footprint and hud, (card, label, footprint, hud)
    assert card["width"] <= 440, card
    assert "Причал" in page.js(f"document.querySelector({ANCHOR7!r}).textContent")
    assert not _intersects(card, label), (card, label)
    assert not _intersects(card, footprint), (card, footprint)
    for rect in hud:
        assert not _intersects(card, rect), (card, rect, hud)
    page.press("Escape", "Escape", 27)
    _hover_anchor(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'unavailable'")
    page.wait_js("!!document.querySelector('.world3d-route-pin:not([hidden])')")
    _frames(page, 2)
    blocked = page.js(f"""(() => {{
      const host = document.querySelector('.world3d-host').getBoundingClientRect();
      const pin = document.querySelector('.world3d-route-pin');
      const head = document.querySelector('.world3d-route-pin-head');
      const chip = document.querySelector('.world3d-route-chip');
      const cancel = document.querySelector('.world3d-route-cancel');
      const rect = (node) => {{
        const r = node.getBoundingClientRect();
        return {{ left: r.left, right: r.right, top: r.top, bottom: r.bottom,
                  width: r.width, height: r.height,
                  cx: r.left + r.width / 2, cy: r.top + r.height / 2 }};
      }};
      const p = rect(pin), h = rect(head), c = rect(chip);
      const hit = document.elementFromPoint(h.cx, h.cy);
      const dest = {DEBUG}.projectEntity('location:2');
      const style = getComputedStyle(head);
      return {{
        pinHidden: pin.hidden, blockedClass: pin.classList.contains('world3d-route-pin-blocked'),
        pin: p, head: h, chip: c,
        dest: dest && {{ x: dest.x + host.left, y: dest.y + host.top }},
        pinBottomLocal: p.bottom - host.top,
        centerDistance: Math.hypot(c.cx - p.cx, c.cy - p.cy),
        pinHit: !!hit && (hit === head || pin.contains(hit)),
        headBorder: style.borderColor, headBackground: style.backgroundColor,
        chipText: chip.innerText,
        cancelVisible: !cancel.hidden && cancel.checkVisibility()
          && cancel.textContent.trim() === 'Отмена',
      }};
    }})()""")
    assert not blocked["pinHidden"] and blocked["blockedClass"], blocked
    assert blocked["pinHit"], blocked
    assert abs(blocked["pinBottomLocal"] - blocked["dest"]["y"]) <= 3, blocked
    assert blocked["centerDistance"] <= 220, blocked
    assert "Маршрут недоступен" in blocked["chipText"], blocked
    assert blocked["cancelVisible"], blocked
    assert blocked["headBorder"] == "rgb(223, 112, 82)", blocked
    assert blocked["headBackground"] in ("rgba(0, 0, 0, 0)", "transparent"), blocked
    record("10", "blocked", "unreachable alternative")
    page.press("Escape", "Escape", 27)
    stub("POST /travel/quote", quote)
    _hover_quoted(page, ANCHOR7, 7)
    _click(page, ANCHOR7)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    assert page.js(ACTIONS) == []
    record("08", "route", "pier route fixed, awaiting confirmation")
    _stable_hud_placement(page, ".world3d-route-chip")
    _click(page, ".world3d-route-confirm")
    page.wait_js(f"{ROUTE}.state === 'moving'")
    page.wait_js("""(() => {
      const toast = document.querySelector('#toast');
      return !!toast && !toast.classList.contains('hidden')
        && toast.textContent.includes('Маршрут принят');
    })()""")
    toast_geom = page.js("""(() => {
      const toast = document.querySelector('#toast');
      const nav = document.querySelector('.world-pill');
      const t = toast.getBoundingClientRect(), n = nav.getBoundingClientRect();
      return { toastBottom: t.bottom, toastTop: t.top, toastLeft: t.left, toastRight: t.right,
               navTop: n.top, navBottom: n.bottom, navLeft: n.left, navRight: n.right,
               bottom: getComputedStyle(toast).bottom,
               active: document.querySelector('.world-shell')
                 .classList.contains('world3d-active') };
    })()""")
    assert toast_geom["active"], toast_geom
    assert toast_geom["toastBottom"] <= toast_geom["navTop"] + 0.5, toast_geom
    assert toast_geom["bottom"] == "128px", toast_geom
    assert page.js(ACTIONS + "[0][2].quote_context") == quote_context

    active = {"id": 44101, "task_type": "MOVE", "status": "active",
              "started_at": 1500, "ends_at": 1560, "parameters": {"path": [8, 7]}}
    tasks = {"active": [active], "planned": [], "recent_terminal": []}
    hero = f"{VIEW}.entities.characters.find(c => c.role === 'hero')"
    snapshot(start_char, 1510, tasks)
    early = page.js(hero)
    snapshot(start_char, 1530, tasks)
    later = page.js(hero)
    assert math.hypot(later["x"] - early["x"], later["z"] - early["z"]) > 2
    record("09", "walking", "hero progressing on the confirmed route")

    # Focus and zoom to the near limit, then use the actual wheel bridge.
    _click(page, ".world3d-portrait")
    for _ in range(5):
        if page.js(f"{FRAME}().zoom.atLimit"):
            break
        _wheel_zoom(page, 24)
    assert page.js(f"{FRAME}().zoom.atLimit")
    page.wait_js(f"{VIEW}.band === 'near'")
    # Crossing a LOD band resyncs the stage from the app's last poll.
    snapshot(start_char, 1530, tasks)
    _click(page, ".world3d-portrait")
    _frames(page)
    point = page.js(f"""(() => {{
      const box = document.querySelector('.world3d-canvas').getBoundingClientRect();
      const body = {hero}.projection.body;
      return body && {{x: box.left + body.x, y: box.top + body.y}};
    }})()""")
    assert point
    hit = page.js(f"{FRAME}({json.dumps(point)}).hit")
    assert hit["entityId"] == "character:1"
    _pointer(page, "mouseWheel", point["x"], point["y"], deltaX=0, deltaY=-120)
    page.wait_js(f"{FRAME}().wheel.lensOpen")
    assert page.js(f"{FRAME}().wheel") == {"lensOpen": True, "lensHook": "bridge"}
    assert page.js(f"{ROUTE}.state") == "moving"
    requests = page.js("window.__calls")
    lens_calls = [row for row in requests if row[:2] == ["POST", observations]]
    assert len(lens_calls) == 1 and lens_calls[0][2]["target"] == {"kind": "character", "id": "1"}
    page.press("Escape", "Escape", 27)
    page.wait_js(f"!{FRAME}().wheel.lensOpen")

    snapshot(end_char, 1560, {"active": [], "planned": [],
                             "recent_terminal": [{**active, "status": "completed"}]})
    page.wait_js(f"{ROUTE}.state === 'arrived'")
    assert page.js(QUOTES + ".map(call => call[2].location_id)") == [2, 7]
    assert len(page.js(ACTIONS)) == 1
    page.js(f"window.__passRuntime = {DEBUG}; location.hash = '#/location/7'")
    page.wait_js(f"{VIEW}.view === 'place'")
    record("11", "near", "arrived at pier; place actions available")
    diag = page.js("""(() => {
      const box = document.querySelector('.place-shell .world3d-diag');
      const measure = document.querySelector('.place-shell .world3d-diag-measure');
      const exp = document.querySelector('.place-shell .world3d-diag-export');
      if (!box || !measure || !exp) return null;
      const d = box.getBoundingClientRect();
      const m = measure.getBoundingClientRect();
      const e = exp.getBoundingClientRect();
      const within = (r) => r.left >= d.left - 0.5 && r.right <= d.right + 0.5
        && r.top >= d.top - 0.5 && r.bottom <= d.bottom + 0.5;
      return {
        rect: { top: d.top, left: d.left, right: d.right, bottom: d.bottom,
                width: d.width, height: d.height },
        scrollTop: box.scrollTop, scrollHeight: box.scrollHeight, clientHeight: box.clientHeight,
        measureText: measure.textContent.trim(),
        exportText: exp.textContent.trim(),
        measureVisible: measure.checkVisibility(), exportVisible: exp.checkVisibility(),
        measureWithin: within(m), exportWithin: within(e),
      };
    })()""")
    assert diag, "place diagnostics panel and its buttons must exist"
    assert diag["scrollTop"] == 0 and diag["scrollHeight"] <= diag["clientHeight"] + 1, diag
    assert diag["measureVisible"] and diag["exportVisible"], diag
    assert diag["measureText"] == "Замерить 20 с" and diag["exportText"] == "Экспорт JSON", diag
    assert diag["measureWithin"] and diag["exportWithin"], diag
    pier_camera = manifest["11"]["frame"]["camera"]
    # The conversation canvas expands; projection adapts to its viewport.
    pose = {k: v for k, v in pier_camera.items() if k != "projectionMatrix"}
    assert _click_text(page, ".place-shell button", "Поговорить")
    page.wait_js(f"{VIEW}.view === 'conversation'")
    assert page.js(f"{DEBUG} === window.__passRuntime")
    assert page.js(f"(({{projectionMatrix, ...pose}}) => pose)({FRAME}().camera)") == pose
    _click(page, '.ctx-topbar a[href="#/location/7"]')
    page.wait_js(f"{VIEW}.view === 'place'")
    _frames(page)
    assert page.js(f"{DEBUG} === window.__passRuntime")
    assert page.js(f"{FRAME}().camera") == pier_camera
    requests = page.js("window.__calls")
    (SCRATCH / "request-sequence.json").write_text(
        json.dumps(requests, ensure_ascii=False, indent=2) + "\n")
    assert set(manifest) == {"03", "06", "07", "08", "09", "10", "11", "45", "47", "48"}
    saved = json.loads((frame_dir / "manifest.json").read_text())
    assert set(saved) == set(manifest)
    for entry in saved.values():
        assert "frame" in entry and "state" in entry, entry
        image = (frame_dir / entry["file"]).read_bytes()
        assert image[:8] == b"\x89PNG\r\n\x1a\n", entry["file"]
        assert (int.from_bytes(image[16:20], "big"),
                int.from_bytes(image[20:24], "big")) == (1920, 1080), entry["file"]
    _no_script_errors(page)
