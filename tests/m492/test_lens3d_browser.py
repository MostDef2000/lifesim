"""#491 D7 Chromium: canvas lens selection against the real 3D scene.

Feature: Lens <-> 3D scene selection
  Scenario: Clicking terrain in lens mode posts a background selection
    Given the lens is open on the 3D canvas
    When the player clicks terrain away from every marker
    Then the request carries region target, surface kind, anchor offset,
         real camera and viewport, and the crop stays in the lens card
  Scenario: The paw detail resolves to the creature
    Given Exila is present in the scene
    When the lens captures at her front paws
    Then the hit names the creature entity (paw_key part when on a paw)
         and the crop is a real non-blank PNG
  Scenario: RMB closes the lens; refusals explain themselves
    Given the lens is open
    When the player right-clicks the canvas
    Then the lens closes on pointer-up
    And a refused selection shows the explanation with its crop fragment
"""
import json
from pathlib import Path

from tests.m307.journey_harness import CATALOG, CHAR1
from tests.m441.test_thoughts_browser import _reply
from tests.m479.test_browser import (
    DEBUG,
    _click,
    _no_script_errors,
    _ready,
    _screenshot,
    chromium,
)
from tests.m481.test_world3d_4e import BASE, WORLD_FAST, _frames, _wheel_zoom

__all__ = ["chromium"]

OBS = "/visual/observations"
ISLAND = "/static/static/map/world-island.jpg"
SCRATCH = Path("/tmp/opencode/lifesim-491")


def _obs(status="ready", **changes):
    return {"observation": {
        "id": 71, "observer_character_id": "1",
        "target": {"kind": "region", "id": None}, "status": status,
        "asset": {"url": ISLAND, "mime": "image/jpeg"} if status == "ready" else None,
        "fragment_url": None, "error_code": None, "retryable": False,
        "is_current": True, "stale_reason": None, "captured_game_ts": 1500,
        "parent_observation_id": None,
        "area": {"kind": "point", "x": 5000, "y": 5000, "w": 2000, "h": 2000},
        **changes,
    }}


def _mouse(page, kind, point, button="left"):
    params = {"type": kind, "x": point[0], "y": point[1]}
    if kind != "mouseMoved":
        params.update({"button": button, "clickCount": 1})
    page.call("Input.dispatchMouseEvent", params)


def _click_at(page, point, button="left"):
    _mouse(page, "mousePressed", point, button)
    _mouse(page, "mouseReleased", point, button)


def _canvas_point(page, fx=0.3, fy=0.7):
    return page.js(f"""(() => {{
      const r = document.querySelector('.world3d-canvas').getBoundingClientRect();
      return [r.left + r.width * {fx}, r.top + r.height * {fy}];
    }})()""")


def _posts(page):
    return page.js(f"""window.__calls.filter(([m, p]) => m === 'POST' && p === {OBS!r})
      .map(([, , body]) => body)""")


