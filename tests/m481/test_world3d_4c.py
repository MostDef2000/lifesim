"""PR-4C (#479): unified 3D navigation — persistent views, gestures,
accessible selection, card placement and disposal.

DOM mode (no ?view3d=1) is untouched: tests/m452 and tests/m453 keep their
DOM-mode pins byte-for-byte; the 3D-mode behavioural equivalents live here
(see README.md). Browser scenarios run against the real production assets in
SwiftShader Chromium via the m479 harness.
"""

import base64
import math
import re
import subprocess
from pathlib import Path

import pytest
from tests.m441.test_thoughts_browser import _api as thoughts_api
from tests.m441.test_thoughts_browser import _reply
from tests.m479.test_browser import (
    DEBUG,
    _click,
    _drag,
    _no_script_errors,
    _pointer,
    _ready,
    chromium,
)
from tests.m480.test_browser import EVENTS, FIXTURES

__all__ = ["chromium"]

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "backend/app/web"
SCRATCH = Path("/tmp/opencode/lifesim-pr4c")
VIEW = f"{DEBUG}.getViewContext()"
ACTIONS = ("window.__calls.filter(([method, path]) => "
           "method === 'POST' && path === '/actions')")
HUD_SELECTORS = (".m3-hero, .world3d-diag, .world-pill, .m3-toppill, "
                 ".world3d-compass, .world3d-help-btn, .world-panel, .welcome-card, "
                 ".place-context, .place-topbar, .world3d-chat-dock")
BASE = {**FIXTURES,
        "POST /actions": _reply({}),
        "GET /characters/101/roles": _reply({"roles": []}),
        "GET /characters/101/relationships": _reply([]),
        "GET /characters/1/relationships": _reply([]),
        "GET /visual/characters/101/portrait": _reply({"detail": "not found"}, 404)}


def _frames(page, count=3):
    target = page.js(f"{DEBUG}.frameCount") + count
    page.wait_js(f"{DEBUG}.frameCount >= {target}")


def _rect(page, selector):
    return page.js(f"""(() => {{
      const el = document.querySelector({selector!r});
      if (!el) return null;
      const r = el.getBoundingClientRect();
      return {{ left: r.left, right: r.right, top: r.top, bottom: r.bottom,
                width: r.width, height: r.height }};
    }})()""")


def _hud_rects(page):
    return page.js(f"""[...document.querySelectorAll({HUD_SELECTORS!r})]
      .filter(n => n.checkVisibility())
      .map(n => n.getBoundingClientRect())
      .filter(r => r.width > 0 && r.height > 0)
      .map(r => ({{ left: r.left, right: r.right, top: r.top, bottom: r.bottom }}))""")


def _intersects(a, b):
    return (a["left"] < b["right"] and a["right"] > b["left"]
            and a["top"] < b["bottom"] and a["bottom"] > b["top"])


def _stable_placed_card_rect(page, selector):
    # A world refresh can replace a placed POI with an unplaced node between frames.
    return page.js(f"""(async () => {{
      let previousCard, previousRect;
      for (let attempt = 0; attempt < 20; attempt++) {{
        const card = document.querySelector({selector!r} + '.world3d-card-placed');
        const rect = card?.getBoundingClientRect().toJSON();
        const serialized = JSON.stringify(rect);
        if (card && card === previousCard && serialized === previousRect) return rect;
        previousCard = card;
        previousRect = serialized;
        await new Promise(resolve => setTimeout(resolve, 300));
      }}
      throw new Error('card did not settle: ' + {selector!r});
    }})()""", await_promise=True)


def _assert_card_clear(page, selector, *, wait_for_stability=False):
    card = _stable_placed_card_rect(page, selector) if wait_for_stability else _rect(page, selector)
    assert card and card["width"] > 0 and card["height"] > 0, selector
    ctx = page.js(VIEW)
    hero = ctx["heroElevation"]["screenBounds"] if ctx["heroElevation"] else None
    assert hero, "hero projection bounds must exist in 3D mode"
    obstacles = _hud_rects(page) + [hero]
    for obstacle in obstacles:
        assert not _intersects(card, obstacle), (selector, card, obstacle)
    return card


def _assert_help_rows(page):
    result = page.js("""(() => {
      const panel = document.querySelector('.world3d-help');
      if (!panel || panel.hidden) return { error: 'hidden' };
      const rows = [...panel.querySelectorAll('li')].map(li => {
        const b = li.getBoundingClientRect();
        const cx = (b.left + b.right) / 2, cy = (b.top + b.bottom) / 2;
        const hit = document.elementFromPoint(cx, cy);
        return { text: li.textContent.slice(0, 28), visible: li.checkVisibility(),
                 inView: b.left >= 0 && b.right <= innerWidth && b.top >= 0
                   && b.bottom <= innerHeight,
                 hit: !!hit && (hit === li || li.contains(hit)) };
      });
      return { rows };
    })()""")
    rows = result.get("rows") or []
    assert len(rows) >= 11, result
    for row in rows:
        assert row["visible"] and row["inView"] and row["hit"], row
    return rows


def _pointer_ev(page, kind, pid, x, y):
    buttons = 1 if kind == "pointerdown" else 0
    page.js(f"""(() => {{
      const target = document.querySelector('.world3d-canvas');
      target.dispatchEvent(new PointerEvent({kind!r}, {{
        pointerId: {pid}, pointerType: 'touch', isPrimary: {str(pid % 2 == 1).lower()},
        clientX: {x}, clientY: {y}, button: 0, buttons: {buttons},
        bubbles: true, cancelable: true,
      }}));
    }})()""")


def _parse_rgb(text):
    nums = re.findall(r"[0-9.]+", text or "")
    if len(nums) < 3:
        return None
    return [float(n) for n in nums[:3]]


def _assert_help_above_dock(page):
    page.js("document.querySelector('.world3d-help-btn').click()")
    page.wait_js("!!document.querySelector('.world3d-help:not([hidden])')")
    result = page.js("""(() => {
      const title = document.querySelector('.world3d-help h2');
      if (!title) return { ok: false };
      const r = title.getBoundingClientRect();
      const hit = document.elementFromPoint((r.left + r.right) / 2, (r.top + r.bottom) / 2);
      const panel = title.closest('.world3d-help');
      return { ok: !!hit && (hit === title || title.contains(hit)
                 || (hit.closest && hit.closest('.world3d-help') === panel)),
               z: Number(getComputedStyle(panel).zIndex),
               dockZ: Number(getComputedStyle(
                 document.querySelector('.world3d-chat-dock')).zIndex) };
    })()""")
    assert result["ok"] and result["z"] > result["dockZ"], result
    page.js("document.querySelector('.world3d-help-btn').click()")
    page.wait_js("!!document.querySelector('.world3d-help[hidden]')")


