"""#477 PR-6 — Exila concierge cat: browser journeys (production assets).

Covers:
- welcome card state-aware hint line (present at the pier vs boat away);
- place context panel Exila block only at the hero's location while present,
  roster «Эксила» row, pet → lens opens on her LOCATION target;
- 3D avatar present from the creatures payload (label «Эксила», role exila),
  absent/boat_away → despawned;
- screenshots saved to /tmp/opencode/lifesim-pr6/.
"""

import base64
import json
from pathlib import Path

from tests.m307.journey_harness import WORLD
from tests.m441.test_thoughts_browser import _reply
from tests.m479.test_browser import (
    DEBUG,
    _click,
    _no_script_errors,
    _ready,
    chromium,
)

__all__ = ["chromium"]

SCRATCH = Path("/tmp/opencode/lifesim-pr6")
VIEW = f"{DEBUG}.getViewContext()"
EXILA_ID = "exila_1"
AT_PIER = [{"id": EXILA_ID, "kind": "exila", "name": "Эксила",
            "location_id": 7, "state": "pier_greeting"}]
AT_HOME = [{"id": EXILA_ID, "kind": "exila", "name": "Эксила",
            "location_id": 1, "state": "roaming"}]
AWAY = [{"id": EXILA_ID, "kind": "exila", "name": "Эксила",
         "location_id": None, "state": "boat_away"}]
INTERACT_OK = {"ok": True, "action": "pet", "state": "roaming",
               "interactions_count": 1}
OBSERVATION = {"observation": {"id": "1", "status": "failed"}}


def _overrides(creatures):
    return {
        "GET /world": _reply({**WORLD, "creatures": creatures}),
        "GET /creatures": _reply({"creatures": creatures}),
        f"POST /creatures/{EXILA_ID}/interact": _reply(INTERACT_OK),
        "POST /visual/observations": _reply(OBSERVATION),
        "GET /locations/1/objects": _reply([]),
        "GET /locations/2/objects": _reply([]),
        "GET /locations/7/objects": _reply([]),
    }


def _save_shot(page, name):
    image = base64.b64decode(page.call("Page.captureScreenshot", {"format": "png"})["data"])
    SCRATCH.mkdir(parents=True, exist_ok=True)
    target = SCRATCH / name
    target.write_bytes(image)
    return target.is_file() and target.stat().st_size > 1000


def _set_fixture_creatures(page, creatures):
    page.js(f"window.__api['GET /world'].body.creatures = {json.dumps(creatures)};")


def _show_welcome(page):
    # Force a fresh viewWorld with the one-time flag cleared (the harness
    # normally presets it, so the card stays dismissed on the first render).
    page.js("""localStorage.removeItem('vl1.welcome.done');
        window.dispatchEvent(new HashChangeEvent('hashchange'));""")
    page.wait_js("!!document.querySelector('.world-shell')")


def _welcome_text(page):
    return page.js("""(() => {
      const el = document.querySelector('.welcome-exila');
      return el ? el.textContent : null;
    })()""")


def _goto_place(page, loc_id):
    page.js(f"location.hash = '#/location/{loc_id}';")
    page.wait_js("!!document.querySelector('.place-shell')")