def test_canvas_lens_terrain_paw_rmb_and_refusal(chromium):
    overrides = {
        **BASE,
        f"POST {OBS}": _reply(_obs()),
    }
    page = chromium(1440, 900, "", overrides=overrides)
    _ready(page)
    _frames(page, 2)
    # Place Exila at the hero location through the real snapshot path.
    _snap = [WORLD_FAST, CATALOG, CHAR1,
             {"active": [], "planned": [], "recent_terminal": []}]
    _creatures = {"creatures": [{"id": "exila_1", "kind": "exila",
                                 "name": "Эксила", "location_id": 1,
                                 "state": "roaming"}]}
    page.js(f"{DEBUG}.applySnapshot(...{json.dumps(_snap)}, "
            f"{json.dumps(_creatures)})")
    _frames(page, 3)
    page.wait_js(f"{DEBUG}.projectCreaturePaws('creature:exila_1')", timeout=30)

    # Paw capture: hit + pixels resolved in one rendered frame.
    paw_js = """(() => {
      const host = document.querySelector('.world3d-host').getBoundingClientRect();
      const b = __DEBUG__.projectCreaturePaws('creature:exila_1');
      if (!b) return null;
      // Grid-search the paw bounds: the location label may cover some
      // points (label-first hit order is the pinned pick behaviour).
      for (const fx of [0.15, 0.3, 0.5, 0.7, 0.85]) {
        for (const fy of [0.3, 0.5, 0.7]) {
          const point = {x: host.left + b.left + (b.right - b.left) * fx,
                         y: host.top + b.top + (b.bottom - b.top) * fy};
          const sel = __DEBUG__.captureLensSelection(point, point);
          if (sel?.hit?.entityId === 'creature:exila_1') {
            const canvas = document.querySelector('.world3d-canvas');
            return {
              entityId: sel.hit.entityId, part: sel.hit.surfacePart || null,
              kind: sel.hit.surfaceKind || null,
              cropLen: (sel.cropDataUrl || "").length,
              prefix: (sel.cropDataUrl || "").slice(0, 22),
              hasOffset: !!sel.anchorOffset, loc: sel.locationId,
              cropW: sel.crop.width, cropH: sel.crop.height,
              canvasW: canvas.width, canvasH: canvas.height,
            };
          }
        }
      }
      return null;
    })()"""
    paw = page.js(paw_js.replace("__DEBUG__", DEBUG))
    assert paw, "paw capture returned null"
    assert paw["entityId"] == "creature:exila_1", paw
    assert paw["prefix"] == "data:image/png;base64,", paw
    assert paw["cropLen"] > 1000, f"crop looks blank: {paw}"
    assert paw["hasOffset"] and paw["loc"] == 1, paw
    # VISUAL-8 provenance: a point crop is 20% of the backing store.
    assert abs(paw["cropW"] - paw["canvasW"] * 0.2) <= 2, paw
    assert abs(paw["cropH"] - paw["canvasH"] * 0.2) <= 2, paw

    # Terrain click flow through real pointer events in lens mode.
    _click(page, ".m3-lens-slot")
    assert page.js("document.querySelector('.m3-lens-slot').getAttribute('aria-pressed')") == "true"
    point = _canvas_point(page)
    _click_at(page, point)
    page.wait_js(f"window.__calls.some(([m, p]) => m === 'POST' && p === {OBS!r})")
    posts = _posts(page)
    assert len(posts) == 1, posts
    body = posts[0]
    assert body["target"]["kind"] == "region", body
    assert body["surface_kind"] in ("terrain", "water", "sky", "deck", "piling", "structure"), body
    assert body["parent_location_id"] is not None, body
    assert set(body["anchor_offset"]) == {"dx", "dy", "dz"}, body
    assert set(body["camera3d"]["position"]) == {"x", "y", "z"}, body
    assert body["camera3d"]["fov"] == 42, body
    assert body["viewport"]["w"] > 0 and body["viewport"]["h"] > 0, body
    assert not page.js("window.__calls.some(([m, p]) => m === 'POST' && p === '/actions')")
    page.wait_js("document.querySelector('.m3-lens-image')?.naturalWidth > 0")
    _screenshot(page, 1440, 900, "round2-lens3d-terrain.png", scratch=SCRATCH)

    # RMB on the canvas closes the lens (full gesture on pointer-up).
    _click_at(page, point, "right")
    page.wait_js("document.querySelector('.m3-lens-slot').getAttribute('aria-pressed') === 'false'")

    # Refusal: explanation + crop fragment stay in the lens card.
    # Round-3 diagnosis: the old aim point (0.3, 0.7) landed on uniform
    # open water, so the fragment was unrecognisable. Aim at the hero /
    # settlement cluster instead (zoomed in) and assert the crop is
    # non-uniform by pixel variance.
    _refusal = _reply({"detail": "OUT_OF_REACH: too far"}, 404)
    page.js(f"window.__api['POST {OBS}'] = {json.dumps(_refusal)}")
    page.js(f"{DEBUG}.focusHero()")
    _wheel_zoom(page, 32)
    _frames(page, 3)
    _variance_js = """(dataUrl) => new Promise(resolve => {
      const img = new Image();
      img.onload = () => {
        const c = document.createElement('canvas');
        c.width = 48; c.height = 48;
        const ctx = c.getContext('2d');
        ctx.drawImage(img, 0, 0, 48, 48);
        const d = ctx.getImageData(0, 0, 48, 48).data;
        const lum = [];
        let mean = 0;
        for (let i = 0; i < d.length; i += 4) {
          const l = 0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2];
          lum.push(l); mean += l;
        }
        mean /= lum.length;
        let v = 0;
        for (const l of lum) v += (l - mean) ** 2;
        resolve(Math.sqrt(v / lum.length));
      };
      img.src = dataUrl;
    })"""
    rich_js = """(async () => {
      const variance = __VARIANCE__;
      const canvas = document.querySelector('.world3d-canvas');
      const r = canvas.getBoundingClientRect();
      let best = null;
      for (const dx of [-90, -45, 0, 45, 90]) {
        for (const dy of [-60, -30, 0, 30, 60]) {
          const p = {x: r.left + r.width / 2 + dx, y: r.top + r.height / 2 + dy};
          const sel = __DEBUG__.captureLensSelection(p, p);
          if (!sel) continue;
          const sd = await variance(sel.cropDataUrl);
          if (!best || sd > best.sd) best = {point: p, sd};
        }
      }
      return best;
    })()"""
    rich = page.js(
        rich_js.replace("__DEBUG__", DEBUG).replace("__VARIANCE__", _variance_js),
        await_promise=True)
    assert rich and rich["sd"] > 5, f"no rich refusal aim point: {rich}"
    point = [rich["point"]["x"], rich["point"]["y"]]
    _click(page, ".m3-lens-slot")
    _click_at(page, point)
    page.wait_js("document.querySelector('.m3-lens-card')?.innerText.includes('вне досягаемости')")
    assert page.js("""(() => {
      const frag = document.querySelector('.m3-lens-card .m3-lens-fragment');
      return frag && (frag.style.backgroundImage || '').includes('data:image/png');
    })()""")
    # VISUAL-7/8: dimmed source fragment at the claimed crop proportion
    # (point = 20% -> 500% background), with a fresh-retry action.
    assert page.js("""(() => {
      const frag = document.querySelector('.m3-lens-card .m3-lens-fragment');
      return frag?.classList.contains('is-dimmed')
        && frag.style.backgroundSize === '500% 500%';
    })()""")
    # The dimmed fragment itself must be recognisable (non-uniform).
    frag_sd = page.js("""(async () => {
      const variance = __VARIANCE__;
      const frag = document.querySelector('.m3-lens-card .m3-lens-fragment');
      const url = (frag.style.backgroundImage || '').slice(5, -2);
      return variance(url);
    })()""".replace("__VARIANCE__", _variance_js), await_promise=True)
    assert frag_sd > 5, f"refusal fragment uniform (sd={frag_sd})"
    _screenshot(page, 1440, 900, "round3-lens3d-refusal.png", scratch=SCRATCH)
    page.js(f"window.__api['POST {OBS}'] = {json.dumps(_reply(_obs()))}")
    page.js("""[...document.querySelectorAll('.m3-lens-card button')]
      .find(b => b.textContent === 'Повторить')?.click(); true""")
    page.wait_js("document.querySelector('.m3-lens-image')?.naturalWidth > 0")
    retry_posts = _posts(page)
    assert retry_posts[-1].get("retry") in (None, False), retry_posts[-1]
    _no_script_errors(page)