def _chat_geometry(page):
    return page.js("""(() => {
      const q = (sel) => document.querySelector(sel);
      const rect = (node) => { const r = node.getBoundingClientRect();
        return { left: r.left, right: r.right, top: r.top, bottom: r.bottom,
                 width: r.width, height: r.height }; };
      const hit = (node) => { const r = node.getBoundingClientRect();
        const h = document.elementFromPoint((r.left + r.right) / 2, (r.top + r.bottom) / 2);
        return !!h && (h === node || node.contains(h)); };
      const back = q('.world3d-conversation-shell > .ctx-topbar > a');
      const summary = q('.world3d-conversation-shell .ctx-sections > summary');
      const topbar = q('.world3d-conversation-shell > .ctx-topbar');
      const dock = q('.world3d-chat-dock');
      const input = q('#chat-msg-input');
      const send = q('#chat-send');
      const heroBox = q('.world3d-chat-dock .chat-hero');
      const fixedHero = q('.world3d-chat-active .m3-hero');
      const fixedCompass = q('.world3d-chat-active .world3d-compass');
      const fixedDiag = q('.world3d-chat-active .world3d-diag');
      const backStyle = getComputedStyle(back);
      return {
        back: rect(back), summary: rect(summary), topbar: rect(topbar), dock: rect(dock),
        topbarZ: Number(getComputedStyle(topbar).zIndex),
        dockZ: Number(getComputedStyle(dock).zIndex),
        backHit: hit(back), summaryHit: hit(summary),
        input: rect(input), send: rect(send), inputHit: hit(input), sendHit: hit(send),
        dockScroll: dock.scrollTop,
        heroHeight: heroBox ? heroBox.getBoundingClientRect().height : 0,
        heroHidden: !fixedHero || !fixedHero.checkVisibility(),
        compassHidden: !fixedCompass || !fixedCompass.checkVisibility(),
        diagHidden: !fixedDiag || !fixedDiag.checkVisibility(),
        backBg: backStyle.backgroundColor, backColor: backStyle.color,
        vw: innerWidth, vh: innerHeight,
      };
    })()""")


def _assert_chat_geometry(geom, mobile=False):
    for key in ("back", "summary", "input", "send"):
        r = geom[key]
        assert r["left"] >= 0 and r["right"] <= geom["vw"], (key, r)
        assert r["top"] >= 0 and r["bottom"] <= geom["vh"], (key, r)
    assert geom["back"]["width"] >= 44 and geom["summary"]["width"] >= 44, geom
    assert geom["backHit"] and geom["summaryHit"], geom
    assert geom["topbarZ"] > geom["dockZ"], geom
    assert geom["inputHit"] and geom["sendHit"], geom
    assert geom["input"]["width"] >= 44 and geom["send"]["width"] >= 44, geom
    assert geom["heroHidden"] and geom["compassHidden"] and geom["diagHidden"], geom
    # Back arrow pill: 44px box, dark enamel background, cream ink.
    rgb = _parse_rgb(geom["backBg"])
    assert rgb and rgb[0] < 80 and rgb[1] < 80 and rgb[2] < 80, geom["backBg"]
    ink = _parse_rgb(geom["backColor"])
    assert ink and ink[0] > 200 and ink[1] > 190, geom["backColor"]
    if not mobile:
        assert geom["dock"]["top"] >= geom["topbar"]["bottom"] - 1, geom
    else:
        assert geom["dockScroll"] == 0, geom
        assert geom["heroHeight"] <= 110.5, geom
        assert geom["dock"]["height"] <= geom["vh"] * 0.63, geom


def _layout_position(page, loc_id):
    return page.js(f"""(async () => {{
      const {{ layoutPosition }} = await import('/static/world3d/layout.js');
      const loc = window.__api['GET /locations'].body.find(l => l.id === {loc_id});
      return layoutPosition(loc);
    }})()""", await_promise=True)


def _wheel_at(page, x, y, delta_y):
    page.js(f"""(() => {{
      const canvas = document.querySelector('.world3d-canvas');
      canvas.dispatchEvent(new WheelEvent('wheel', {{
        deltaY: {delta_y}, clientX: {x}, clientY: {y}, bubbles: true, cancelable: true,
      }}));
    }})()""")


def _canvas_center(page):
    return page.js("""(() => {
      const r = document.querySelector('.world3d-canvas').getBoundingClientRect();
      return [r.left + r.width / 2, r.top + r.height / 2];
    })()""")


def _canvas_free_point(page):
    return page.js("""(() => {
      const canvas = document.querySelector('.world3d-canvas');
      for (let y = 120; y < innerHeight - 120; y += 40) {
        for (let x = 120; x < innerWidth - 120; x += 40) {
          if (document.elementFromPoint(x, y) === canvas) return [x, y];
        }
      }
      return null;
    })()""")


def _zoom_to_near(page):
    cx, cy = _canvas_center(page)
    for _ in range(3):
        _wheel_at(page, cx, cy, -1200)
    page.wait_js(f"{VIEW}.band === 'near'", timeout=8)


def _ground_point(page, loc_id):
    return page.js(f"""(async () => {{
      const {{ layoutPosition }} = await import('/static/world3d/layout.js');
      const loc = window.__api['GET /locations'].body.find(l => l.id === {loc_id});
      const pos = layoutPosition(loc);
      const local = {DEBUG}.projectGround(pos.x, pos.z);
      if (!local) return null;
      const r = document.querySelector('.world3d-canvas').getBoundingClientRect();
      return {{ local, x: r.left + local.x, y: r.top + local.y, pos }};
    }})()""", await_promise=True)


def _click_text(page, selector, text):
    return page.js(f"""(() => {{
      const node = [...document.querySelectorAll({selector!r})]
        .find(n => n.textContent.trim() === {text!r});
      if (!node) return false;
      node.click();
      return true;
    }})()""")


def _camera(view):
    return {k: view[k] for k in ("yaw", "pitch", "distance")} | {
        "target": view["target"],
    }


def _approx_rotation(actual, expected, tol=1e-9):
    for key in ("yaw", "pitch", "distance"):
        assert actual[key] == pytest.approx(expected[key], abs=tol), (key, actual, expected)


def _approx_camera(actual, expected, tol=1e-6):
    _approx_rotation(actual, expected)
    for axis in ("x", "y", "z"):
        assert actual["target"][axis] == pytest.approx(
            expected["target"][axis], abs=1e-6), (axis, actual, expected)