def test_exila_desktop_welcome_place_lens_and_3d(chromium):
    page = chromium(1440, 900, overrides=_overrides(AT_PIER))
    _ready(page)

    # --- welcome hint: present at the pier ---
    _show_welcome(page)
    page.wait_js("!!document.querySelector('.welcome-exila')")
    assert _welcome_text(page) == "Эксила у причала — погладь её, она покажет ключ."
    assert _save_shot(page, "round10-desktop-welcome-present.png")

    # --- welcome hint: away on the boat ---
    _set_fixture_creatures(page, AWAY)
    _show_welcome(page)
    page.wait_js("!!document.querySelector('.welcome-exila')")
    away_text = _welcome_text(page)
    assert "Эксила ушла на катере — следы на причале" in away_text, away_text
    assert "Причал" in away_text, away_text
    steps = page.js("""[...document.querySelectorAll('.welcome-exila-steps li')]
        .map(li => li.textContent)""")
    assert len(steps) == 3, steps
    assert any("причал" in step.lower() for step in steps), steps
    assert steps[1] == "Эксила вернётся к причалу — загляни позже.", steps
    assert not any("жител" in step.lower() for step in steps), steps
    colors = page.js("""(() => {
      const line = document.querySelector('.welcome-exila-line');
      const stepsEl = document.querySelector('.welcome-exila-steps');
      return [getComputedStyle(line).color, getComputedStyle(stepsEl).color];
    })()""")
    assert colors[0] == colors[1], colors
    assert _save_shot(page, "round10-desktop-welcome-away.png")

    # --- away/absent path: pier trace line + resident guidance ---
    page.js("""window.__api['GET /characters/1'].body.location_id = 7;
        window.__api['GET /characters/1'].body.name = 'P';""")
    _goto_place(page, 7)
    page.wait_js("!!document.querySelector('.place-exila-away')")
    trace = page.js("document.querySelector('.place-exila-trace').textContent")
    assert trace == "Здесь была Эксила"
    hints = page.js("""[...document.querySelectorAll('.place-exila-hint')]
        .map(n => n.textContent).join(' ')""")
    assert "Эксилы нет на месте — она вернётся к причалу" in hints, hints
    assert "Местные" not in hints, hints
    # F5: the gaze button is active (not disabled) while she is away.
    assert not page.js("""document.querySelector('.place-exila-away button').disabled""")
    assert page.js("""(() => {
      const btn = document.querySelector('.place-exila-away button');
      return getComputedStyle(btn).opacity !== '0.55'
        && btn.textContent === 'Спросить путь';
    })()""")
    trace_color = page.js("""getComputedStyle(
        document.querySelector('.place-exila-trace')).color""")
    assert trace_color == "rgb(221, 229, 236)", trace_color
    # N1: on desktop the block lives in the right context column and is fully
    # in the viewport without scrolling (buttons visible).
    trace_layout = page.js("""(() => {
      const block = document.querySelector('.place-exila-away');
      const stage = document.querySelector('.place-stage');
      const context = document.querySelector('.place-context');
      const shell = document.querySelector('.place-shell');
      const b = block.getBoundingClientRect();
      const s = stage.getBoundingClientRect();
      const c = context.getBoundingClientRect();
      const btn = block.querySelector('button').getBoundingClientRect();
      return { top: b.top, bottom: b.bottom, left: b.left, right: b.right,
        stageRight: s.right, contextLeft: c.left, btnBottom: btn.bottom,
        btnLeft: btn.left, vh: innerHeight, vw: innerWidth,
        scrollY: window.scrollY, shellScroll: shell ? shell.scrollTop : 0 };
    })()""")
    assert trace_layout["scrollY"] == 0 and trace_layout["shellScroll"] == 0, trace_layout
    assert trace_layout["left"] >= trace_layout["stageRight"] - 1, trace_layout
    assert abs(trace_layout["left"] - trace_layout["contextLeft"]) <= 1, trace_layout
    assert trace_layout["top"] >= 0 and trace_layout["right"] <= trace_layout["vw"], trace_layout
    assert trace_layout["bottom"] <= trace_layout["vh"], trace_layout
    assert trace_layout["btnBottom"] <= trace_layout["vh"], trace_layout
    assert _save_shot(page, "round10-desktop-pier-trace.png")
    # Gaze remotely → POST action=gaze → toast with the suggested place.
    page.js("window.__api['POST /creatures/exila_1/interact'] = {status: 200, "
        "body: {ok: true, action: 'gaze', state: 'boat_away', "
        "interactions_count: 0, suggested_location_id: 7}};")
    page.js("document.querySelector('.place-exila-away button').click();")
    page.wait_js("""document.querySelector('#toast').textContent ===
        'Эксила советует: Причал'""")
    gaze_call = page.js("""window.__calls.filter(([m, p]) => m === 'POST' &&
        p === '/creatures/exila_1/interact').pop()[2]""")
    assert gaze_call["action"] == "gaze"
    page.js("window.__api['POST /creatures/exila_1/interact'] = {status: 200, "
        "body: {ok: true, action: 'pet', state: 'roaming', "
        "interactions_count: 1}};")
    page.js("window.__api['GET /characters/1'].body.location_id = 1;")

    # --- place panel: present at the hero location (1) ---
    _set_fixture_creatures(page, AT_HOME)
    _goto_place(page, 1)
    page.wait_js("!!document.querySelector('.place-exila')")
    buttons = page.js("""[...document.querySelectorAll('.place-exila-actions button')]
        .map(b => b.textContent)""")
    assert buttons == ["Погладить Эксилу", "Позвать", "Спросить путь"], buttons
    roster = page.js("document.querySelector('.place-about')?.textContent || ''")
    assert "Эксила" in roster and "кошка-консьержка" in roster, roster
    order = page.js("""[...document.querySelector('.place-grid').children]
        .map(n => n.className)""")
    assert any("place-stage" in c for c in order) and "place-exila" in order[1] \
        and "place-context" in order[2], order
    assert _save_shot(page, "round10-desktop-place-exila.png")

    # remote place: the block is not shown (hero is not there).
    _goto_place(page, 2)
    assert page.js("document.querySelectorAll('.place-exila').length") == 0

    # --- pet → POST interact (command registry) → lens opens on LOCATION 1 ---
    _goto_place(page, 1)
    page.wait_js("!!document.querySelector('.place-exila')")
    assert page.js("""(() => {
      const b = [...document.querySelectorAll('.place-exila-actions button')]
        .find(x => x.textContent === 'Погладить Эксилу');
      if (!b) return false;
      b.click();
      return true;
    })()""")
    page.wait_js("""window.__calls.some(([m, p]) => m === 'POST' &&
        p === '/creatures/exila_1/interact')""")
    page.wait_js("""window.__calls.some(([m, p]) => m === 'POST' &&
        p === '/visual/observations')""")
    interact_call = page.js("""window.__calls.filter(([m, p]) => m === 'POST' &&
        p === '/creatures/exila_1/interact').pop()[2]""")
    assert interact_call["action"] == "pet"
    obs_body = page.js("""window.__calls.find(([m, p]) => m === 'POST' &&
        p === '/visual/observations')[2]""")
    assert obs_body["target"] == {"kind": "creature", "id": "exila_1"}, obs_body
    assert page.js("!!document.querySelector('.m3-lens-card')")
    assert page.js("""Object.keys(localStorage)
        .some(k => k.startsWith('vl1.command.v1:'))"""), "command registry entry"
    toast_text = page.js("document.querySelector('#toast').textContent")
    assert toast_text == "Ключ у лап Эксилы — осмотри её"

    # --- observation-unavailable fallback (503): guidance toast, lens closed ---
    _click(page, ".m3-lens-slot")
    page.wait_js("!document.body.classList.contains('m3-lens')")
    page.js("window.__api['POST /visual/observations'] = "
        "{status: 503, body: {detail: 'observations disabled'}};")
    assert page.js("""(() => {
      const b = [...document.querySelectorAll('.place-exila-actions button')]
        .find(x => x.textContent === 'Погладить Эксилу');
      if (!b) return false;
      b.click();
      return true;
    })()""")
    page.wait_js("""document.querySelector('#toast').textContent ===
        'Осмотр сейчас недоступен — ключ у лап Эксилы, подойди ближе'""")
    final_toast = page.js("document.querySelector('#toast').textContent")
    assert final_toast == "Осмотр сейчас недоступен — ключ у лап Эксилы, подойди ближе"
    assert "причал" not in final_toast.lower(), final_toast
    assert page.js("!document.body.classList.contains('m3-lens')")
    assert page.js("""(() => {
      const card = document.querySelector('.m3-lens-card');
      return !card || card.children.length === 0;
    })()""")
    page.js("window.__api['POST /visual/observations'] = "
        "{status: 200, body: {observation: {id: '1', status: 'failed'}}};")

    # --- 3D avatar present, then absent (boat away despawns) ---
    page.js("location.hash = '#/world';")
    page.wait_js("location.hash === '#/world'")
    page.wait_js("!!document.querySelector('.world-shell')")
    page.wait_js("!!document.querySelector('.world3d-host')")
    _ready(page)
    # F2: the close-up is captured with Exila PRESENT (roaming at location 1).
    creature_state = page.js("""(() => {
      const list = window.__api['GET /world'].body.creatures || [];
      return list.map(c => [c.state, c.location_id]);
    })()""")
    assert creature_state == [["roaming", 1]], creature_state
    page.wait_js(f"{VIEW}.entities.characters.some(c => c.role === 'exila')", timeout=30)
    exila = page.js(f"{VIEW}.entities.characters.find(c => c.role === 'exila')")
    assert exila["key"] == f"creature:{EXILA_ID}"
    assert exila["visible"] is True
    assert page.js("""(() => {
      const node = document.querySelector('[data-anchor="creature:exila_1"]');
      return !!node && node.textContent === 'Эксила'
        && node.className.includes('world3d-character');
    })()""")
    # Close-up: dismiss the welcome card, close any lens, focus the camera on
    # the exila entity and zoom to the near limit (~24.5).
    page.js("""(() => {
      const dismiss = document.querySelector('.welcome-card button');
      if (dismiss) dismiss.click();
      if (document.body.classList.contains('m3-lens')) {
        document.querySelector('.m3-lens-slot')?.click();
      }
    })()""")
    assert page.js("""document.querySelector('.world3d-host').__world3d
        .focusEntity('creature:exila_1')""")
    page.js("""(() => {
      const canvas = document.querySelector('.world3d-canvas');
      const host = document.querySelector('.world3d-host');
      const dbg = host.__world3d;
      const box = canvas.getBoundingClientRect();
      for (let i = 0; i < 16; i += 1) {
        const point = dbg.projectEntity('creature:exila_1');
        if (!point) break;
        const current = dbg.getViewContext().distance;
        const deltaY = Math.log(24.5 / current) / 0.0015;
        canvas.dispatchEvent(new WheelEvent('wheel', {
          deltaY, clientX: box.left + point.x,
          clientY: box.top + point.y, bubbles: true, cancelable: true,
        }));
      }
    })()""")
    page.wait_js(f"{VIEW}.distance < 26")
    # Rotate the camera around the focused cat to a 3/4 profile with a lower
    # pitch so ears, muzzle, striped tail and paws read clearly.
    page.call("Input.dispatchMouseEvent", {
        "type": "mousePressed", "x": 720, "y": 450, "button": "right",
        "buttons": 2, "clickCount": 1,
    })
    page.call("Input.dispatchMouseEvent", {
        "type": "mouseMoved", "x": 1060, "y": 420, "button": "right", "buttons": 2,
    })
    page.call("Input.dispatchMouseEvent", {
        "type": "mouseReleased", "x": 1060, "y": 420, "button": "right", "clickCount": 1,
    })
    frames = page.js(f"{DEBUG}.frameCount")
    page.wait_js(f"{DEBUG}.frameCount > {frames + 2}")
    # F3: the Exila label is visible in the near frame, hit-testable, and
    # clear of the HUD rects.
    label_facts = page.js("""(() => {
      const node = document.querySelector('[data-anchor="creature:exila_1"]');
      if (!node) return null;
      const r = node.getBoundingClientRect();
      const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
      const hit = document.elementFromPoint(cx, cy);
      const hudSel = '.m3-hero, .world3d-diag, .world-pill, .m3-toppill, '
        + '.world3d-compass, .world3d-help-btn, .world-panel, .place-context, '
        + '.place-topbar, .welcome-card';
      const hud = [...document.querySelectorAll(hudSel)]
        .filter(n => n.checkVisibility())
        .map(n => n.getBoundingClientRect())
        .filter(b => b.width > 0 && b.height > 0);
      const overlaps = hud.some(b => r.left < b.right && r.right > b.left
        && r.top < b.bottom && r.bottom > b.top);
      return {
        visible: node.checkVisibility() && !node.hidden,
        text: node.textContent,
        hits: !!hit && (hit === node || node.contains(hit)),
        overlaps, rect: { left: r.left, top: r.top, width: r.width, height: r.height },
      };
    })()""")
    assert label_facts and label_facts["visible"], label_facts
    assert label_facts["text"] == "Эксила"
    assert label_facts["hits"], label_facts
    assert not label_facts["overlaps"], label_facts
    desktop_bounds = page.js("""(() => {
      const canvas = document.querySelector('.world3d-canvas');
      const r = canvas.getBoundingClientRect();
      const dbg = document.querySelector('.world3d-host').__world3d;
      const h = dbg.projectCreatureHead('creature:exila_1');
      const b = dbg.projectCreatureBounds('creature:exila_1');
      const toPage = (x) => x ? { left: r.left + x.left, right: r.left + x.right,
        top: r.top + x.top, bottom: r.top + x.bottom } : null;
      return { head: toPage(h), bounds: toPage(b) };
    })()""")
    assert desktop_bounds["head"] and desktop_bounds["bounds"], desktop_bounds
    lr = label_facts["rect"]
    dh = desktop_bounds["head"]
    db = desktop_bounds["bounds"]
    gap = dh["top"] - (lr["top"] + lr["height"])
    assert 12 <= gap <= 24, (gap, lr, dh)
    assert not (lr["left"] < db["right"] and lr["left"] + lr["width"] > db["left"]
                and lr["top"] < db["bottom"] and lr["top"] + lr["height"] > db["top"]), (lr, db)
    assert not page.js("!!document.querySelector('.welcome-card')")
    assert _save_shot(page, "round10-desktop-3d-exila-close.png")
    # Magnified crop of the avatar for the visual muzzle-marking comparison
    # against landing/concierge-cat-ref-face-tail.jpg.
    point = page.js("""(() => {
      const canvas = document.querySelector('.world3d-canvas');
      const host = document.querySelector('.world3d-host');
      const p = host.__world3d.projectEntity('creature:exila_1');
      const box = canvas.getBoundingClientRect();
      return p ? {x: box.left + p.x, y: box.top + p.y} : null;
    })()""")
    assert point, "exila projection missing"
    clip = {
        "x": max(0, point["x"] - 110), "y": max(0, point["y"] - 80),
        "width": 220, "height": 170, "scale": 3,
    }
    shot = base64.b64decode(page.call("Page.captureScreenshot", {
        "format": "png", "clip": clip})["data"])
    crop_path = SCRATCH / "round10-desktop-3d-exila-face.png"
    crop_path.write_bytes(shot)
    assert crop_path.is_file() and crop_path.stat().st_size > 1000
    from PIL import Image

    img = Image.open(crop_path).convert("RGB")
    pixels = list(img.getdata())
    bright = sum(1 for r, g, b in pixels if r > 190 and g > 175 and b > 140)
    dark = sum(1 for r, g, b in pixels if r < 70 and g < 75 and b < 85)
    assert bright > 200, f"light muzzle/paws pixels missing: {bright}"
    assert dark > 200, f"dark ear/tail band pixels missing: {dark}"
    # F1: centre region carries cream/muzzle colours; the tail region shows
    # dark/light stripe alternation.
    cw, ch = img.size
    px = img.load()
    centre_bright = sum(
        1 for y in range(int(ch * 0.25), int(ch * 0.8))
        for x in range(int(cw * 0.25), int(cw * 0.75))
        if px[x, y][0] > 200 and px[x, y][1] > 180 and px[x, y][2] > 130
    )
    assert centre_bright > 1500, centre_bright
    rows_with_bands = 0
    max_transitions = 0
    for y in range(0, int(ch * 0.5)):
        prev = None
        transitions = 0
        for x in range(int(cw * 0.2), int(cw * 0.8)):
            r, g, b = px[x, y]
            lum = (r + g + b) / 3
            state = "light" if lum > 130 else ("dark" if lum < 95 else None)
            if state is None:
                continue
            if prev is not None and state != prev:
                transitions += 1
            prev = state
        if transitions >= 3:
            rows_with_bands += 1
        max_transitions = max(max_transitions, transitions)
    assert rows_with_bands >= 10, rows_with_bands
    assert max_transitions >= 4, max_transitions
    # Round 5: muzzle patch in the projected head face region, ear triangles
    # (warm orange-brown pixels) in the left/right outer head thirds, and
    # dark/light tail stripe alternation in the side tail region.
    head = page.js("""(() => {
      const canvas = document.querySelector('.world3d-canvas');
      const r = canvas.getBoundingClientRect();
      const h = document.querySelector('.world3d-host').__world3d
        .projectCreatureHead('creature:exila_1');
      return h ? { left: r.left + h.left, right: r.left + h.right,
        top: r.top + h.top, bottom: r.top + h.bottom } : null;
    })()""")
    assert head, "head projection missing"
    scale = clip["scale"]
    hx0 = (head["left"] - clip["x"]) * scale
    hx1 = (head["right"] - clip["x"]) * scale
    hy0 = (head["top"] - clip["y"]) * scale
    hy1 = (head["bottom"] - clip["y"]) * scale
    hw2 = hx1 - hx0
    hh2 = hy1 - hy0
    muzzle_bright = 0
    for y in range(int(hy0 + hh2 * 0.2), int(hy1)):
        for x in range(int(hx0 + hw2 * 0.2), int(hx0 + hw2 * 0.8)):
            if not (0 <= x < cw and 0 <= y < ch):
                continue
            r_, g_, b_ = px[x, y]
            if r_ > 215 and g_ > 185 and b_ > 135:
                muzzle_bright += 1
    assert muzzle_bright > 120, ("muzzle patch pixels", muzzle_bright, head)
    ear_left = 0
    ear_right = 0
    for y in range(int(hy0), int(hy1)):
        for x in range(int(hx0), int(hx0 + hw2 * 0.32)):
            if 0 <= x < cw and 0 <= y < ch:
                r_, g_, b_ = px[x, y]
                if r_ > g_ + 15 and g_ > b_ + 8 and r_ > 80:
                    ear_left += 1
        for x in range(int(hx0 + hw2 * 0.68), int(hx1)):
            if 0 <= x < cw and 0 <= y < ch:
                r_, g_, b_ = px[x, y]
                if r_ > g_ + 15 and g_ > b_ + 8 and r_ > 80:
                    ear_right += 1
    assert ear_left > 60, ("left ear pixels", ear_left, head)
    assert ear_right > 60, ("right ear pixels", ear_right, head)
    tail_rows = 0
    tail_max = 0
    for y in range(0, int(ch * 0.45)):
        prev = None
        transitions = 0
        for x in range(int(cw * 0.55), cw):
            r_, g_, b_ = px[x, y]
            lum = (r_ + g_ + b_) / 3
            state = "light" if lum > 130 else ("dark" if lum < 95 else None)
            if state is None:
                continue
            if prev is not None and state != prev:
                transitions += 1
            prev = state
        if transitions >= 3:
            tail_rows += 1
        tail_max = max(tail_max, transitions)
    assert tail_rows >= 10, ("tail stripe rows", tail_rows)
    assert tail_max >= 4, ("tail stripe transitions", tail_max)

    page.js(f"""(() => {{
      const base = window.__api['GET /world'].body;
      const away = {json.dumps(AWAY)};
      {DEBUG}.applySnapshot({{...base, creatures: away}},
        window.__api['GET /locations'].body,
        {{id: '1', name: 'P', location_id: 1}}, null, {{creatures: away}});
    }})()""")
    page.wait_js(f"! {VIEW}.entities.characters.some(c => c.role === 'exila')")
    page.wait_js("""!document.querySelector('[data-anchor="creature:exila_1"]')""")
    _no_script_errors(page)


