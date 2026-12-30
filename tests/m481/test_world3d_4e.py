"""PR-4E (#479): 3D travel interaction — hover quote, fix, confirm with
quote_context, 409 ROUTE_STALE recovery, stop, reroute and the accessible
keyboard equivalent against the PR-4D backend contract.

Browser scenarios run against the real production assets in SwiftShader
Chromium via the m479 harness. The DOM Living Map (no ?view3d=1) never
issues /travel/quote calls (m452/m453 pins untouched).
"""

import base64
import json
import subprocess
from pathlib import Path

import pytest
from tests.m440.test_goal_tasks_browser import _enter
from tests.m441.test_thoughts_browser import _reply
from tests.m479.test_browser import (
    DEBUG,
    _click,
    _no_script_errors,
    _pointer,
    _ready,
    chromium,
)
from tests.m480.test_browser import EVENTS, FIXTURES

__all__ = ["chromium"]

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "backend/app/web"
SCRATCH = Path("/tmp/opencode/lifesim-pr4e")
VIEW = f"{DEBUG}.getViewContext()"
ROUTE = f"{VIEW}.route"
ACTIONS = ("window.__calls.filter(([method, path]) => "
           "method === 'POST' && path === '/actions')")
QUOTES = ("window.__calls.filter(([method, path]) => "
          "method === 'POST' && path === '/travel/quote')")
STOPS = ("window.__calls.filter(([method, path]) => "
         "method === 'POST' && path === '/travel/stop')")
REROUTES = ("window.__calls.filter(([method, path]) => "
            "method === 'POST' && path === '/travel/reroute')")
ANCHOR2 = '[data-anchor="location:2"]'
ANCHOR3 = '[data-anchor="location:3"]'

QUOTE2 = {
    "destination_id": 2,
    "origin_id": 1,
    "path": [1, 2],
    "price": 0,
    "price_unit": "free",
    "eta_game_minutes": 20,
    "obstacles": [],
    "alternatives": [],
    "quote_context": {
        "origin_location_id": 1, "destination_id": 2,
        "price": 0, "path_hash": "hash-2",
    },
}
QUOTE3 = {
    "destination_id": 3,
    "origin_id": 1,
    "path": [1, 3],
    "price": 0,
    "price_unit": "free",
    "eta_game_minutes": 35,
    "obstacles": [],
    "alternatives": [],
    "quote_context": {
        "origin_location_id": 1, "destination_id": 3,
        "price": 0, "path_hash": "hash-3",
    },
}
FRESH2 = {
    **QUOTE2,
    "eta_game_minutes": 25,
    "quote_context": {
        "origin_location_id": 1, "destination_id": 2,
        "price": 0, "path_hash": "hash-2-fresh",
    },
}
STALE_BODY = {"detail": "ROUTE_STALE", "quote": FRESH2}
# Longer routes for the round-2 UI evidence: settlement → pier (desktop) and a
# multi-waypoint settlement loop (mobile where the pier anchor is off-band).
QUOTE7 = {
    "destination_id": 7,
    "origin_id": 1,
    "path": [1, 7],
    "price": 0,
    "price_unit": "free",
    "eta_game_minutes": 45,
    "obstacles": [],
    "alternatives": [],
    "quote_context": {
        "origin_location_id": 1, "destination_id": 7,
        "price": 0, "path_hash": "hash-7",
    },
}
QUOTE5 = {
    "destination_id": 5,
    "origin_id": 1,
    "path": [1, 2, 3, 5],
    "price": 0,
    "price_unit": "free",
    "eta_game_minutes": 30,
    "obstacles": [],
    "alternatives": [],
    "quote_context": {
        "origin_location_id": 1, "destination_id": 5,
        "price": 0, "path_hash": "hash-5-long",
    },
}
ANCHOR5 = '[data-anchor="location:5"]'
ANCHOR7 = '[data-anchor="location:7"]'
MOBILE_QUOTE7 = {
    **QUOTE7,
    "path": [1, 2, 3, 7],
    "eta_game_minutes": 50,
    "quote_context": {
        "origin_location_id": 1, "destination_id": 7,
        "price": 0, "path_hash": "hash-7-mobile",
    },
}
WORLD_FAST = {
    "id": 1, "seed": 42, "game_timestamp": 1500, "day": 2, "population": 3,
    "time_scale": 600, "is_paused": False, "presence_authority_enabled": False,
}
HUD_SELECTORS = (
    ".m3-hero, .world3d-diag, .world-pill, .m3-toppill, .world3d-compass, "
    ".world3d-help-btn, .world-panel, .welcome-card, .place-context, "
    ".place-topbar, .world3d-chat-dock, .topbar.m3-hud"
)

BASE = {
    **FIXTURES,
    "POST /actions": _reply({"task_id": 44101, "task_type": "MOVE", "status": "active"}),
    "POST /travel/quote": _reply(QUOTE2),
    "POST /travel/stop": _reply({"task_id": 44101, "task_type": "MOVE",
                                 "status": "cancelled", "location_id": 1}),
    "POST /travel/reroute": _reply({"task_id": 44102, "task_type": "MOVE",
                                    "status": "active", "destination_id": 3,
                                    "eta_game_minutes": 35, "interrupted_task_id": 44101}),
    "GET /characters/101/roles": _reply({"roles": []}),
    "GET /characters/101/relationships": _reply([]),
    "GET /characters/1/relationships": _reply([]),
    "GET /visual/characters/101/portrait": _reply({"detail": "not found"}, 404),
}


def _frames(page, count=3):
    target = page.js(f"{DEBUG}.frameCount") + count
    page.wait_js(f"{DEBUG}.frameCount >= {target}")


def _anchor_center(page, selector):
    point = page.js(f"""(() => {{
      const el = document.querySelector({selector!r});
      if (!el || el.hidden || !el.checkVisibility()) return null;
      const r = el.getBoundingClientRect();
      return [r.left + r.width / 2, r.top + r.height / 2];
    }})()""")
    assert point, f"visible anchor required: {selector}"
    return point


def _dispatch_pointer_hover(page, selector):
    """CI-load-proof hover: an explicit pointermove immediately followed by
    pointerover in the same task (the production hover gate accepts
    pointerover within 250ms of a recent pointermove). Returns the quote call
    count read synchronously in that task (the debounce cannot fire yet)."""
    return page.js(f"""(() => {{
      const el = document.querySelector({selector!r});
      if (!el) return -1;
      const r = el.getBoundingClientRect();
      const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
      document.dispatchEvent(new PointerEvent('pointermove', {{
        bubbles: true, clientX: cx, clientY: cy, pointerType: 'mouse',
      }}));
      el.dispatchEvent(new PointerEvent('pointerover', {{
        bubbles: true, clientX: cx, clientY: cy, pointerType: 'mouse',
      }}));
      return window.__calls.filter(([method, path]) =>
        method === 'POST' && path === '/travel/quote').length;
    }})()""")