def test_camera_persistence_across_place_and_conversation(chromium):
    """World -> Place -> World keeps one runtime; camera yaw/pitch/distance
    persist, the target retargets to the place anchor and is restored only
    through the validated return. Conversation never moves the camera."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.js(f"(() => {{ window.__rt = {DEBUG}; return true; }})()")
    initial = page.js(VIEW)
    initial_cam = _camera(initial)
    assert initial["view"] == "world"
    _frames(page, 2)
    before_frames = page.js(f"{DEBUG}.frameCount")

    # World -> Place (location 2, remote shop): same runtime, same yaw/pitch/
    # distance, target retargeted to the place anchor.
    _click(page, '[data-anchor="location:2"]')
    page.wait_js("!!document.querySelector('#poi-card')?.textContent.includes('Магазин')")
    page.js("document.querySelector('#poi-card a[href=\"#/location/2\"]').click()")
    page.wait_js("location.hash === '#/location/2' && "
                 "document.querySelector('.place-shell')?.classList.contains('world3d-active')")
    page.wait_js(f"{DEBUG}.frameCount > {before_frames + 2}")
    place_view = page.js(VIEW)
    assert place_view["view"] == "place"
    assert page.js(f"window.__rt === {DEBUG}"), "place must reuse the ONE runtime instance"
    # PR-4C review: place view dollies the distance to the near-band cap
    # (min(current, 40)) while preserving yaw/pitch and the place-anchor target.
    assert place_view["yaw"] == pytest.approx(initial_cam["yaw"], abs=1e-9)
    assert place_view["pitch"] == pytest.approx(initial_cam["pitch"], abs=1e-9)
    assert place_view["distance"] == pytest.approx(min(initial_cam["distance"], 40), abs=0.01)
    anchor2 = _layout_position(page, 2)
    assert place_view["target"]["x"] == pytest.approx(anchor2["x"], abs=0.01)
    assert place_view["target"]["z"] == pytest.approx(anchor2["z"], abs=0.01)
    assert page.js("!!document.querySelector("
                   "'.place-stage > .world3d-host .world3d-canvas')?.checkVisibility()")

    # Validated Place -> World return (back button arms mapOrigin.pending):
    # the original world target is restored, yaw/pitch/distance preserved.
    assert _click_text(page, ".place-topbar button", "← Остров")
    page.wait_js("location.hash === '#/world' && "
                 "document.querySelector('.world-shell')?.classList.contains('world3d-active')")
    page.wait_js(f"{VIEW}.view === 'world'")
    _frames(page, 2)
    returned = page.js(VIEW)
    assert page.js(f"window.__rt === {DEBUG}"), "world return must reuse the same runtime"
    _approx_camera(_camera(returned), initial_cam)
    assert returned["target"]["x"] == pytest.approx(initial_cam["target"]["x"], abs=1e-6)
    assert returned["target"]["z"] == pytest.approx(initial_cam["target"]["z"], abs=1e-6)

    # Plain return (no validated back path) drops the origin: target stays at
    # the place anchor, yaw/pitch/distance still preserved.
    _click(page, '[data-anchor="location:2"]')
    page.wait_js("!!document.querySelector('#poi-card a[href=\"#/location/2\"]')")
    page.js("document.querySelector('#poi-card a[href=\"#/location/2\"]').click()")
    page.wait_js(f"{VIEW}.view === 'place'")
    _frames(page, 2)
    page.js("location.hash = '#/world'")
    page.wait_js(f"{VIEW}.view === 'world' && "
                 "document.querySelector('.world-shell')?.classList.contains('world3d-active')")
    _frames(page, 2)
    plain = page.js(VIEW)
    assert plain["yaw"] == pytest.approx(initial_cam["yaw"], abs=1e-9)
    assert plain["pitch"] == pytest.approx(initial_cam["pitch"], abs=1e-9)
    assert plain["distance"] == pytest.approx(min(initial_cam["distance"], 40), abs=0.01)
    assert plain["target"]["x"] == pytest.approx(anchor2["x"], abs=0.01)
    assert plain["target"]["z"] == pytest.approx(anchor2["z"], abs=0.01)

    # Conversation overlay: enter the current place (1), open the dialogue
    # overlay (#/chat), return to the place. Same runtime, camera unchanged.
    _click(page, '[data-anchor="location:1"]')
    page.wait_js("!!document.querySelector('#poi-card a[href=\"#/location/1\"]')")
    page.js("document.querySelector('#poi-card a[href=\"#/location/1\"]').click()")
    page.wait_js(f"{VIEW}.view === 'place' && location.hash === '#/location/1'")
    _frames(page, 2)
    place_cam = _camera(page.js(VIEW))
    assert _click_text(page, ".place-shell button", "Поговорить")
    page.wait_js("location.hash === '#/chat' && "
                 "!!document.querySelector('.world3d-conversation-shell')")
    page.wait_js(f"{VIEW}.view === 'conversation'")
    _frames(page, 2)
    conversation = page.js(VIEW)
    assert page.js(f"window.__rt === {DEBUG}"), "conversation must reuse the same runtime"
    assert page.js("!!document.querySelector('.world3d-host .world3d-canvas')?.checkVisibility()")
    _approx_camera(_camera(conversation), place_cam)
    dock = _rect(page, ".world3d-chat-dock")
    assert dock and dock["width"] > 0
    center = page.js("[innerWidth / 2, innerHeight / 2]")
    assert not (dock["left"] <= center[0] <= dock["right"]
                and dock["top"] <= center[1] <= dock["bottom"]), (
        "conversation dock must not cover the center scene", dock)
    page.js("document.querySelector('.ctx-topbar a[href=\"#/location/1\"]').click()")
    page.wait_js("location.hash === '#/location/1' && "
                 "document.querySelector('.place-shell')?.classList.contains('world3d-active')")
    page.wait_js(f"{VIEW}.view === 'place'")
    _frames(page, 2)
    after_chat = page.js(VIEW)
    assert page.js(f"window.__rt === {DEBUG}")
    _approx_camera(_camera(after_chat), place_cam)
    assert page.js(f"{DEBUG}.frameCount") > before_frames
    _no_script_errors(page)


def test_gestures_selection_card_and_help(chromium):
    """LMB drag pans (click suppressed), LMB click selects with zero writes,
    wheel zoom-to-cursor anchors the selected POI, RMB drag rotates, RMB
    click cancels, portrait focuses hero, compass resets north, help overlay
    toggles with button/keyboard and obeys modal > card > scene."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    initial = page.js(VIEW)

    # LMB drag pans; the follow-up click is suppressed (no selection).
    _drag(page, 980, 380, "left", 1)
    page.wait_js(f"{VIEW}.target.x !== {initial['target']['x']} || "
                 f"{VIEW}.target.z !== {initial['target']['z']}")
    panned = page.js(VIEW)
    assert panned["yaw"] == initial["yaw"]
    assert page.js(f"{VIEW}.selection") is None
    assert page.js("!document.querySelector('#poi-card')")
    assert page.js(ACTIONS) == []

    # LMB click on the shop anchor opens the POI card; card avoids hero+HUD.
    _click(page, '[data-anchor="location:2"]')
    page.wait_js("!!document.querySelector('#poi-card')?.textContent.includes('Магазин')")
    page.wait_js("!!document.querySelector('#poi-card').classList.contains('world3d-card-placed')")
    _frames(page, 2)
    assert page.js(f"{VIEW}.selection") == "location:2"
    assert page.js(ACTIONS) == []
    _assert_card_clear(page, "#poi-card")

    # Wheel zoom-to-cursor: the selected POI ground projection stays within
    # 1px of the cursor point across the zoom.
    before_point = _ground_point(page, 2)
    _wheel_at(page, before_point["x"], before_point["y"],
              math.log(0.86) / 0.0015)
    page.wait_js(f"{VIEW}.distance < {panned['distance']} - 1")
    _frames(page, 2)
    after_point = _ground_point(page, 2)
    assert after_point is not None
    assert abs(after_point["local"]["x"] - before_point["local"]["x"]) <= 1.0
    assert abs(after_point["local"]["y"] - before_point["local"]["y"]) <= 1.0
    assert page.js(ACTIONS) == []

    # RMB drag rotates yaw/pitch.
    before_rotate = page.js(VIEW)
    _drag(page, 980, 380, "right", 2)
    page.wait_js(f"{VIEW}.yaw !== {before_rotate['yaw']} && "
                 f"{VIEW}.pitch !== {before_rotate['pitch']}")

    # RMB click cancels context: closes the POI card and clears selection.
    page.press("Escape", "Escape", 27)
    page.wait_js("!document.querySelector('#poi-card')")
    _click(page, '[data-anchor="location:2"]')
    page.wait_js("!!document.querySelector('#poi-card')")
    free = _canvas_free_point(page)
    assert free, "no free canvas point for the RMB cancel click"
    _pointer(page, "mousePressed", free[0], free[1], button="right", buttons=2, clickCount=1)
    _pointer(page, "mouseReleased", free[0], free[1], button="right", clickCount=1)
    page.wait_js("!document.querySelector('#poi-card')")
    assert page.js(f"{VIEW}.selection") is None

    # Portrait focuses the hero (target = hero, distance preserved <= 72).
    before_focus = page.js(VIEW)
    _click(page, ".world3d-portrait")
    page.wait_js(f"""{VIEW}.target.x !== {before_focus['target']['x']} ||
      {VIEW}.target.z !== {before_focus['target']['z']}""")
    hero = next(c for c in page.js(f"{VIEW}.entities.characters") if c["role"] == "hero")
    focused = page.js(VIEW)
    assert focused["target"]["x"] == pytest.approx(hero["x"], abs=1e-6)
    assert focused["target"]["z"] == pytest.approx(hero["z"], abs=1e-6)
    assert focused["distance"] <= 72
    assert focused["yaw"] == pytest.approx(before_focus["yaw"], abs=1e-9)
    assert focused["pitch"] == pytest.approx(before_focus["pitch"], abs=1e-9)

    # Compass resets yaw to north; target/distance untouched.
    before_north = page.js(VIEW)
    _click(page, ".world3d-compass")
    page.wait_js(f"{VIEW}.yaw === 0")
    north = page.js(VIEW)
    assert north["target"] == before_north["target"]
    assert north["distance"] == pytest.approx(before_north["distance"], abs=1e-9)

    # Help overlay: button + "?" keyboard, lists gestures & keyboard alts,
    # modal priority, closes on Esc / outside click.
    assert page.js("document.querySelector('.world3d-help-btn')?.getAttribute('aria-label')")
    _click(page, ".world3d-help-btn")
    page.wait_js("!!document.querySelector('.world3d-help:not([hidden])')")
    help_text = page.js("document.querySelector('.world3d-help').innerText")
    for token in ("ЛКМ", "касание", "ПКМ", "щипок", "Два пальца", "Колесо",
                  "Стрелки", "+ / −", "Tab", "Esc", "?"):
        assert token in help_text, (token, help_text)
    _assert_help_rows(page)
    help_box = _rect(page, ".world3d-help")
    hero_box = _rect(page, ".m3-hero")
    assert help_box and hero_box and not _intersects(help_box, hero_box), (help_box, hero_box)
    assert page.js(f"{DEBUG}.getInteractionFrame().priority") == "modal"
    page.press("Escape", "Escape", 27)
    page.wait_js("!!document.querySelector('.world3d-help[hidden]')")
    assert page.js(f"{DEBUG}.getInteractionFrame().priority") == "scene"
    page.js("window.dispatchEvent(new KeyboardEvent('keydown', { key: '?', bubbles: true }))")
    page.wait_js("!!document.querySelector('.world3d-help:not([hidden])')")
    page.js("document.querySelector('.world3d-canvas').dispatchEvent("
            "new PointerEvent('pointerdown', { bubbles: true }))")
    page.wait_js("!!document.querySelector('.world3d-help[hidden]')")

    # Modal > card: with a card open and help open, Esc closes help first.
    _click(page, '[data-anchor="location:2"]')
    page.wait_js("!!document.querySelector('#poi-card')")
    _click(page, ".world3d-help-btn")
    page.wait_js("!!document.querySelector('.world3d-help:not([hidden])')")
    page.press("Escape", "Escape", 27)
    page.wait_js("!!document.querySelector('.world3d-help[hidden]')")
    assert page.js("!!document.querySelector('#poi-card')"), "Esc closed help only (modal first)"
    page.press("Escape", "Escape", 27)
    page.wait_js("!document.querySelector('#poi-card')")
    assert page.js(f"{VIEW}.selection") is None

    # 4F: wheel zoom-in beyond the near limit opens the lens bridge.
    for _ in range(6):
        cx, cy = _canvas_center(page)
        _wheel_at(page, cx, cy, -1200)
    page.wait_js(f"{DEBUG}.getInteractionFrame().zoom.atLimit === true")
    frame = page.js(f"{DEBUG}.getInteractionFrame()")
    assert frame["wheel"] == {"lensOpen": True, "lensHook": "bridge"}
    assert page.js(ACTIONS) == []
    _no_script_errors(page)