def _drag_at(page, start, end, button="left"):
    _mouse(page, "mousePressed", start, button)
    page.call("Input.dispatchMouseEvent", {
        "type": "mouseMoved", "x": end[0], "y": end[1],
        "button": button, "buttons": 2 if button == "right" else 1})
    _mouse(page, "mouseReleased", end, button)


def _ready_obs_page(chromium, **extra_overrides):
    overrides = {**BASE, f"POST {OBS}": _reply(_obs()), **extra_overrides}
    page = chromium(1440, 900, "", overrides=overrides)
    _ready(page)
    _frames(page, 2)
    return page


def test_label_click_in_lens_mode_starts_selection_no_card_no_pan(chromium):
    # MAJOR-1: a label click with the lens open is a lens selection, never
    # an entity card open or a camera pan.
    page = _ready_obs_page(chromium)
    page.wait_js("document.querySelector('[data-anchor=\"location:2\"]')?.checkVisibility()")
    _click(page, ".m3-lens-slot")
    cam_before = page.js(f"{DEBUG}.getCamera()")
    label = page.js("""(() => {
      const el = document.querySelector('[data-anchor="location:2"]');
      const r = el.getBoundingClientRect();
      return [r.left + r.width / 2, r.top + r.height / 2];
    })()""")
    _click_at(page, label)
    page.wait_js(f"window.__calls.some(([m, p]) => m === 'POST' && p === {OBS!r})")
    posts = _posts(page)
    assert posts and posts[-1]["target"] == {"kind": "location", "id": "2"}, posts
    assert not page.js("document.querySelector('#poi-card')")
    assert not page.js("document.querySelector('.world3d-card')")
    cam_after = page.js(f"{DEBUG}.getCamera()")
    assert cam_before["position"] == cam_after["position"], (cam_before, cam_after)
    assert cam_before["target"] == cam_after["target"], (cam_before, cam_after)
    _no_script_errors(page)