def _hover_anchor(page, selector):
    _pointer(page, "mouseMoved", 8, 8)
    x, y = _anchor_center(page, selector)
    _pointer(page, "mouseMoved", x, y)
    _dispatch_pointer_hover(page, selector)
    _frames(page, 2)


def _wait_quote(page, location_id):
    page.wait_js(f"{ROUTE}.state === 'quoted' && "
                 f"String({ROUTE}.destinationId) === '{location_id}'", timeout=30)


def _hover_quoted(page, selector=ANCHOR2, location_id=2):
    _hover_anchor(page, selector)
    _wait_quote(page, location_id)
    # Real pointer leaves the anchor after the quote lands (the chip reflows
    # the label); the quoted route stays visible until confirm/cancel.
    _pointer(page, "mouseMoved", 8, 8)


def _save(page, name):
    SCRATCH.mkdir(parents=True, exist_ok=True)
    image = base64.b64decode(page.call("Page.captureScreenshot", {"format": "png"})["data"])
    (SCRATCH / f"{name}.png").write_bytes(image)


def _route_visual(page):
    return page.js("""(() => {
      const layer = document.querySelector('.world3d-route-layer');
      const line = document.querySelector('.world3d-route-line polyline');
      const chip = document.querySelector('.world3d-route-chip');
      const pin = document.querySelector('.world3d-route-pin');
      const live = document.querySelector('.world3d-route-live');
      return {
        layerHidden: !layer || layer.hidden,
        points: line ? line.getAttribute('points') : '',
        chipHidden: !chip || chip.hidden,
        chipText: chip ? chip.innerText : '',
        pinHidden: !pin || pin.hidden,
        live: live ? live.textContent : '',
      };
    })()""")


def _rects_intersect(a, b):
    return (a["left"] < b["right"] and a["right"] > b["left"]
            and a["top"] < b["bottom"] and a["bottom"] > b["top"])


def _host_rect(page, selector):
    return page.js(f"""(() => {{
      const el = document.querySelector({selector!r});
      if (!el || el.hidden) return null;
      const host = document.querySelector('.world3d-host').getBoundingClientRect();
      const r = el.getBoundingClientRect();
      return {{ left: r.left - host.left, right: r.right - host.left,
                top: r.top - host.top, bottom: r.bottom - host.top,
                width: r.width, height: r.height }};
    }})()""")


def _visible_label_rects(page):
    return page.js("""(() => {
      const host = document.querySelector('.world3d-host').getBoundingClientRect();
      return [...document.querySelectorAll('.world3d-anchor')]
        .filter(n => !n.hidden && n.checkVisibility() && n.getBoundingClientRect().width > 0)
        .map(n => {
          const r = n.getBoundingClientRect();
          return { key: n.dataset.anchor || '', left: r.left - host.left,
                   right: r.right - host.left, top: r.top - host.top,
                   bottom: r.bottom - host.top };
        });
    })()""")


def _assert_chip_clear_of_labels(page, require_labels=True):
    chip = _host_rect(page, ".world3d-route-chip")
    assert chip, "route chip must be visible"
    labels = _visible_label_rects(page)
    if require_labels:
        assert labels, "visible label rects are required for the clearance check"
    overlaps = [item for item in labels if _rects_intersect(chip, item)]
    assert overlaps == [], (chip, overlaps)
    return chip


def _hud_rects(page):
    return page.js(f"""(() => {{
      const host = document.querySelector('.world3d-host').getBoundingClientRect();
      return [...document.querySelectorAll({HUD_SELECTORS!r})]
        .filter(n => n.checkVisibility())
        .map(n => {{
          const r = n.getBoundingClientRect();
          return {{ cls: n.className, left: r.left - host.left, right: r.right - host.left,
                    top: r.top - host.top, bottom: r.bottom - host.top }};
        }})
        .filter(r => r.right > r.left && r.bottom > r.top);
    }})()""")


def _assert_chip_clear_of_hud(page):
    chip = _host_rect(page, ".world3d-route-chip")
    assert chip, "route chip must be visible"
    hud = _hud_rects(page)
    assert hud, "visible HUD rects are required for the clearance check"
    overlaps = [item for item in hud if _rects_intersect(chip, item)]
    assert overlaps == [], (chip, overlaps)
    return chip


def _assert_chip_buttons_hit_testable(page):
    result = page.js("""(() => {
      return [...document.querySelectorAll('.world3d-route-btn')]
        .filter(b => !b.hidden && b.checkVisibility())
        .map(b => {
          const r = b.getBoundingClientRect();
          const cx = (r.left + r.right) / 2, cy = (r.top + r.bottom) / 2;
          const hit = document.elementFromPoint(cx, cy);
          return { cls: b.className, tag: b.tagName,
                   hit: !!hit && (hit === b || b.contains(hit)),
                   hitCls: hit ? hit.className : null,
                   width: r.width, height: r.height };
        });
    })()""")
    assert result, "at least one route chip button must be visible"
    for item in result:
        assert item["hit"], item
        assert item["width"] >= 44 and item["height"] >= 44, item
    return result


def _pin_rect(page):
    return page.js("""(() => {
      const pin = document.querySelector('.world3d-route-pin');
      if (!pin || pin.hidden || !pin.checkVisibility()) return null;
      const host = document.querySelector('.world3d-host').getBoundingClientRect();
      const rect = (node) => {
        const r = node.getBoundingClientRect();
        return { left: r.left - host.left, right: r.right - host.left,
                 top: r.top - host.top, bottom: r.bottom - host.top,
                 width: r.width, height: r.height };
      };
      let out = rect(pin);
      const label = document.querySelector('.world3d-route-pin-label');
      if (label && !label.hidden && label.checkVisibility()) {
        const lr = rect(label);
        out = { left: Math.min(out.left, lr.left), right: Math.max(out.right, lr.right),
                top: Math.min(out.top, lr.top), bottom: Math.max(out.bottom, lr.bottom),
                width: Math.max(out.right, lr.right) - Math.min(out.left, lr.left),
                height: Math.max(out.bottom, lr.bottom) - Math.min(out.top, lr.top) };
      }
      return out;
    })()""")


def _assert_pin_clear_of_destination_label(page, selector):
    pin = _pin_rect(page)
    assert pin, "destination pin must be visible"
    label = _host_rect(page, selector)
    if label is not None:
        assert not _rects_intersect(pin, label), (pin, label)
    return pin, label


def _assert_chip_clear_of_pin(page):
    chip = _host_rect(page, ".world3d-route-chip")
    assert chip, "route chip must be visible"
    pin = _pin_rect(page)
    if pin is not None:
        assert not _rects_intersect(chip, pin), (chip, pin)
    return chip, pin