def test_entity_card_keyboard_and_pointer_selection(chromium):
    """Tab order is deterministic by entity id; Enter/Space selects without
    writing; the entity card offers DOM-mode equivalents (place link +
    «Пойти сюда» through the existing moveTo); canvas LMB picks the hero;
    arrows pan and +/- zoom when the canvas is focused."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    _click(page, ".world3d-portrait")
    page.wait_js(f"{VIEW}.distance <= 72")
    _zoom_to_near(page)
    page.wait_js(f"{DEBUG}.frameCount > 5")

    # Objects load inside the near fetch window.
    page.wait_js(f"{VIEW}.entities.objects.some(o => o.key === 'object:shop-bread')")
    page.wait_js("!!document.querySelector('.world3d-object-focus[data-entity=\"object:shop-bread\"]')")

    # Deterministic DOM/tab order: locations (numeric), characters (numeric),
    # objects (lexical); all are native buttons with tabIndex >= 0.
    order = page.js("""(() => [...document.querySelectorAll(
        '.world3d-location, .world3d-occupant, .world3d-character, .world3d-object-focus')]
      .map(n => ({ key: n.dataset.anchor || n.dataset.entity,
                   tag: n.tagName, tab: n.tabIndex })))()""")
    assert order and all(o["tag"] == "BUTTON" and o["tab"] >= 0 for o in order), order
    keys = [o["key"] for o in order]
    rank = {"location": 0, "character": 1, "object": 2}
    ranked = [(rank[k.split(":", 1)[0]],
               int(k.split(":", 1)[1]) if k.split(":", 1)[1].isdigit()
               else k.split(":", 1)[1]) for k in keys]
    assert ranked == sorted(ranked), ranked

    # Anchor keyboard selection: focus -> Enter opens the POI card (zero writes).
    page.js("document.querySelector('.world3d-location[data-anchor=\"location:2\"]').focus()")
    assert page.js("document.activeElement.dataset.anchor") == "location:2"
    from tests.m440.test_goal_tasks_browser import _enter
    _enter(page)
    page.wait_js("!!document.querySelector('#poi-card')?.textContent.includes('Магазин')")
    assert page.js(ACTIONS) == []
    page.press("Escape", "Escape", 27)
    page.wait_js("!document.querySelector('#poi-card')")

    # Object keyboard selection: focus object focus button -> Enter opens the
    # entity card (name/type + place link + «Пойти сюда»); no write until the
    # explicit confirmation.
    page.js("document.querySelector('.world3d-object-focus[data-entity=\"object:shop-bread\"]').focus()")
    assert page.js("document.activeElement.dataset.entity") == "object:shop-bread"
    _enter(page)
    page.wait_js("!!document.querySelector('.world3d-card')?.textContent.includes('food_bread')")
    page.wait_js("!!document.querySelector('.world3d-card a[href=\"#/location/2\"]')")
    card_text = page.js("document.querySelector('.world3d-card').innerText")
    assert "Посмотреть место" in card_text and "Пойти сюда" in card_text, card_text
    assert page.js(f"{VIEW}.selection") == "object:shop-bread"
    assert page.js(ACTIONS) == []
    _frames(page, 2)
    _assert_card_clear(page, ".world3d-card")
    page.js("[...document.querySelectorAll('.world3d-card button')]"
            ".find(b => b.textContent.trim() === 'Пойти сюда').click()")
    page.wait_js(ACTIONS + ".length === 1")
    move = page.js(ACTIONS + "[0][2]")
    assert move["action_type"] == "MOVE" and move["params"]["location_id"] == 2
    page.wait_js("!document.querySelector('.world3d-card')")

    # Canvas LMB pick selects the hero avatar (entity card, zero new writes).
    page.wait_js("!!document.querySelector('.world3d-character')?.checkVisibility()")
    hero_point = page.js(f"""(() => {{
      const ctx = {VIEW};
      const hero = ctx.entities.characters.find(c => c.role === 'hero');
      if (!hero?.projection?.body) return null;
      const r = document.querySelector('.world3d-anchors').getBoundingClientRect();
      return [r.left + hero.projection.body.x, r.top + hero.projection.body.y];
    }})()""")
    assert hero_point, "hero projection must be visible at near band"
    _pointer(page, "mousePressed", hero_point[0], hero_point[1],
             button="left", buttons=1, clickCount=1)
    _pointer(page, "mouseReleased", hero_point[0], hero_point[1],
             button="left", clickCount=1)
    page.wait_js("!!document.querySelector('.world3d-card')")
    assert page.js(f"{VIEW}.selection") == "character:1"
    hero_card = page.js("document.querySelector('.world3d-card').innerText")
    assert "P" in hero_card and "Войти в место" in hero_card, hero_card
    assert len(page.js(ACTIONS)) == 1
    _frames(page, 2)
    _assert_card_clear(page, ".world3d-card")

    # Keyboard on canvas: arrows pan (target moves, yaw same), + zooms in.
    page.js("document.querySelector('.world3d-canvas').focus()")
    before_keys = page.js(VIEW)
    page.js("document.querySelector('.world3d-canvas').dispatchEvent("
            "new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true, cancelable: true }))")
    page.wait_js(f"{VIEW}.target.x !== {before_keys['target']['x']} || "
                 f"{VIEW}.target.z !== {before_keys['target']['z']}")
    assert page.js(f"{VIEW}.yaw") == pytest.approx(before_keys["yaw"], abs=1e-9)
    # Zoom out first (the near band is already at the zoom limit), then + zooms in.
    cx, cy = _canvas_center(page)
    _wheel_at(page, cx, cy, 1200)
    _wheel_at(page, cx, cy, 1200)
    page.wait_js(f"{VIEW}.distance > {24 + 1}")
    page.js("document.querySelector('.world3d-canvas').focus()")
    before_plus = page.js(VIEW)
    page.js("document.querySelector('.world3d-canvas').dispatchEvent("
            "new KeyboardEvent('keydown', { key: '+', bubbles: true, cancelable: true }))")
    page.wait_js(f"{VIEW}.distance < {before_plus['distance']} * 0.9")
    _no_script_errors(page)


def test_mobile_card_docked_fallback(chromium):
    """At <=720px the entity/POI card docks as a sheet that still avoids the
    hero projection and every HUD rect."""
    page = chromium(390, 844, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js("!!document.querySelector('.world3d-character')?.checkVisibility()")
    _click(page, ".world3d-character")
    page.wait_js("!!document.querySelector('.world3d-card')")
    page.wait_js("!!document.querySelector('.world3d-card').classList.contains('world3d-card-docked')")
    card = page.js("""(() => {
      const el = document.querySelector('.world3d-card');
      const r = el.getBoundingClientRect();
      return { dock: el.dataset.dock, width: r.width, left: r.left, right: r.right };
    })()""")
    assert card["dock"] in ("top", "bottom")
    assert card["width"] >= 340, card
    _frames(page, 2)
    _assert_card_clear(page, ".world3d-card")
    _no_script_errors(page)


def test_leaving_world_section_disposes_and_remounts_clean(chromium):
    """World-section navigation keeps the runtime; leaving it freezes frames
    and removes the host; re-entering mounts a fresh instance."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.js(f"(() => {{ window.__rt = {DEBUG}; return true; }})()")
    # Enter a place (runtime persists), then leave the world section entirely.
    _click(page, '[data-anchor="location:2"]')
    page.wait_js("!!document.querySelector('#poi-card a[href=\"#/location/2\"]')")
    page.js("document.querySelector('#poi-card a[href=\"#/location/2\"]').click()")
    page.wait_js(f"{VIEW}.view === 'place'")
    assert page.js(f"window.__rt === {DEBUG}")
    page.js("location.hash = '#/events'")
    page.wait_js("!document.querySelector('.world3d-host') && "
                 "!document.querySelector('.world3d-hold')")
    page.wait_js(f"({DEBUG}) === undefined")
    frozen = page.js("window.__rt.frameCount")
    page.js("new Promise(resolve => setTimeout(resolve, 300))", await_promise=True)
    assert page.js("window.__rt.frameCount") == frozen
    assert not page.js("!!document.querySelector('.world3d-canvas')")

    page.js("location.hash = '#/world'")
    _ready(page)
    assert page.js(f"window.__rt !== {DEBUG}"), "re-entry must mount a clean runtime"
    assert page.js("!!document.querySelector('.world-shell.world3d-active "
                   ".world3d-host .world3d-canvas')?.checkVisibility()")
    _no_script_errors(page)