def test_water_sky_piling_and_orbit_reprojection(chromium):
    page = _ready_obs_page(chromium)
    grid_js = """(() => {
      const canvas = document.querySelector('.world3d-canvas');
      const r = canvas.getBoundingClientRect();
      const kinds = new Set();
      let piling = null;
      for (const fx of [0.08, 0.25, 0.42, 0.58, 0.75, 0.92]) {
        for (const fy of [0.08, 0.25, 0.42, 0.58, 0.75, 0.92]) {
          const p = {x: r.left + r.width * fx, y: r.top + r.height * fy};
          const sel = __DEBUG__.captureLensSelection(p, p);
          if (sel?.hit?.surfaceKind) kinds.add(sel.hit.surfaceKind);
          if (sel?.hit?.surfaceKind === 'piling' && !piling) piling = sel.hit;
        }
      }
      return {kinds: [...kinds], piling: !!piling};
    })()"""
    found = page.js(grid_js.replace("__DEBUG__", DEBUG))
    assert "water" in found["kinds"], found
    # Piling/deck rect at the pier projection (deck run +X from anchor).
    pier_js = """(() => {
      const host = document.querySelector('.world3d-host').getBoundingClientRect();
      const anchor = __DEBUG__.projectEntity('location:7');
      if (!anchor) return null;
      for (const dx of [0, 30, 60, 90, 120]) {
        for (const dy of [0, 15, 30, 45]) {
          const p = {x: host.left + anchor.x + dx, y: host.top + anchor.y + dy};
          const sel = __DEBUG__.captureLensSelection(p, p);
          if (sel?.hit?.surfaceKind === 'piling' || sel?.hit?.surfaceKind === 'deck') {
            return sel.hit.surfaceKind;
          }
        }
      }
      return null;
    })()"""
    pier_kind = page.js(pier_js.replace("__DEBUG__", DEBUG))
    assert pier_kind in ("piling", "deck"), pier_kind

    # Orbit (RMB drag, lens closed) then select: reprojection follows the
    # new camera pose at the same screen point. Pick a capture-valid
    # screen point first (labels/HUD may cover arbitrary points).
    found_point_js = """(() => {
      const canvas = document.querySelector('.world3d-canvas');
      const r = canvas.getBoundingClientRect();
      for (const fy of [0.55, 0.45, 0.65, 0.35]) {
        for (const fx of [0.45, 0.35, 0.55, 0.25, 0.65]) {
          const p = {x: r.left + r.width * fx, y: r.top + r.height * fy};
          const sel = __DEBUG__.captureLensSelection(p, p);
          if (sel) return [p.x, p.y];
        }
      }
      return null;
    })()"""
    point = page.js(found_point_js.replace("__DEBUG__", DEBUG))
    assert point, "no capture-valid point found"
    _pt = {"x": point[0], "y": point[1]}
    before = page.js(f"""(() => {{
      const sel = {DEBUG}.captureLensSelection({json.dumps(_pt)}, {json.dumps(_pt)});
      return sel && {{point: sel.hit.point, cam: sel.camera.position}};
    }})()""")
    assert before, "pre-orbit capture failed"
    _drag_at(page, point, [point[0] + 140, point[1] + 30], "right")
    _frames(page, 2)
    after = page.js(f"""(() => {{
      const sel = {DEBUG}.captureLensSelection({json.dumps(_pt)}, {json.dumps(_pt)});
      return sel && {{point: sel.hit.point, cam: sel.camera.position}};
    }})()""")
    assert after, "post-orbit capture failed"
    import math
    moved = math.dist(before["point"], after["point"])
    cam_moved = math.dist(
        [before["cam"]["x"], before["cam"]["y"], before["cam"]["z"]],
        [after["cam"]["x"], after["cam"]["y"], after["cam"]["z"]])
    assert cam_moved > 1.0, (before, after)
    assert moved > 0.5, (before, after)

    # Sky: pitch the camera up (RMB drag up to the pitch floor) and
    # capture near the top edge — the ray leaves terrain/ocean behind.
    for _ in range(3):
        _drag_at(page, point, [point[0], point[1] - 300], "right")
        _frames(page, 2)
    sky_js = """(() => {
      const canvas = document.querySelector('.world3d-canvas');
      const r = canvas.getBoundingClientRect();
      for (const fy of [0.02, 0.06, 0.12]) {
        for (const fx of [0.3, 0.5, 0.7]) {
          const p = {x: r.left + r.width * fx, y: r.top + r.height * fy};
          const sel = __DEBUG__.captureLensSelection(p, p);
          if (sel?.hit?.surfaceKind === 'sky') return 'sky';
        }
      }
      return null;
    })()"""
    assert page.js(sky_js.replace("__DEBUG__", DEBUG)) == "sky"
    _no_script_errors(page)