def _assert_pin_hit_testable(page):
    result = page.js("""(() => {
      const pin = document.querySelector('.world3d-route-pin');
      if (!pin || pin.hidden || !pin.checkVisibility()) return null;
      const r = pin.getBoundingClientRect();
      const cx = (r.left + r.right) / 2, cy = (r.top + r.bottom) / 2;
      const hit = document.elementFromPoint(cx, cy);
      return {
        hit: !!hit && (hit === pin || pin.contains(hit)),
        hitCls: hit ? hit.className : null,
        width: r.width, height: r.height,
      };
    })()""")
    assert result, "destination pin must be visible"
    assert result["hit"], result
    return result


def _assert_destination_label_not_under_chip(page, selector):
    chip = _host_rect(page, ".world3d-route-chip")
    assert chip, "route chip must be visible"
    label = _host_rect(page, selector)
    if label is None:
        # Hidden destination label is acceptable declutter (never under chip).
        state = page.js(f"""(() => {{
          const el = document.querySelector({selector!r});
          return {{ exists: !!el, hidden: !!el && el.hidden,
                    visible: !!el && !el.hidden && el.checkVisibility() }};
        }})()""")
        assert state["exists"] and not state["visible"], state
        return
    assert not _rects_intersect(chip, label), (chip, label)


def _assert_line_layer_below_anchors(page):
    layers = page.js("""(() => {
      const line = document.querySelector('.world3d-route-line-layer');
      const anchors = document.querySelector('.world3d-anchors');
      const ui = document.querySelector('.world3d-route-layer');
      if (!line || !anchors || !ui) return null;
      return {
        line: Number(getComputedStyle(line).zIndex),
        anchors: Number(getComputedStyle(anchors).zIndex),
        ui: Number(getComputedStyle(ui).zIndex),
      };
    })()""")
    assert layers, "route layers and anchors must exist"
    assert layers["line"] < layers["anchors"] < layers["ui"], layers
    assert layers["line"] == 1 and layers["ui"] == 20, layers
    return layers


def _polyline_metrics(page):
    return page.js("""(() => {
      const line = document.querySelector('.world3d-route-stroke');
      if (!line) return null;
      const pts = line.getAttribute('points').trim().split(/\\s+/).filter(Boolean)
        .map(pair => pair.split(',').map(Number));
      let length = 0;
      for (let i = 1; i < pts.length; i += 1) {
        length += Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]);
      }
      return { count: pts.length, length, points: pts };
    })()""")


def _hero_projection(page):
    return page.js(f"""(() => {{
      const hero = {VIEW}.entities.characters.find(c => c.role === 'hero');
      return hero && hero.projection && hero.projection.body
        ? hero.projection.body : null;
    }})()""")


def _wheel_zoom(page, distance):
    page.js(f"""(() => {{
      const canvas = document.querySelector('.world3d-canvas');
      const box = canvas.getBoundingClientRect();
      const deltaY = Math.log({distance} / {DEBUG}.getViewContext().distance) / 0.0015;
      canvas.dispatchEvent(new WheelEvent('wheel', {{
        deltaY, clientX: box.left + box.width / 2, clientY: box.top + box.height / 2,
        bubbles: true, cancelable: true,
      }}));
    }})()""")


def _drag_canvas(page, x0, y0, x1, y1):
    _pointer(page, "mousePressed", x0, y0, button="left", buttons=1, clickCount=1)
    _pointer(page, "mouseMoved", (x0 + x1) / 2, (y0 + y1) / 2, button="left", buttons=1)
    _pointer(page, "mouseMoved", x1, y1, button="left", buttons=1)
    _pointer(page, "mouseReleased", x1, y1, button="left", clickCount=1)