def test_thoughts_bubble_anchors_to_hero_projection_at_near(chromium):
    """3D-mode equivalent of the m452 marker-anchored bubble: at the near band
    the thoughts bubble anchors to the hero projection (never inside the DOM
    #player-marker); other bands keep the fixed HUD bubble."""
    overrides = {**thoughts_api(True), **FIXTURES}
    page = chromium(1440, 900, overrides=overrides, events=EVENTS)
    _ready(page)
    page.wait_js("!!document.querySelector('#thoughts-bubble')", timeout=10)
    assert page.js("!document.querySelector('.world3d-thoughts')")
    _click(page, ".world3d-portrait")
    page.wait_js(f"{VIEW}.distance <= 72")
    _zoom_to_near(page)
    page.wait_js("!!document.querySelector('.world3d-host .world3d-thoughts')", timeout=8)
    result = page.js(f"""(() => {{
      const bubble = document.querySelector('#thoughts-bubble');
      const host = document.querySelector('.world3d-host');
      const marker = document.querySelector('#player-marker');
      const bounds = bubble.getBoundingClientRect();
      const hero = {VIEW}.heroElevation.screenBounds;
      return {{
        inHost: host.contains(bubble), inMarker: !!marker?.contains(bubble),
        hudClass: bubble.classList.contains('thoughts-bubble--hud'),
        bubble: {{ left: bounds.left, right: bounds.right,
                   top: bounds.top, bottom: bounds.bottom }},
        centerX: (bounds.left + bounds.right) / 2,
        hero,
        heroCenterX: (hero.left + hero.right) / 2,
        visible: bubble.checkVisibility(),
      }};
    }})()""")
    assert result["inHost"] and not result["inMarker"], result
    assert not result["hudClass"] and result["visible"], result
    assert result["bubble"]["bottom"] <= result["hero"]["top"] + 2, result
    assert abs(result["centerX"] - result["heroCenterX"]) <= 140, result

    # Zoom back out: band returns to far and the bubble becomes the fixed HUD.
    cx, cy = _canvas_center(page)
    for _ in range(3):
        _wheel_at(page, cx, cy, 1200)
    page.wait_js(f"{VIEW}.band === 'far'", timeout=8)
    page.wait_js("!!document.querySelector('#thoughts-bubble.thoughts-bubble--hud') && "
                 "!document.querySelector('.world3d-thoughts')", timeout=8)
    _no_script_errors(page)