def test_exila_mobile_welcome_place_and_3d(chromium):
    page = chromium(390, 844, overrides=_overrides(AT_PIER))
    _ready(page)
    _show_welcome(page)
    page.wait_js("!!document.querySelector('.welcome-exila')")
    assert _welcome_text(page) == "Эксила у причала — погладь её, она покажет ключ."
    assert _save_shot(page, "round10-mobile-welcome.png")

    _set_fixture_creatures(page, AT_HOME)
    _goto_place(page, 1)
    page.wait_js("!!document.querySelector('.place-exila')")
    assert page.js("document.querySelectorAll('.place-exila-actions button').length") == 3
    # F4: the block sits right after the stage in DOM order and is visible
    # without scrolling at 390x844; all buttons keep the 44px touch target.
    layout = page.js("""(() => {
      const grid = document.querySelector('.place-grid');
      const order = [...grid.children].map(n => n.className);
      const block = document.querySelector('.place-exila');
      const r = block.getBoundingClientRect();
      const buttons = [...block.querySelectorAll('button')].map(b =>
        b.getBoundingClientRect().height);
      return { order, top: r.top, bottom: r.bottom, vh: innerHeight,
        scrollY: window.scrollY, buttons };
    })()""")
    assert "place-stage" in layout["order"][0] and "place-exila" in layout["order"][1] \
        and "place-context" in layout["order"][2], layout
    assert layout["scrollY"] == 0
    assert layout["top"] >= 0 and layout["bottom"] <= layout["vh"], layout
    assert all(h >= 44 for h in layout["buttons"]), layout
    overflow = page.js("""Math.max(document.documentElement.scrollWidth,
        document.body.scrollWidth) - document.documentElement.clientWidth""")
    assert overflow <= 1, overflow
    assert _save_shot(page, "round10-mobile-place-exila.png")

    page.js("location.hash = '#/world';")
    page.wait_js("location.hash === '#/world'")
    page.wait_js("!!document.querySelector('.world-shell')")
    page.wait_js("!!document.querySelector('.world3d-host')")
    _ready(page)
    page.wait_js(f"{VIEW}.entities.characters.some(c => c.role === 'exila')")
    # F3 mobile: dismiss the transient welcome modal, focus the cat, zoom to
    # the near band and assert the «Эксила» label is visible, hit-testable and
    # clear of the HUD.
    page.js("""(() => {
      const dismiss = document.querySelector('.welcome-card button');
      if (dismiss) dismiss.click();
    })()""")
    assert page.js("""document.querySelector('.world3d-host').__world3d
        .focusEntity('creature:exila_1', 6)""")
    page.wait_js(f"{VIEW}.distance < 10")
    page.wait_js(f"{VIEW}.band === 'near'")
    # Test-side framing: raise the pitch slightly (right-drag vertical) so
    # the ear-anchored label has 12-20px clearance below the top HUD pill.
    page.call("Input.dispatchMouseEvent", {
        "type": "mousePressed", "x": 195, "y": 330, "button": "right",
        "buttons": 2, "clickCount": 1,
    })
    page.call("Input.dispatchMouseEvent", {
        "type": "mouseMoved", "x": 195, "y": 356, "button": "right", "buttons": 2,
    })
    page.call("Input.dispatchMouseEvent", {
        "type": "mouseReleased", "x": 195, "y": 356, "button": "right", "clickCount": 1,
    })
    # Pan the view up a little so the front paws clear the player card while
    # the ears stay below the top header pill.
    page.call("Input.dispatchMouseEvent", {
        "type": "mousePressed", "x": 300, "y": 360, "button": "left",
        "buttons": 1, "clickCount": 1,
    })
    page.call("Input.dispatchMouseEvent", {
        "type": "mouseMoved", "x": 300, "y": 304, "button": "left", "buttons": 1,
    })
    page.call("Input.dispatchMouseEvent", {
        "type": "mouseReleased", "x": 300, "y": 304, "button": "left", "clickCount": 1,
    })
    frames = page.js(f"{DEBUG}.frameCount")
    page.wait_js(f"{DEBUG}.frameCount > {frames + 2}")
    page.wait_js("""document.querySelector('[data-anchor="creature:exila_1"]')
        ?.checkVisibility()""")
    mobile_label = page.js("""(() => {
      const node = document.querySelector('[data-anchor="creature:exila_1"]');
      if (!node) return null;
      const r = node.getBoundingClientRect();
      const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
      const hit = document.elementFromPoint(cx, cy);
      const hudSel = '.m3-hero, .world3d-diag, .world-pill, .m3-toppill, '
        + '.world3d-compass, .world3d-help-btn, .world-panel, .place-context, '
        + '.place-topbar';
      const hud = [...document.querySelectorAll(hudSel)]
        .filter(n => n.checkVisibility())
        .map(n => n.getBoundingClientRect())
        .filter(b => b.width > 0 && b.height > 0);
      const overlaps = hud.some(b => r.left < b.right && r.right > b.left
        && r.top < b.bottom && r.bottom > b.top);
      return {
        visible: node.checkVisibility() && !node.hidden,
        text: node.textContent,
        hits: !!hit && (hit === node || node.contains(hit)),
        overlaps,
        rect: { left: r.left, top: r.top, right: r.right, bottom: r.bottom },
      };
    })()""")
    assert mobile_label and mobile_label["visible"], mobile_label
    assert mobile_label["text"] == "Эксила"
    assert mobile_label["hits"], mobile_label
    assert not mobile_label["overlaps"], mobile_label
    rect = mobile_label["rect"]
    assert rect["left"] >= 0 and rect["top"] >= 0, rect
    assert rect["right"] <= 390 and rect["bottom"] <= 844, rect
    # Round 5/6: the label never intersects the projected head+ears rect and
    # sits above the ears (raised anchor dy).
    head = page.js("""(() => {
      const canvas = document.querySelector('.world3d-canvas');
      const r = canvas.getBoundingClientRect();
      const h = document.querySelector('.world3d-host').__world3d
        .projectCreatureHead('creature:exila_1');
      return h ? { left: r.left + h.left, right: r.left + h.right,
        top: r.top + h.top, bottom: r.top + h.bottom } : null;
    })()""")
    assert head, "head projection missing"
    toppill_bottom = page.js("""(() => {
      const n = document.querySelector('.m3-toppill');
      return n ? n.getBoundingClientRect().bottom : null;
    })()""")
    assert toppill_bottom is not None, "toppill missing"
    assert head["top"] > toppill_bottom + 8, (head, toppill_bottom)
    intersects = (rect["left"] < head["right"] and rect["right"] > head["left"]
                  and rect["top"] < head["bottom"] and rect["bottom"] > head["top"])
    assert not intersects, (rect, head)
    assert rect["bottom"] <= head["top"] - 6, (rect, head)
    mobile_gap = head["top"] - rect["bottom"]
    assert 12 <= mobile_gap <= 24, (mobile_gap, rect, head)
    # Round 6: label must also clear the FULL rotated cat bounds incl. tail,
    # and the paws must sit above the mobile player card top.
    cat_bounds = page.js("""(() => {
      const canvas = document.querySelector('.world3d-canvas');
      const r = canvas.getBoundingClientRect();
      const b = document.querySelector('.world3d-host').__world3d
        .projectCreatureBounds('creature:exila_1');
      return b ? { left: r.left + b.left, right: r.left + b.right,
        top: r.top + b.top, bottom: r.top + b.bottom } : null;
    })()""")
    assert cat_bounds, "cat bounds missing"
    cat_height = cat_bounds["bottom"] - cat_bounds["top"]
    assert cat_height >= 70, ("mobile cat body height", cat_height, cat_bounds)
    bounds_intersect = (rect["left"] < cat_bounds["right"]
                        and rect["right"] > cat_bounds["left"]
                        and rect["top"] < cat_bounds["bottom"]
                        and rect["bottom"] > cat_bounds["top"])
    assert not bounds_intersect, (rect, cat_bounds)
    paws = page.js("""(() => {
      const canvas = document.querySelector('.world3d-canvas');
      const r = canvas.getBoundingClientRect();
      const p = document.querySelector('.world3d-host').__world3d
        .projectCreaturePaws('creature:exila_1');
      const card = document.querySelector('.m3-hero');
      return { paws: p ? { left: r.left + p.left, right: r.left + p.right,
        top: r.top + p.top, bottom: r.top + p.bottom } : null,
        cardTop: card ? card.getBoundingClientRect().top : null };
    })()""")
    assert paws["paws"] and paws["cardTop"] is not None, paws
    assert paws["paws"]["bottom"] < paws["cardTop"] - 10, paws
    assert _save_shot(page, "round10-mobile-3d-exila.png")
    # Round 6 legibility: the mobile frame shows the cat head/muzzle cream
    # pixels and light paws above the player card top.
    from PIL import Image as _Image

    mob = _Image.open(SCRATCH / "round10-mobile-3d-exila.png").convert("RGB")
    mp = mob.load()
    mw, mh = mob.size
    hx0, hx1 = max(0, int(head["left"])), min(mw, int(head["right"]))
    hy0, hy1 = max(0, int(head["top"])), min(mh, int(head["bottom"]))
    head_bright = sum(
        1 for y in range(hy0, hy1) for x in range(hx0, hx1)
        if mp[x, y][0] > 190 and mp[x, y][1] > 160 and mp[x, y][2] > 105
    )
    assert head_bright > 80, ("mobile head/muzzle pixels", head_bright, head)
    dark_specks = sum(
        1 for y in range(hy0, hy1) for x in range(hx0, hx1)
        if mp[x, y][0] < 120 and mp[x, y][1] < 105 and mp[x, y][2] < 95
        and mp[x, y][0] >= mp[x, y][1] - 10
    )
    assert dark_specks > 20, ("mobile face dark specks", dark_specks, head)
    pr = paws["paws"]
    px0, px1 = max(0, int(pr["left"])), min(mw, int(pr["right"]))
    py0, py1 = max(0, int(pr["top"])), min(mh, int(pr["bottom"]))
    # Round 10: lit cream paws read at ~(255, 251, 212); keep the threshold
    # above the warm building roof (~252, 199, 115) so only paws count.
    paw_bright = sum(
        1 for y in range(py0, py1) for x in range(px0, px1)
        if mp[x, y][0] > 230 and mp[x, y][1] > 210 and mp[x, y][2] > 170
    )
    assert paw_bright > 8, ("mobile paw pixels", paw_bright, pr)
    _no_script_errors(page)


def test_client_sends_presence_epoch_on_flag_on():
    """D5 client contract: interactExila carries presenceClient.epoch and a
    per-submission idempotency key when the flag is ON, and refuses without a
    live join; flag OFF keeps the plain legacy body."""
    app = (Path(__file__).resolve().parents[2] / "backend/app/web/app.js").read_text(
        encoding="utf-8")
    start = app.index("async function interactExila(")
    end = app.index("function placeExilaNode(", start)
    block = app[start:end]
    assert "presenceFlagOn() && !presenceAuthorityLive()" in block
    assert "body.expected_epoch = presenceClient.epoch;" in block
    assert ("body.idempotency_key = "
            "`exila-${action}-${S.character.id}-${presenceClient.epoch}-${seq}`;") in block
    assert "command: \"exila-interact\"" in block
    assert "Ключ у лап Эксилы — осмотри её" in block
    # 503 lesson fallback lives in the lens request path.
    lens = app[app.index("async function requestLensObservation("):]
    lens = lens[:lens.index("function lensBounds(")]
    assert 'error.status === 503 && frame.lesson' in lens
    assert "Осмотр сейчас недоступен — ключ у лап Эксилы, подойди ближе" in lens
    assert "Эксила у причала" not in lens