def _distance(a, b):
    return ((a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2) ** 0.5


def _install_active_move(page, path, *, started=100, ends=200,
                         game_ts=130, scale=600, paused=False):
    """Align the harness poll fixtures with the manual snapshot so a poll
    tick cannot overwrite the moving state mid-measurement."""
    world = page.js("window.__api['GET /world'].body")
    world = {**world, "game_timestamp": game_ts, "time_scale": scale,
             "is_paused": paused}
    page.js("window.__api['GET /world'] = "
            + json.dumps({"body": world, "status": 200}))
    tasks = {
        "planned": [],
        "recent_terminal": [],
        "active": [{
            "id": 44101, "status": "active", "task_type": "MOVE",
            "parameters": {"path": list(path)},
            "created_at": started, "started_at": started, "ends_at": ends,
        }],
    }
    page.js("window.__api['GET /characters/1/tasks'] = "
            + json.dumps({"body": tasks, "status": 200}))
    locations = page.js("window.__api['GET /locations'].body")
    world_literal = json.dumps({
        "game_timestamp": game_ts, "time_scale": scale, "is_paused": paused,
    })
    page.js(f"""{DEBUG}.applySnapshot({world_literal},
      {json.dumps(locations)},
      {{ id: '1', name: 'P', location_id: 1 }},
      {{ active: [{{ task_type: 'MOVE', started_at: {started}, ends_at: {ends},
                    parameters: {{ path: {json.dumps(list(path))} }} }}] }})""")


def _pin_state(page):
    return page.js("""(() => {
      const pin = document.querySelector('.world3d-route-pin');
      const head = document.querySelector('.world3d-route-pin-head');
      const label = document.querySelector('.world3d-route-pin-label');
      if (!pin || !head || !label) return null;
      const hr = head.getBoundingClientRect();
      const style = getComputedStyle(head);
      return {
        hidden: pin.hidden,
        fixed: pin.classList.contains('world3d-route-pin-fixed'),
        headWidth: hr.width, headHeight: hr.height,
        background: style.backgroundColor,
        labelHidden: label.hidden, labelText: label.textContent,
        labelVisible: !label.hidden && label.checkVisibility(),
      };
    })()""")


def _chip_buttons(page):
    return page.js("""(() => [...document.querySelectorAll('.world3d-route-btn')].map(b => {
      const r = b.getBoundingClientRect();
      return { cls: b.className, aria: b.getAttribute('aria-label'), text: b.textContent,
               hidden: b.hidden, disabled: b.disabled, tag: b.tagName,
               width: r.width, height: r.height };
    }))()""")


def test_hover_quote_single_call_and_route_visuals(chromium):
    """Pointer over a location anchor quotes once after the 250ms debounce,
    never posts /actions, and draws the polyline + ETA/price chip."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")
    # Debounce window: no quote yet right after the pointer moved onto the anchor
    # (read synchronously in the dispatch task so CI load cannot age the check).
    quotes_at_hover = _dispatch_pointer_hover(page, ANCHOR2)
    assert quotes_at_hover == 0, quotes_at_hover
    page.wait_js(f"{ROUTE}.state === 'quoted'", timeout=30)
    page.wait_js(QUOTES + ".length === 1")
    quote_calls = page.js(QUOTES)
    assert quote_calls[0][2] == {"character_id": "1", "location_id": 2}
    assert page.js(ACTIONS) == []
    assert page.js("window.__calls.some(([, p]) => p === '/travel/plan')") is False
    assert page.js(f"{ROUTE}.destinationId") == "2"
    assert page.js(f"{ROUTE}.path") == [1, 2]

    _frames(page, 2)
    visual = _route_visual(page)
    assert not visual["layerHidden"], visual
    assert not visual["chipHidden"] and "20" in visual["chipText"], visual
    assert "бесплатно" in visual["chipText"], visual
    assert visual["points"] and len(visual["points"].split()) >= 2, visual
    assert not visual["pinHidden"], visual
    assert "20" in visual["live"] and "бесплатно" in visual["live"], visual
    buttons = {b["cls"].split()[-1]: b for b in _chip_buttons(page)}
    assert buttons["world3d-route-confirm"]["tag"] == "BUTTON"
    assert buttons["world3d-route-confirm"]["aria"] == "Подтвердить маршрут"
    assert buttons["world3d-route-stop"]["aria"] == "Остановить движение"
    assert buttons["world3d-route-cancel"]["aria"] == "Отменить маршрут"
    for key in ("world3d-route-confirm", "world3d-route-stop", "world3d-route-cancel"):
        assert buttons[key]["tag"] == "BUTTON" and buttons[key]["aria"], buttons[key]
    # Every visible chip button meets the 44px touch target (cancel is the
    # action offered in the quoted state; confirm unlocks on fix, stop on move).
    cancel = buttons["world3d-route-cancel"]
    assert not cancel["hidden"] and cancel["width"] >= 44 and cancel["height"] >= 44, cancel
    min_box = page.js("""(() => [...document.querySelectorAll('.world3d-route-btn')]
      .map(b => [getComputedStyle(b).minWidth, getComputedStyle(b).minHeight]))()""")
    assert all(w == "44px" and h == "44px" for w, h in min_box), min_box

    # Hovering a character/object anchor never quotes.
    hover_calls_before = len(page.js(QUOTES))
    page.js("""(() => {
      const el = document.querySelector('.world3d-character')
        || document.querySelector('.world3d-occupant');
      if (!el) return;
      el.dispatchEvent(new PointerEvent('pointerover', { bubbles: true }));
    })()""")
    page.js("new Promise(r => setTimeout(r, 400))", await_promise=True)
    assert len(page.js(QUOTES)) == hover_calls_before
    assert page.js(ACTIONS) == []
    _save(page, "desktop-hover-quote")
    _no_script_errors(page)


def test_click_fix_confirm_move_and_hero_progresses(chromium):
    """Click1 fixes the quote with zero writes; click2 sends one MOVE with the
    exact quote_context; the hero then interpolates along the quote path."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")
    _hover_quoted(page, ANCHOR2, 2)

    _click(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    assert page.js(ACTIONS) == []
    assert page.js(f"{ROUTE}.quoteContext") == QUOTE2["quote_context"]
    chip_text = page.js("document.querySelector('.world3d-route-chip').innerText")
    assert "зафиксирован" in chip_text.lower(), chip_text
    confirm = page.js("""(() => {
      const b = document.querySelector('.world3d-route-confirm');
      const r = b.getBoundingClientRect();
      return { hidden: b.hidden, disabled: b.disabled, width: r.width, height: r.height };
    })()""")
    assert not confirm["hidden"] and not confirm["disabled"], confirm
    assert confirm["width"] >= 44 and confirm["height"] >= 44, confirm
    _frames(page, 2)
    _save(page, "desktop-fixed-route")

    _click(page, ANCHOR2)
    page.wait_js(ACTIONS + ".length === 1")
    page.wait_js(f"{ROUTE}.state === 'moving'")
    move = page.js(ACTIONS + "[0][2]")
    assert move["action_type"] == "MOVE"
    assert move["params"] == {"location_id": 2}
    assert move["quote_context"] == QUOTE2["quote_context"]
    assert page.js(QUOTES).__len__() == 1
    assert page.js(STOPS) == []
    assert page.js(REROUTES) == []

    # Moving state keeps the route line; the hero interpolates along the path.
    _frames(page, 2)
    visual = _route_visual(page)
    assert not visual["chipHidden"] and not visual["layerHidden"], visual
    assert visual["points"], visual
    start = page.js("""(async () => {
      const { layoutPosition } = await import('/static/world3d/layout.js');
      const body = window.__api['GET /locations'].body;
      return { one: layoutPosition(body.find(l => l.id === 1)),
                two: layoutPosition(body.find(l => l.id === 2)) };
    })()""", await_promise=True)
    world_ts = WORLD_FAST["game_timestamp"]
    started, ends = world_ts - 10, world_ts + 600
    midpoint = (started + ends) // 2
    # Freeze interpolation so only the explicit game-time advance moves the hero.
    _install_active_move(page, [1, 2], started=started, ends=ends,
                         game_ts=midpoint, paused=True)
    hero_expr = f"{VIEW}.entities.characters.find(c => c.role === 'hero')"
    hero = page.js(hero_expr)
    assert hero["x"] != pytest.approx(start["one"]["x"], abs=0.01)
    assert hero["x"] == pytest.approx((start["one"]["x"] + start["two"]["x"]) / 2, abs=0.05)
    assert hero["z"] == pytest.approx((start["one"]["z"] + start["two"]["z"]) / 2, abs=0.05)
    _install_active_move(page, [1, 2], started=started, ends=ends,
                         game_ts=midpoint + 120, paused=True)
    later = page.js(hero_expr)
    fraction = (midpoint + 120 - started) / (ends - started)
    for axis in ("x", "z"):
        expected = start["one"][axis] + fraction * (start["two"][axis] - start["one"][axis])
        assert later[axis] == pytest.approx(expected, abs=0.05)
    assert page.js(f"{ROUTE}.state") == "moving"
    _save(page, "desktop-moving")
    _no_script_errors(page)


def test_stale_409_shows_fresh_quote_and_requires_reconfirm(chromium):
    """Confirm 409 ROUTE_STALE + fresh quote → quoted (not fixed), no
    auto-resubmit; a second fix+confirm succeeds with the fresh context."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")
    _hover_quoted(page, ANCHOR2, 2)
    _click(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'fixed'")

    page.js(f"window.__api['POST /actions'] = {json.dumps({'body': STALE_BODY, 'status': 409})}")
    _click(page, ANCHOR2)
    page.wait_js(ACTIONS + ".length === 1")
    page.wait_js(f"{ROUTE}.state === 'quoted'", timeout=30)
    stale = page.js(ROUTE)
    assert stale["fixed"] is False
    assert stale["stale"] is True
    assert "устарел" in stale["notice"], stale
    assert stale["quote"]["eta_game_minutes"] == 25
    assert stale["quoteContext"] == FRESH2["quote_context"]
    chip_text = page.js("document.querySelector('.world3d-route-chip').innerText")
    assert "устарел" in chip_text, chip_text
    assert "25" in chip_text, chip_text
    # Never auto-resubmit: wait well past the hover debounce and re-check count.
    page.js("new Promise(r => setTimeout(r, 500))", await_promise=True)
    assert len(page.js(ACTIONS)) == 1, page.js(ACTIONS)

    # Second fix + confirm succeeds with the fresh quote_context.
    page.js(f"""window.__api['POST /actions'] = {json.dumps({
        'body': {'task_id': 44101, 'task_type': 'MOVE', 'status': 'active'},
        'status': 200})}""")
    _click(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    assert page.js(f"{ROUTE}.quoteContext") == FRESH2["quote_context"]
    _click(page, ANCHOR2)
    page.wait_js(ACTIONS + ".length === 2")
    page.wait_js(f"{ROUTE}.state === 'moving'")
    assert page.js(ACTIONS + "[1][2].quote_context") == FRESH2["quote_context"]
    _no_script_errors(page)


def test_stop_during_moving_clears_route(chromium):
    """Stop button during moving posts /travel/stop once, reaches stopped and
    clears the route overlay."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")
    _hover_quoted(page, ANCHOR2, 2)
    _click(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    _click(page, ANCHOR2)
    page.wait_js(ACTIONS + ".length === 1")
    page.wait_js(f"{ROUTE}.state === 'moving'")
    _frames(page, 2)
    stop_btn = page.js("""(() => {
      const b = document.querySelector('.world3d-route-stop');
      if (!b || b.hidden) return null;
      const r = b.getBoundingClientRect();
      return { width: r.width, height: r.height, text: b.textContent,
               aria: b.getAttribute('aria-label') };
    })()""")
    assert stop_btn and stop_btn["width"] >= 44 and stop_btn["height"] >= 44, stop_btn
    assert stop_btn["aria"] == "Остановить движение"
    _click(page, ".world3d-route-stop")
    page.wait_js(STOPS + ".length === 1")
    page.wait_js(f"{ROUTE}.state === 'stopped'")
    assert page.js(STOPS + "[0][2]") == {"character_id": "1"}
    assert page.js(f"{ROUTE}.quote") is None
    assert page.js(f"{ROUTE}.inMotion") is False
    _frames(page, 2)
    visual = _route_visual(page)
    assert visual["layerHidden"] and visual["chipHidden"], visual
    assert page.js(STOPS).__len__() == 1
    assert "остановлено" in page.js("document.querySelector('.world3d-route-live').textContent")
    _no_script_errors(page)


def test_reroute_while_moving_uses_travel_reroute(chromium):
    """Hovering a new destination while moving and confirming posts
    /travel/reroute (not /actions) with the frozen quote_context."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")
    _hover_quoted(page, ANCHOR2, 2)
    _click(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    _click(page, ANCHOR2)
    page.wait_js(ACTIONS + ".length === 1")
    page.wait_js(f"{ROUTE}.state === 'moving'")

    # New destination quote while moving: stub returns QUOTE3.
    page.js(f"window.__api['POST /travel/quote'] = {json.dumps({'body': QUOTE3, 'status': 200})}")
    _hover_quoted(page, ANCHOR3, 3)
    assert page.js(f"{ROUTE}.state") == "quoted"
    assert page.js(f"{ROUTE}.inMotion") is True
    _click(page, ANCHOR3)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    assert page.js(REROUTES) == []
    _click(page, ANCHOR3)
    page.wait_js(REROUTES + ".length === 1")
    page.wait_js(f"{ROUTE}.state === 'moving'")
    assert page.js(ACTIONS).__len__() == 1, "reroute must not post /actions"
    reroute = page.js(REROUTES + "[0][2]")
    assert reroute["character_id"] == "1"
    assert reroute["location_id"] == 3
    assert reroute["quote_context"] == QUOTE3["quote_context"]
    assert page.js(f"{ROUTE}.destinationId") == "3"
    assert page.js(f"{ROUTE}.path") == [1, 3]
    _no_script_errors(page)


def test_keyboard_focus_enter_fix_confirm_and_escape(chromium):
    """Tab to a location anchor quotes it; Enter fixes, Enter confirms (one
    /actions); Escape cancels the fix back to quoted."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")
    focused = False
    for _ in range(40):
        page.press("Tab", "Tab", 9)
        active = page.js("""(() => {
          const el = document.activeElement;
          return el && el.dataset ? el.dataset.anchor || '' : '';
        })()""")
        if active == "location:2":
            focused = True
            break
    assert focused, "Tab must reach the location:2 anchor"
    _wait_quote(page, 2)
    assert len(page.js(QUOTES)) == 1
    assert page.js(ACTIONS) == []

    _enter(page)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    assert page.js(ACTIONS) == []
    # Escape cancels the fix: back to quoted, zero writes.
    page.press("Escape", "Escape", 27)
    page.wait_js(f"{ROUTE}.state === 'quoted'", timeout=30)
    assert page.js(f"{ROUTE}.fixed") is False
    assert page.js(ACTIONS) == []

    # Enter again fixes; second Enter confirms with one /actions MOVE.
    _enter(page)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    _enter(page)
    page.wait_js(ACTIONS + ".length === 1")
    page.wait_js(f"{ROUTE}.state === 'moving'")
    move = page.js(ACTIONS + "[0][2]")
    assert move["action_type"] == "MOVE"
    assert move["quote_context"] == QUOTE2["quote_context"]
    _no_script_errors(page)