def _save_screenshot(page, width, height, name):
    image = base64.b64decode(page.call("Page.captureScreenshot", {"format": "png"})["data"])
    SCRATCH.mkdir(parents=True, exist_ok=True)
    (SCRATCH / f"{name}.png").write_bytes(image)
    assert len(image) > 5000, (name, len(image))


def _open_help(page):
    _click(page, ".world3d-help-btn")
    page.wait_js("!!document.querySelector('.world3d-help:not([hidden])')")


def _close_help(page):
    _click(page, ".world3d-help-btn")
    page.wait_js("!!document.querySelector('.world3d-help[hidden]')")


def test_touch_gestures_pinch_zoom_and_twist_rotate(chromium):
    """Touch: one-finger drag pans (click suppressed), two-finger pinch
    zooms toward the midpoint, two-finger twist rotates yaw, and no click
    selection survives a pinch."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    cx, cy = _canvas_center(page)

    # One-finger drag = pan (existing single-pointer gesture).
    before = page.js(VIEW)
    _pointer_ev(page, "pointerdown", 11, cx, cy)
    _pointer_ev(page, "pointermove", 11, cx + 60, cy + 20)
    _pointer_ev(page, "pointerup", 11, cx + 60, cy + 20)
    page.wait_js(f"{VIEW}.target.x !== {before['target']['x']} || "
                 f"{VIEW}.target.z !== {before['target']['z']}")
    assert page.js(f"{VIEW}.selection") is None
    assert page.js("!document.querySelector('.world3d-card') && "
                   "!document.querySelector('#poi-card')")

    # Two-finger pinch out (spread) zooms in toward the midpoint; the
    # simultaneous vertical offset twists yaw.
    before_pinch = page.js(VIEW)
    _pointer_ev(page, "pointerdown", 21, cx - 100, cy)
    _pointer_ev(page, "pointerdown", 22, cx + 100, cy)
    _pointer_ev(page, "pointermove", 22, cx + 220, cy + 60)
    page.wait_js(f"{VIEW}.distance < {before_pinch['distance']} - 1")
    page.wait_js(f"{VIEW}.yaw !== {before_pinch['yaw']}")
    assert page.js(f"{VIEW}.pitch") == pytest.approx(before_pinch["pitch"], abs=1e-9)
    _pointer_ev(page, "pointerup", 22, cx + 220, cy + 60)
    _pointer_ev(page, "pointerup", 21, cx - 100, cy)
    assert page.js(f"{VIEW}.selection") is None
    # A click delivered after the pinch is suppressed (no selection/card).
    page.js(f"""document.querySelector('.world3d-canvas').dispatchEvent(
      new MouseEvent('click', {{ clientX: {cx}, clientY: {cy}, detail: 1,
                               bubbles: true, cancelable: true }}))""")
    assert page.js(f"{VIEW}.selection") is None
    assert page.js("!document.querySelector('.world3d-card') && "
                   "!document.querySelector('#poi-card')")
    assert page.js(ACTIONS) == []
    _no_script_errors(page)


def test_place_view_dolly_diag_and_stage_chrome(chromium):
    """Place view: dolly to near cap, compact top-right diagnostics, hero
    marker compact/dark in the stage, place-active chrome offsets, and the
    validated return restores the world origin distance."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    initial = page.js(VIEW)
    _click(page, '[data-anchor="location:2"]')
    page.wait_js("!!document.querySelector('#poi-card a[href=\"#/location/2\"]')")
    page.js("document.querySelector('#poi-card a[href=\"#/location/2\"]').click()")
    page.wait_js(f"{VIEW}.view === 'place' && "
                 "document.querySelector('.place-shell')?.classList.contains('world3d-active')")
    _frames(page, 2)
    place = page.js(VIEW)
    assert place["distance"] == pytest.approx(min(initial["distance"], 40), abs=0.01)
    assert place["yaw"] == pytest.approx(initial["yaw"], abs=1e-9)
    assert place["pitch"] == pytest.approx(initial["pitch"], abs=1e-9)

    geom = page.js("""(() => {
      const stage = document.querySelector('.place-stage').getBoundingClientRect();
      const diag = document.querySelector('.place-shell .world3d-diag').getBoundingClientRect();
      return {
        stage: { left: stage.left, right: stage.right, top: stage.top, bottom: stage.bottom },
        diag: { left: diag.left, right: diag.right, top: diag.top, bottom: diag.bottom },
        center: { x: (stage.left + stage.right) / 2, y: (stage.top + stage.bottom) / 2 },
      };
    })()""")
    assert geom["diag"]["top"] <= geom["stage"]["top"] + 16, geom
    assert geom["stage"]["right"] - geom["diag"]["right"] <= 16, geom
    assert geom["diag"]["left"] > geom["center"]["x"], geom
    assert geom["diag"]["top"] < geom["center"]["y"], geom

    marker = page.js("""(() => {
      const node = document.querySelector('.place-stage .world3d-character');
      const r = node.getBoundingClientRect();
      return { w: r.width, h: r.height, color: getComputedStyle(node).color,
               visible: node.checkVisibility() };
    })()""")
    assert marker["visible"] and marker["w"] < 44 and marker["h"] < 44, marker
    assert marker["color"] == "rgb(29, 21, 6)", marker

    assert page.js("document.body.classList.contains('world3d-place-active')")
    # Round 3 decision: fixed hero/compass chrome is hidden in place view
    # (their info is duplicated in place-context; fixed positioning inside
    # ctx-topbar cannot anchor to the stage).
    assert page.js("!document.querySelector('.world3d-place-active .m3-hero')?.checkVisibility()")
    assert page.js("!document.querySelector('.world3d-place-active "
                   ".world3d-compass')?.checkVisibility()")

    assert _click_text(page, ".place-topbar button", "← Остров")
    page.wait_js(f"{VIEW}.view === 'world'")
    _frames(page, 2)
    returned = page.js(VIEW)
    assert returned["distance"] == pytest.approx(initial["distance"], abs=0.01)
    assert page.js("!document.body.classList.contains('world3d-place-active')")
    _no_script_errors(page)


def test_conversation_chrome_desktop(chromium):
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.js("location.hash = '#/location/1'")
    page.wait_js(f"{VIEW}.view === 'place'")
    _frames(page, 2)
    assert _click_text(page, ".place-shell button", "Поговорить")
    page.wait_js("location.hash === '#/chat' && !!document.querySelector('.world3d-chat-dock')")
    _frames(page, 2)
    geom = _chat_geometry(page)
    _assert_chat_geometry(geom)
    _assert_help_above_dock(page)
    _no_script_errors(page)