def test_hero_move_during_wait_and_nested_chain(chromium):
    # Held POST + hero snapshot change mid-wait: the late result still
    # renders in the lens; no gameplay writes. Then a 3-level nested
    # chain on the lens image with Back preserving the source rect.
    # Stub images are used for the chain; a real-FLUX walkthrough is a
    # manual step (noted in result.json).
    page = _ready_obs_page(chromium)
    _click(page, ".m3-lens-slot")
    held = _reply(_obs(), hold=True)
    page.js(f"window.__api['POST {OBS}'] = {json.dumps(held)}")
    point = _canvas_point(page)
    _click_at(page, point)
    page.wait_js(f"!!window.__held['POST {OBS}']")
    moved_char = {**CHAR1, "location_id": 2}
    _snap = [WORLD_FAST, CATALOG, moved_char,
             {"active": [], "planned": [], "recent_terminal": []}]
    page.js(f"{DEBUG}.applySnapshot(...{json.dumps(_snap)})")
    _frames(page, 2)
    page.js(f"window.__held['POST {OBS}']()")
    page.wait_js("document.querySelector('.m3-lens-image')?.naturalWidth > 0")
    assert not page.js("window.__calls.some(([m, p]) => m === 'POST' && p === '/actions')")

    def _child(obs_id):
        page.js(f"window.__api['POST {OBS}'] = "
                f"{json.dumps(_reply(_obs(id=obs_id)))}")
        img = page.js("""(() => {
          const r = document.querySelector('.m3-lens-image').getBoundingClientRect();
          return [[r.left + r.width * 0.3, r.top + r.height * 0.3],
                  [r.left + r.width * 0.6, r.top + r.height * 0.6]];
        })()""")
        _drag_at(page, img[0], img[1])
        page.wait_js("document.querySelector('.m3-lens-image')?.naturalWidth > 0")

    _child(72)
    assert page.js("!!document.querySelector('.m3-lens-source .m3-lens-rect')?.checkVisibility()")
    _child(73)
    posts = _posts(page)
    assert [p.get("parent_observation_id") for p in posts[-2:]] == [71, 72], posts
    page.js("""[...document.querySelectorAll('.m3-lens-card button')]
      .find(b => b.textContent === 'Назад')?.click(); true""")
    page.wait_js("document.querySelectorAll('.m3-lens-crumb li').length === 2")
    assert page.js("!!document.querySelector('.m3-lens-image')?.checkVisibility()")
    _screenshot(page, 1440, 900, "round2-lens3d-nested.png", scratch=SCRATCH)
    _no_script_errors(page)