def test_dom_mode_never_quotes_or_reroutes(chromium):
    """Without ?view3d=1 the DOM Living Map is untouched: hovering a map
    anchor issues no /travel/quote and no route writes."""
    page = chromium(1440, 900, "?view3d=0", overrides=BASE, events=EVENTS)
    page.wait_js("!!document.querySelector('.map-card .anchor[data-loc-id]')")
    center = page.js("""(() => {
      const el = document.querySelector('.map-card .anchor[data-loc-id="2"]')
        || document.querySelector('.map-card .anchor[data-loc-id]');
      if (!el) return null;
      const r = el.getBoundingClientRect();
      return [r.left + r.width / 2, r.top + r.height / 2];
    })()""")
    assert center
    _pointer(page, "mouseMoved", 8, 8)
    _pointer(page, "mouseMoved", center[0], center[1])
    page.js("new Promise(r => setTimeout(r, 500))", await_promise=True)
    paths = page.js("window.__calls.map(([, path]) => path)")
    assert "/travel/quote" not in paths, paths
    assert "/travel/stop" not in paths and "/travel/reroute" not in paths, paths
    assert page.js("!!document.querySelector('.world3d-host')") is False
    assert page.js("!!document.querySelector('.world3d-route-layer')") is False
    _no_script_errors(page)