def test_conversation_chrome_and_mobile_composer(chromium):
    page = chromium(390, 844, overrides=BASE, events=EVENTS)
    _ready(page)
    page.js("location.hash = '#/location/1'")
    page.wait_js(f"{VIEW}.view === 'place'")
    _frames(page, 2)
    assert _click_text(page, ".place-shell button", "Поговорить")
    page.wait_js("location.hash === '#/chat' && !!document.querySelector('.world3d-chat-dock')")
    _frames(page, 2)
    geom = _chat_geometry(page)
    _assert_chat_geometry(geom, mobile=True)
    _assert_help_above_dock(page)
    _no_script_errors(page)


def test_touch_partial_lift_and_third_finger_lifecycle(chromium):
    """Multi-pointer lifecycle: lifting one finger continues the remaining
    finger as a pan; a third finger ending mid-pinch keeps the pinch alive;
    the pointers map never retains phantom ids after all fingers lift."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    cx, cy = _canvas_center(page)

    # Partial lift: pinch with two fingers, lift one, the other pans.
    before = page.js(VIEW)
    _pointer_ev(page, "pointerdown", 21, cx - 80, cy)
    _pointer_ev(page, "pointerdown", 22, cx + 80, cy)
    _pointer_ev(page, "pointermove", 22, cx + 160, cy)
    page.wait_js(f"{VIEW}.distance < {before['distance']} - 1")
    _pointer_ev(page, "pointerup", 22, cx + 160, cy)
    state = page.js(f"{DEBUG}.getInteractionFrame()")
    assert state["multi"] is False and state["pointers"] == 1, state
    mid = page.js(VIEW)
    _pointer_ev(page, "pointermove", 21, cx - 30, cy + 30)
    page.wait_js(f"{VIEW}.target.x !== {mid['target']['x']} || "
                 f"{VIEW}.target.z !== {mid['target']['z']}")
    _pointer_ev(page, "pointerup", 21, cx - 30, cy + 30)
    state = page.js(f"{DEBUG}.getInteractionFrame()")
    assert state["multi"] is False and state["pointers"] == 0, state
    assert page.js(f"{VIEW}.selection") is None

    # Third finger touches and lifts during a pinch: the pinch stays alive,
    # and the remaining finger pans after its partner lifts.
    before3 = page.js(VIEW)
    _pointer_ev(page, "pointerdown", 31, cx - 80, cy)
    _pointer_ev(page, "pointerdown", 32, cx + 80, cy)
    _pointer_ev(page, "pointerdown", 33, cx, cy + 10)
    assert page.js(f"{DEBUG}.getInteractionFrame()")["pointers"] == 3
    _pointer_ev(page, "pointermove", 32, cx + 160, cy)
    page.wait_js(f"{VIEW}.distance < {before3['distance']} - 1")
    _pointer_ev(page, "pointerup", 33, cx, cy + 10)
    state = page.js(f"{DEBUG}.getInteractionFrame()")
    assert state["multi"] is True and state["pointers"] == 2, state
    dist_after_third = page.js(f"{VIEW}.distance")
    _pointer_ev(page, "pointermove", 32, cx + 220, cy)
    page.wait_js(f"{VIEW}.distance < {dist_after_third} - 0.5")
    _pointer_ev(page, "pointerup", 31, cx - 80, cy)
    state = page.js(f"{DEBUG}.getInteractionFrame()")
    assert state["multi"] is False and state["pointers"] == 1, state
    mid3 = page.js(VIEW)
    _pointer_ev(page, "pointermove", 32, cx + 270, cy + 20)
    page.wait_js(f"{VIEW}.target.x !== {mid3['target']['x']} || "
                 f"{VIEW}.target.z !== {mid3['target']['z']}")
    _pointer_ev(page, "pointerup", 32, cx + 270, cy + 20)
    state = page.js(f"{DEBUG}.getInteractionFrame()")
    assert state["multi"] is False and state["pointers"] == 0, state
    assert page.js(f"{VIEW}.selection") is None
    assert page.js(ACTIONS) == []
    _no_script_errors(page)


def test_place_view_mobile_diag_and_chrome(chromium):
    """Mobile place: compact top-right diagnostics (< 200px, bottom:auto),
    the ? help button sits top-left without overlapping diag rows, and the
    fixed hero/compass chrome is hidden."""
    page = chromium(390, 844, overrides=BASE, events=EVENTS)
    _ready(page)
    page.js("location.hash = '#/location/1'")
    page.wait_js(f"{VIEW}.view === 'place'")
    _frames(page, 2)
    geom = page.js("""(() => {
      const rect = (sel) => { const n = document.querySelector(sel);
        if (!n) return null; const r = n.getBoundingClientRect();
        return { left: r.left, right: r.right, top: r.top, bottom: r.bottom,
                 width: r.width, height: r.height }; };
      const stage = rect('.place-stage');
      const diag = rect('.place-shell .world3d-diag');
      const help = rect('.place-shell .world3d-help-btn');
      return {
        stage, diag, help,
        helpVisible: document.querySelector('.place-shell .world3d-help-btn')?.checkVisibility(),
        heroHidden: !document.querySelector('.world3d-place-active .m3-hero')?.checkVisibility(),
        compassHidden: !document.querySelector(
          '.world3d-place-active .world3d-compass')?.checkVisibility(),
        placeActive: document.body.classList.contains('world3d-place-active'),
      };
    })()""")
    assert geom["diag"] and geom["diag"]["height"] < 200, geom
    assert geom["diag"]["top"] <= geom["stage"]["top"] + 16, geom
    assert geom["stage"]["right"] - geom["diag"]["right"] <= 16, geom
    assert geom["help"] and geom["helpVisible"], geom
    assert geom["help"]["top"] <= geom["stage"]["top"] + 16, geom
    assert geom["help"]["left"] <= geom["stage"]["left"] + 20, geom
    assert geom["help"]["width"] >= 44 and geom["help"]["height"] >= 44, geom
    a, b = geom["diag"], geom["help"]
    assert (a["left"] >= b["right"] or a["right"] <= b["left"]
            or a["top"] >= b["bottom"] or a["bottom"] <= b["top"]), geom
    assert geom["heroHidden"] and geom["compassHidden"] and geom["placeActive"], geom
    _no_script_errors(page)


def test_screenshots_round3(chromium):
    """Round 3 proof: desktop+mobile place, conversation and help."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.js("location.hash = '#/location/1'")
    page.wait_js(f"{VIEW}.view === 'place'")
    _frames(page, 2)
    _save_screenshot(page, 1440, 900, "round3-desktop-place")
    assert _click_text(page, ".place-shell button", "Поговорить")
    page.wait_js("location.hash === '#/chat' && !!document.querySelector('.world3d-chat-dock')")
    _frames(page, 2)
    _save_screenshot(page, 1440, 900, "round3-desktop-conversation")
    _assert_help_above_dock(page)
    page.js("document.querySelector('.world3d-help-btn').click()")
    page.wait_js("!!document.querySelector('.world3d-help:not([hidden])')")
    _frames(page, 1)
    _save_screenshot(page, 1440, 900, "round3-desktop-conversation-help")
    page.js("document.querySelector('.world3d-help-btn').click()")
    page.wait_js("!!document.querySelector('.world3d-help[hidden]')")
    page.js("location.hash = '#/world'")
    page.wait_js(f"{VIEW}.view === 'world'")
    _frames(page, 2)
    _open_help(page)
    _frames(page, 1)
    _save_screenshot(page, 1440, 900, "round3-desktop-help")
    _close_help(page)
    _no_script_errors(page)