def test_album_lazy_back_timestamp_and_reclick(chromium):
    # MAJOR-3 album: GET-only open with timestamp, re-click mutates
    # nothing, Back fetches the parent by id (GET only).
    child = {"id": 72, "observer_character_id": "1",
             "target": {"kind": "location", "id": "1"}, "status": "ready",
             "asset": {"url": ISLAND, "mime": "image/jpeg"},
             "fragment_url": None, "error_code": None, "retryable": False,
             "is_current": True, "stale_reason": None, "captured_game_ts": 1500,
             "parent_observation_id": 71,
             "area": {"kind": "rect", "x": 2000, "y": 2000, "w": 3000, "h": 3000}}
    parent = {**child, "id": 71, "parent_observation_id": None,
              "captured_game_ts": 1400,
              "area": {"kind": "point", "x": 5000, "y": 5000, "w": 2000, "h": 2000}}
    overrides = {
        "GET /characters/1/diary?limit=30": _reply({"items": [], "next_cursor": None}),
        "GET /characters/1/observations?limit=30": _reply(
            {"items": [child, parent], "next_cursor": None}),
        "GET /visual/observations/71": _reply({"observation": parent}),
        "GET /characters/1/desire": _reply({"desire": None}),
        "GET /messages": _reply({"messages": [], "unread_count": 0}),
        "GET /messages/sent": _reply([]),
    }
    page = _ready_obs_page(chromium, **overrides)
    page.js("document.querySelector('.diary-book')?.click(); true")
    try:
        page.wait_js("document.body.innerText.includes('Бумажный дневник')",
                     timeout=30)
    except AssertionError:
        state = page.js("""({hash: location.hash,
          text: document.body.innerText.slice(0, 300)})""")
        raise AssertionError(f"diary shell missing: {state}") from None
    page.js("""[...document.querySelectorAll('.diary-shell button')]
      .find(b => b.textContent.includes('Снимки'))?.click(); true""")
    try:
        page.wait_js("document.querySelectorAll('.diary-snap').length === 2",
                     timeout=15)
    except AssertionError:
        state = page.js("""({calls: window.__calls.filter(([m, p]) =>
            p.includes('observations') || p.includes('diary')),
          text: document.querySelector('.diary-body')?.innerText?.slice(0, 300)})""")
        raise AssertionError(f"snapshots missing: {state}") from None
    posts_before = page.js(
        f"window.__calls.filter(([m, p]) => m === 'POST' && p === {OBS!r}).length")
    page.js("document.querySelector('.diary-snap')?.click(); true")
    page.wait_js("document.querySelector('.m3-lens-card')?.checkVisibility()")
    page.wait_js("document.querySelector('.m3-lens-image')?.naturalWidth > 0")
    card_text = page.js("document.querySelector('.m3-lens-card').innerText")
    assert "Снимок ·" in card_text, card_text  # timestamped label
    assert page.js(
        f"window.__calls.filter(([m, p]) => m === 'POST' && p === {OBS!r}).length") == posts_before
    # Back: GET parent only, no POST.
    page.js("""[...document.querySelectorAll('.m3-lens-card button')]
      .find(b => b.textContent === 'Назад')?.click(); true""")
    page.wait_js(f"window.__calls.some(([m, p]) => m === 'GET' && p === {OBS!r} + '/71')")
    assert page.js(
        f"window.__calls.filter(([m, p]) => m === 'POST' && p === {OBS!r}).length") == posts_before
    assert not page.js("window.__calls.some(([m, p]) => m === 'POST' && p === '/actions')")
    # Re-click the old photo: still GET-only, no world mutation.
    page.js("document.querySelector('.m3-lens-slot')?.click(); true")
    page.js("document.querySelector('.diary-snap')?.click(); true")
    page.wait_js("document.querySelector('.m3-lens-image')?.naturalWidth > 0")
    assert page.js(
        f"window.__calls.filter(([m, p]) => m === 'POST' && p === {OBS!r}).length") == posts_before
    _screenshot(page, 1440, 900, "round2-lens3d-album.png", scratch=SCRATCH)
    _no_script_errors(page)