def test_mobile_hover_quote_fixed_moving_screenshots(chromium):
    """Mobile viewport: hover quote, fixed and moving states render the chip
    and line inside the viewport with 44px buttons."""
    page = chromium(390, 844, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js("!!document.querySelector('.world3d-location:not([hidden])')")
    target = page.js("""(() => {
      const el = [...document.querySelectorAll('.world3d-location')]
        .find(n => n.dataset.anchor === 'location:2' && n.checkVisibility())
        || [...document.querySelectorAll('.world3d-location')].find(n => n.checkVisibility());
      if (!el) return null;
      window.__mobileAnchor = el.dataset.anchor;
      const r = el.getBoundingClientRect();
      return [r.left + r.width / 2, r.top + r.height / 2];
    })()""")
    assert target, "a visible location anchor is required on mobile"
    anchor = page.js("window.__mobileAnchor")
    _pointer(page, "mouseMoved", 4, 4)
    _pointer(page, "mouseMoved", target[0], target[1])
    _dispatch_pointer_hover(page, f'[data-anchor="{anchor}"]')
    page.wait_js(f"{ROUTE}.state === 'quoted'", timeout=30)
    _pointer(page, "mouseMoved", 4, 4)
    _wait_quote(page, anchor.split(":")[1])
    _frames(page, 2)
    box = page.js("""(() => {
      const chip = document.querySelector('.world3d-route-chip');
      const r = chip.getBoundingClientRect();
      return { left: r.left, right: r.right, top: r.top, bottom: r.bottom,
               width: r.width, height: r.height, vw: innerWidth, vh: innerHeight };
    })()""")
    assert box["left"] >= 0 and box["right"] <= box["vw"], box
    assert box["top"] >= 0 and box["bottom"] <= box["vh"], box
    _save(page, "mobile-hover-quote")
    # The destination label may hide under the chip (declutter); the ground
    # pin stays clickable and runs the same fix → confirm flow.
    _assert_chip_clear_of_pin(page)
    _assert_pin_hit_testable(page)
    _assert_destination_label_not_under_chip(page, ANCHOR2)
    _click(page, ".world3d-route-pin")
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    _frames(page, 2)
    _save(page, "mobile-fixed-route")
    _click(page, ".world3d-route-pin")
    page.wait_js(ACTIONS + ".length === 1")
    page.wait_js(f"{ROUTE}.state === 'moving'")
    _frames(page, 2)
    _save(page, "mobile-moving")
    _no_script_errors(page)


def test_long_route_visuals_pin_densified_collision_and_hero_progress(chromium):
    """Round 3 UI: HUD hard-reject chip placement + layering, pin/label
    separation, task-path-following route line and hero progress across
    snapshots and between polls."""
    overrides = {**BASE, "POST /travel/quote": _reply(QUOTE7),
                 "GET /world": _reply(WORLD_FAST)}
    page = chromium(1440, 900, overrides=overrides, events=EVENTS)
    _ready(page)
    page.wait_js(f"!!document.querySelector({ANCHOR7!r})?.checkVisibility()")
    layer_z = page.js(
        "getComputedStyle(document.querySelector('.world3d-route-layer')).zIndex")
    assert layer_z == "20", layer_z
    _hover_quoted(page, ANCHOR7, 7)
    _frames(page, 4)
    line = page.js("""(() => {
      const outline = document.querySelector('.world3d-route-outline');
      const stroke = document.querySelector('.world3d-route-stroke');
      const o = outline ? outline.getAttribute('points').trim().split(/\\s+/) : [];
      const s = stroke ? stroke.getAttribute('points').trim().split(/\\s+/) : [];
      return { outline: o.length, stroke: s.length, same: o.join(' ') === s.join(' '),
               outlineWidth: outline ? getComputedStyle(outline).strokeWidth : '',
               strokeWidth: stroke ? getComputedStyle(stroke).strokeWidth : '',
               animation: stroke ? getComputedStyle(stroke).animationName : '' };
    })()""")
    assert line["same"] and line["outline"] == line["stroke"], line
    assert line["outline"] > len(QUOTE7["path"]), line
    assert line["outlineWidth"] == "5px" and line["strokeWidth"] == "3px", line
    assert line["animation"] == "world3d-route-dash", line
    _assert_line_layer_below_anchors(page)
    preview_pin = _pin_state(page)
    assert preview_pin and not preview_pin["hidden"], preview_pin
    assert preview_pin["headWidth"] >= 14 and preview_pin["headHeight"] >= 14, preview_pin
    assert preview_pin["background"] in ("rgba(0, 0, 0, 0)", "transparent"), preview_pin
    assert preview_pin["labelHidden"] and not preview_pin["fixed"], preview_pin
    pin_rect, label_rect = _assert_pin_clear_of_destination_label(page, ANCHOR7)
    dest_point = page.js(f"{DEBUG}.projectEntity('location:7')")
    assert abs(pin_rect["bottom"] - dest_point["y"]) <= 2.5, (pin_rect, dest_point)
    _assert_chip_clear_of_hud(page)
    _assert_chip_clear_of_pin(page)
    _assert_pin_hit_testable(page)
    _assert_destination_label_not_under_chip(page, ANCHOR7)
    _assert_chip_clear_of_labels(page)
    _assert_chip_buttons_hit_testable(page)
    _save(page, "round4-desktop-hover-quote")

    _click(page, ANCHOR7)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    _frames(page, 4)
    fixed_pin = _pin_state(page)
    assert fixed_pin["fixed"] and fixed_pin["labelVisible"], fixed_pin
    assert fixed_pin["labelText"] == "Цель", fixed_pin
    assert fixed_pin["headWidth"] >= 14 and fixed_pin["headHeight"] >= 14, fixed_pin
    assert fixed_pin["background"] not in ("rgba(0, 0, 0, 0)", "transparent"), fixed_pin
    assert fixed_pin["headWidth"] > preview_pin["headWidth"] or \
        fixed_pin["headHeight"] > preview_pin["headHeight"], (preview_pin, fixed_pin)
    _assert_pin_clear_of_destination_label(page, ANCHOR7)
    _assert_chip_clear_of_hud(page)
    _assert_chip_clear_of_pin(page)
    _assert_pin_hit_testable(page)
    _assert_destination_label_not_under_chip(page, ANCHOR7)
    _assert_chip_clear_of_labels(page)
    _assert_chip_buttons_hit_testable(page)
    _save(page, "round4-desktop-fixed-route")

    _click(page, ANCHOR7)
    page.wait_js(ACTIONS + ".length === 1")
    page.wait_js(f"{ROUTE}.state === 'moving'")
    _frames(page, 2)
    origin_hero = _hero_projection(page)
    assert origin_hero, "hero projection at origin is required"
    quote_line = _polyline_metrics(page)
    assert quote_line and quote_line["count"] > len(QUOTE7["path"]), quote_line

    # Authoritative task path differs from the quote path: the route line and
    # hero follow the server task waypoints once moving.
    world_ts = WORLD_FAST["game_timestamp"]
    task_path = [1, 3, 7]
    started, ends = world_ts - 10, world_ts + 600
    # Freeze interpolation so only the snapshot timestamp can move the hero.
    _install_active_move(page, task_path, started=started, ends=ends,
                         game_ts=world_ts, paused=True)
    _frames(page, 2)
    task_line = _polyline_metrics(page)
    assert task_line and task_line["count"] > quote_line["count"], (quote_line, task_line)
    loc3 = page.js(f"{DEBUG}.projectEntity('location:3')")
    near_loc3 = min(((p[0] - loc3["x"]) ** 2 + (p[1] - loc3["y"]) ** 2) ** 0.5
                    for p in task_line["points"])
    assert near_loc3 < 8, (near_loc3, loc3)
    first_hero = _hero_projection(page)
    assert first_hero

    _install_active_move(page, task_path, started=started, ends=ends,
                         game_ts=world_ts + 120, paused=True)
    _frames(page, 2)
    mid_hero = _hero_projection(page)
    assert mid_hero
    assert _distance(mid_hero, first_hero) > 2, (first_hero, mid_hero)
    assert _distance(mid_hero, dest_point) < _distance(first_hero, dest_point), (
        first_hero, mid_hero, dest_point)
    assert _distance(mid_hero, origin_hero) > 10, (origin_hero, mid_hero)

    _install_active_move(page, task_path, started=started, ends=ends, game_ts=world_ts + 120)
    page.js("new Promise(r => setTimeout(r, 2000))", await_promise=True)
    after_hero = _hero_projection(page)
    assert after_hero
    assert _distance(after_hero, mid_hero) > 2, (mid_hero, after_hero)
    assert page.js(f"{ROUTE}.state") == "moving"
    _frames(page, 3)
    _assert_chip_clear_of_hud(page)
    _assert_chip_clear_of_pin(page)
    _assert_pin_hit_testable(page)
    _assert_destination_label_not_under_chip(page, ANCHOR7)
    _assert_chip_clear_of_labels(page)
    _assert_chip_buttons_hit_testable(page)
    visual = _route_visual(page)
    assert not visual["chipHidden"] and not visual["layerHidden"], visual
    _save(page, "round4-desktop-moving")
    _no_script_errors(page)


def test_stop_gating_double_click_and_submit_reroute_lockout(chromium):
    """Round 2: Stop is gated strictly to moving — a double click sends one
    POST, and Stop during submitting/rerouting sends zero."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")
    _hover_quoted(page, ANCHOR2, 2)
    _click(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    _click(page, ANCHOR2)
    page.wait_js(ACTIONS + ".length === 1")
    page.wait_js(f"{ROUTE}.state === 'moving'")
    _frames(page, 2)
    page.js("""(() => {
      const b = document.querySelector('.world3d-route-stop');
      b.click();
      b.click();
    })()""")
    page.wait_js(STOPS + ".length === 1")
    page.wait_js(f"{ROUTE}.state === 'stopped'")
    assert len(page.js(STOPS)) == 1, page.js(STOPS)

    # Stop during submitting: POST /actions held → stop button hidden/disabled.
    page.js("window.__api['POST /actions'] = "
            + json.dumps({"body": {"task_id": 44101, "task_type": "MOVE",
                                   "status": "active"}, "status": 200, "hold": True}))
    _hover_quoted(page, ANCHOR2, 2)
    _click(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    _click(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'submitting'")
    gate = page.js("""(() => {
      const b = document.querySelector('.world3d-route-stop');
      return { hidden: b.hidden, disabled: b.disabled };
    })()""")
    assert gate["hidden"] and gate["disabled"], gate
    page.js("document.querySelector('.world3d-route-stop').click()")
    page.js("new Promise(r => setTimeout(r, 150))", await_promise=True)
    assert len(page.js(STOPS)) == 1, "stop during submitting must not POST"
    page.js("window.__held['POST /actions']()")
    page.wait_js(f"{ROUTE}.state === 'moving'")

    # Stop during rerouting: reroute held → stop hidden/disabled, zero POSTs;
    # the reroute still completes.
    page.js("window.__api['POST /travel/reroute'] = "
            + json.dumps({"body": {"task_id": 44102, "task_type": "MOVE",
                                   "status": "active", "destination_id": 3,
                                   "eta_game_minutes": 35,
                                   "interrupted_task_id": 44101},
                          "status": 200, "hold": True}))
    page.js("window.__api['POST /travel/quote'] = "
            + json.dumps({"body": QUOTE3, "status": 200}))
    _hover_quoted(page, ANCHOR3, 3)
    _click(page, ANCHOR3)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    _click(page, ANCHOR3)
    page.wait_js(f"{ROUTE}.state === 'rerouting'")
    gate = page.js("""(() => {
      const b = document.querySelector('.world3d-route-stop');
      return { hidden: b.hidden, disabled: b.disabled };
    })()""")
    assert gate["hidden"] and gate["disabled"], gate
    page.js("document.querySelector('.world3d-route-stop').click()")
    page.js("new Promise(r => setTimeout(r, 150))", await_promise=True)
    assert len(page.js(STOPS)) == 1, "stop during rerouting must not POST"
    assert len(page.js(ACTIONS)) == 2, "reroute must not fall back to /actions"
    page.js("window.__held['POST /travel/reroute']()")
    page.wait_js(f"{ROUTE}.state === 'moving'")
    assert page.js(f"{ROUTE}.destinationId") == "3"
    assert len(page.js(REROUTES)) == 1
    _no_script_errors(page)


def test_hover_while_fixed_is_ignored_and_null_stale_goes_unavailable(chromium):
    """Round 2: hovering another anchor while fixed issues zero quotes; a
    409 ROUTE_STALE with quote:null reaches unavailable with the stale notice
    in the chip + live region and no auto-retry."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")
    _hover_quoted(page, ANCHOR2, 2)
    _click(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    _hover_anchor(page, ANCHOR3)
    page.js("new Promise(r => setTimeout(r, 500))", await_promise=True)
    assert len(page.js(QUOTES)) == 1, page.js(QUOTES)
    assert page.js(f"{ROUTE}.state") == "fixed"
    assert page.js(f"{ROUTE}.destinationId") == "2"
    _pointer(page, "mouseMoved", 8, 8)

    page.js("window.__api['POST /actions'] = "
            + json.dumps({"body": {"detail": "ROUTE_STALE", "quote": None}, "status": 409}))
    _click(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'unavailable'")
    stale = page.js(ROUTE)
    assert stale["stale"] is True and "устарел" in stale["notice"], stale
    assert stale["quote"] is None and stale["fixed"] is False, stale
    _frames(page, 3)
    visual = _route_visual(page)
    assert not visual["chipHidden"] and not visual["layerHidden"], visual
    assert "устарел" in visual["chipText"], visual
    assert "устарел" in visual["live"], visual
    assert visual["pinHidden"] and not visual["points"], visual
    page.js("new Promise(r => setTimeout(r, 500))", await_promise=True)
    assert len(page.js(ACTIONS)) == 1, "null stale quote must not auto-retry"
    _no_script_errors(page)


def test_mobile_long_route_screenshots_collisions_and_hero_progress(chromium):
    """Mobile round 3: the route fixture goes to the FAR pier (long on-screen
    polyline), chip avoids every HUD rect, pin stays clear of the destination
    label, and the hero advances along the task path between frames."""
    overrides = {**BASE, "POST /travel/quote": _reply(MOBILE_QUOTE7),
                 "GET /world": _reply(WORLD_FAST)}
    page = chromium(390, 844, overrides=overrides, events=EVENTS)
    _ready(page)
    _wheel_zoom(page, 70)
    page.wait_js(f"{DEBUG}.getViewContext().distance <= 71", timeout=8)
    free = page.js("""(() => {
      const canvas = document.querySelector('.world3d-canvas');
      for (let y = 250; y < 700; y += 20) for (let x = 20; x < 370; x += 20) {
        if (document.elementFromPoint(x, y) === canvas) return [x, y];
      }
      return null;
    })()""")
    assert free, "a free canvas point is required for the camera pan"
    _drag_canvas(page, free[0], free[1], free[0] - 135, free[1] - 185)
    page.js("new Promise(r => setTimeout(r, 250))", await_promise=True)
    page.wait_js(f"!!document.querySelector({ANCHOR7!r})?.checkVisibility()", timeout=8)
    page.wait_js(f"!!{VIEW}.heroElevation", timeout=8)
    point = _anchor_center(page, ANCHOR7)
    _pointer(page, "mouseMoved", 4, 4)
    _pointer(page, "mouseMoved", point[0], point[1])
    _dispatch_pointer_hover(page, ANCHOR7)
    page.wait_js(f"{ROUTE}.state === 'quoted'", timeout=30)
    page.wait_js(f"{ROUTE}.destinationId === '7'")
    _pointer(page, "mouseMoved", 4, 4)
    _frames(page, 4)
    _assert_line_layer_below_anchors(page)
    box = _assert_chip_clear_of_hud(page)
    assert box["left"] >= 0 and box["right"] <= 382, box
    assert box["top"] >= 0 and box["bottom"] <= 844, box
    _assert_chip_clear_of_pin(page)
    _assert_pin_hit_testable(page)
    _assert_destination_label_not_under_chip(page, ANCHOR7)
    _assert_chip_buttons_hit_testable(page)
    line = _polyline_metrics(page)
    assert line and line["length"] > 150, line
    assert line["count"] > len(MOBILE_QUOTE7["path"]), line
    pin_rect, _ = _assert_pin_clear_of_destination_label(page, ANCHOR7)
    dest_point = page.js(f"{DEBUG}.projectEntity('location:7')")
    assert abs(pin_rect["bottom"] - dest_point["y"]) <= 2.5, (pin_rect, dest_point)
    _save(page, "round4-mobile-hover-quote")

    _click(page, ANCHOR7)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    _frames(page, 4)
    pin = _pin_state(page)
    assert pin["fixed"] and pin["labelVisible"] and pin["labelText"] == "Цель", pin
    _assert_pin_clear_of_destination_label(page, ANCHOR7)
    _assert_chip_clear_of_hud(page)
    _assert_chip_clear_of_pin(page)
    _assert_pin_hit_testable(page)
    _assert_destination_label_not_under_chip(page, ANCHOR7)
    _assert_chip_buttons_hit_testable(page)
    _save(page, "round4-mobile-fixed-route")

    _click(page, ANCHOR7)
    page.wait_js(ACTIONS + ".length === 1")
    page.wait_js(f"{ROUTE}.state === 'moving'")
    # Task path aligned with the quote path [1, 2, 3, 7].
    _install_active_move(page, [1, 2, 3, 7], started=1480, ends=1580,
                         game_ts=1500, scale=600)
    _frames(page, 1)
    mid = _hero_projection(page)
    assert mid, "hero projection must exist on mobile"
    dest_proj = page.js(f"{DEBUG}.projectEntity('location:7')")
    assert dest_proj
    before_distance = _distance(mid, dest_proj)
    page.js("new Promise(r => setTimeout(r, 1500))", await_promise=True)
    after = _hero_projection(page)
    assert after
    after_distance = _distance(after, dest_proj)
    assert after_distance < before_distance - 1, (mid, after, dest_proj)
    _frames(page, 3)
    _assert_chip_clear_of_hud(page)
    _assert_chip_clear_of_pin(page)
    _assert_pin_hit_testable(page)
    _assert_destination_label_not_under_chip(page, ANCHOR7)
    _assert_chip_buttons_hit_testable(page)
    moving_line = _polyline_metrics(page)
    assert moving_line and moving_line["length"] > 150, moving_line
    assert page.js(f"{ROUTE}.state") == "moving"
    _save(page, "round4-mobile-moving")
    _no_script_errors(page)


def test_node_route_controller_and_source_pins():
    subprocess.run(
        ["node", "--test", str(Path(__file__).with_name("world3d_4e.test.mjs"))],
        check=True,
    )
    app = (WEB / "app.js").read_text(encoding="utf-8")
    for word, count in (("none", 10), ("checking", 1), ("valid", 6),
                        ("departed", 5), ("unavailable", 13)):
        assert app.count(f'"{word}"') == count, word
    assert "innerHTML" not in app
    assert len(__import__("re").findall(r"S\.mapFocusManual\s*=\s*true", app)) == 2
    assert len(__import__("re").findall(r'action_type:\s*"MOVE"', app)) == 1
    assert app.count('import("./world3d/runtime.js")') == 1
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert css.count("--w-line:") == 4
    assert css.rstrip().endswith(".conn-banner.hidden { display: none; }")
    for name in ("route-controller.js", "route-overlay.js", "runtime.js",
                 "renderer.js", "input.js", "terrain.js"):
        subprocess.run(["node", "--check", str(WEB / "world3d" / name)], check=True)
    # Route CSS stays scoped to .world3d.
    start = css.index(".world3d-route-layer {")
    end = css.index("/* #175: connection banner", start)
    block = css[start:end]
    selectors = [line.split("{", 1)[0].strip() for line in block.splitlines()
                 if "{" in line and not line.strip().startswith("/*")]
    assert selectors and all(sel.startswith((".world3d", "@media"))
                             for sel in selectors), selectors
    # Peer repair MINOR-4: the undefined moveTo continuation becomes a
    # cancelled submission; the controller settles it to idle without toast.
    assert 'detail: "route_cancelled", cancelled: true' in app
    assert 'case "submitCancelled"' in (WEB / "world3d/route-controller.js").read_text()
    # Round 3 UI repairs: HUD selector includes the bottom nav chrome and the
    # route layer sits above HUD chrome (z 20, below the help dialog z 40).
    renderer = (WEB / "world3d/renderer.js").read_text(encoding="utf-8")
    assert ".topbar.m3-hud" in renderer
    layer_rule = css.split(".world3d-route-layer {", 1)[1].split("}", 1)[0]
    assert "z-index: 20" in layer_rule, layer_rule