def test_screenshots_round3_mobile(chromium):
    mobile = chromium(390, 844, overrides=BASE, events=EVENTS)
    _ready(mobile)
    mobile.js("location.hash = '#/location/1'")
    mobile.wait_js(f"{VIEW}.view === 'place'")
    _frames(mobile, 2)
    _save_screenshot(mobile, 390, 844, "round3-mobile-place")
    assert _click_text(mobile, ".place-shell button", "Поговорить")
    mobile.wait_js("location.hash === '#/chat' && !!document.querySelector('.world3d-chat-dock')")
    _frames(mobile, 2)
    _save_screenshot(mobile, 390, 844, "round3-mobile-conversation")
    _assert_help_above_dock(mobile)
    mobile.js("document.querySelector('.world3d-help-btn').click()")
    mobile.wait_js("!!document.querySelector('.world3d-help:not([hidden])')")
    _frames(mobile, 1)
    _save_screenshot(mobile, 390, 844, "round3-mobile-conversation-help")
    mobile.js("document.querySelector('.world3d-help-btn').click()")
    mobile.wait_js("!!document.querySelector('.world3d-help[hidden]')")
    mobile.js("location.hash = '#/world'")
    mobile.wait_js(f"{VIEW}.view === 'world'")
    _frames(mobile, 2)
    _open_help(mobile)
    _frames(mobile, 1)
    _save_screenshot(mobile, 390, 844, "round3-mobile-help")
    _close_help(mobile)
    _no_script_errors(mobile)


def test_screenshots_desktop_and_mobile(chromium):
    """Owner-visible desktop proof (round2): world, help, POI card, entity
    card, place and conversation overlay. Every card state asserts the
    hero/HUD non-overlap contract before capture."""
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    _frames(page, 2)
    _save_screenshot(page, 1440, 900, "round2-desktop-world")
    _open_help(page)
    rows = _assert_help_rows(page)
    assert len(rows) >= 11
    _save_screenshot(page, 1440, 900, "round2-desktop-help")
    _close_help(page)
    _click(page, '[data-anchor="location:2"]')
    page.wait_js("!!document.querySelector('#poi-card')?.classList.contains('world3d-card-placed')")
    _frames(page, 2)
    _assert_card_clear(page, "#poi-card", wait_for_stability=True)
    _save_screenshot(page, 1440, 900, "round2-desktop-card-poi")
    page.press("Escape", "Escape", 27)
    page.wait_js("!document.querySelector('#poi-card')")
    _click(page, ".world3d-character")
    page.wait_js("!!document.querySelector('.world3d-card')?.classList.contains('world3d-card-placed')")
    _frames(page, 2)
    _assert_card_clear(page, ".world3d-card")
    _save_screenshot(page, 1440, 900, "round2-desktop-card-entity")
    _click(page, ".world3d-card-close")
    page.wait_js("!document.querySelector('.world3d-card')")
    _click(page, '[data-anchor="location:2"]')
    page.wait_js("!!document.querySelector('#poi-card a[href=\"#/location/2\"]')")
    page.js("document.querySelector('#poi-card a[href=\"#/location/2\"]').click()")
    page.wait_js(f"{VIEW}.view === 'place'")
    _frames(page, 2)
    _save_screenshot(page, 1440, 900, "round2-desktop-place")
    page.js("location.hash = '#/location/1'")
    page.wait_js(f"{VIEW}.view === 'place' && location.hash === '#/location/1'")
    _frames(page, 2)
    assert _click_text(page, ".place-shell button", "Поговорить")
    page.wait_js("location.hash === '#/chat' && !!document.querySelector('.world3d-chat-dock')")
    _frames(page, 2)
    _save_screenshot(page, 1440, 900, "round2-desktop-conversation")
    _no_script_errors(page)


def test_screenshots_mobile(chromium):
    mobile = chromium(390, 844, overrides=BASE, events=EVENTS)
    _ready(mobile)
    _frames(mobile, 2)
    _save_screenshot(mobile, 390, 844, "round2-mobile-world")
    _open_help(mobile)
    _assert_help_rows(mobile)
    _save_screenshot(mobile, 390, 844, "round2-mobile-help")
    _close_help(mobile)
    _click(mobile, ".world3d-character")
    mobile.wait_js("!!document.querySelector('.world3d-card')?.classList.contains('world3d-card-docked')")
    _frames(mobile, 2)
    _assert_card_clear(mobile, ".world3d-card")
    _save_screenshot(mobile, 390, 844, "round2-mobile-card-entity")
    _click(mobile, ".world3d-card-close")
    mobile.wait_js("!document.querySelector('.world3d-card')")
    clicked = mobile.js("""(() => {
      const label = [...document.querySelectorAll('.world3d-location')]
        .find(n => n.checkVisibility() && !n.hidden);
      if (!label) return null;
      label.click();
      return label.dataset.anchor;
    })()""")
    assert clicked, "a visible location label must exist on mobile"
    mobile.wait_js("!!document.querySelector('#poi-card')?.classList.contains('world3d-card-placed')")
    mobile.wait_js("!!document.querySelector('#poi-card')?.classList.contains('world3d-card-docked')")
    _frames(mobile, 2)
    _assert_card_clear(mobile, "#poi-card")
    _save_screenshot(mobile, 390, 844, "round2-mobile-card-poi")
    mobile.press("Escape", "Escape", 27)
    mobile.wait_js("!document.querySelector('#poi-card')")
    mobile.js("location.hash = '#/location/1'")
    mobile.wait_js(f"{VIEW}.view === 'place'")
    _frames(mobile, 2)
    _save_screenshot(mobile, 390, 844, "round2-mobile-place")
    assert _click_text(mobile, ".place-shell button", "Поговорить")
    mobile.wait_js("location.hash === '#/chat' && !!document.querySelector('.world3d-chat-dock')")
    _frames(mobile, 2)
    _save_screenshot(mobile, 390, 844, "round2-mobile-conversation")
    _no_script_errors(mobile)


def test_node_pure_logic_and_source_pins():
    subprocess.run(
        ["node", "--test", str(Path(__file__).with_name("world3d_4c.test.mjs"))],
        check=True,
    )
    app = (WEB / "app.js").read_text(encoding="utf-8")
    for word, count in (("none", 10), ("checking", 1), ("valid", 6),
                        ("departed", 5), ("unavailable", 13)):
        assert app.count(f'"{word}"') == count, word
    assert "innerHTML" not in app
    assert len(re.findall(r"S\.mapFocusManual\s*=\s*true", app)) == 2
    assert len(re.findall(r'action_type:\s*"MOVE"', app)) == 1
    assert app.count('import("./world3d/runtime.js")') == 1
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert css.count("--w-line:") == 4
    assert css.rstrip().endswith(".conn-banner.hidden { display: none; }")
    # Every new world3d module imports only relative modules + node syntax.
    for name in ("camera.js", "overlay.js", "input.js", "renderer.js", "runtime.js"):
        path = WEB / "world3d" / name
        subprocess.run(["node", "--check", str(path)], check=True)
