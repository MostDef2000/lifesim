"""R5 (#503) scene lifecycle isolation.

Real production assets booted through the m479 Chromium harness:

  - runtime contract: setSnapshot/pick/getCamera/resize/suspend/resume/dispose
  - 20 suspend/resume cycles: identical runtime + canvas, pose/selection kept,
    0 pending scene RAF while suspended and exactly 1 after resume, stable
    listener/observer counts (instrumented before mount)
  - return-summary blocking panel really suspends/resumes the scene
  - HUD click and interrupted pointer gesture produce zero world writes
  - mouse-only quote -> fix -> confirm produces exactly one MOVE; RMB/Escape
    cancel produce none
  - hidden during hover/motion: no duplicate commands, no hidden wall-time
    extrapolation jump, genuine snapshot progress still accepted
  - dispose twice / during async init / while suspended: no canvas, no RAF,
    listeners released, stale callbacks no-op, renderer counters settle
  - backend loss mid-session falls back to the DOM map without a remount loop
  - diagnostics 20 s frame-time smoke (SwiftShader comparative only)
"""

import json
import math
import time
from pathlib import Path

import pytest

from tests.m441.test_return_vm import receipt
from tests.m479.test_browser import (
    DEBUG,
    STORE,
    _click,
    _no_script_errors,
    _pointer,
    _ready,
    chromium,
)
from tests.m480.test_browser import EVENTS
from tests.m481.test_world3d_4e import (
    ACTIONS,
    ANCHOR2,
    BASE,
    QUOTES,
    ROUTE,
    VIEW,
    WORLD_FAST,
    _anchor_center,
    _dispatch_pointer_hover,
    _hover_quoted,
    _install_active_move,
)

__all__ = ["chromium"]

OUT = Path("/tmp/opencode/lifesim-r5")
FRAME = f"{DEBUG}.getInteractionFrame"
CAMERA = f"{DEBUG}.getCamera()"
PICK = f"{DEBUG}.pick"

INSTRUMENT = r"""
(() => {
  const r5 = {
    adds: {},
    signalListeners: 0,
    observers: 0,
    observes: 0,
    disconnects: 0,
    pending: new Set(),
    rafRequests: 0,
    rafCancels: 0,
    diagAdds: 0,
  };
  window.__r5 = r5;
  const origAdd = EventTarget.prototype.addEventListener;
  EventTarget.prototype.addEventListener = function(type, fn, opts) {
    r5.adds[type] = (r5.adds[type] || 0) + 1;
    const signal = opts && typeof opts === "object" ? opts.signal : null;
    if (signal) {
      r5.signalListeners += 1;
      origAdd.call(signal, "abort", () => { r5.signalListeners -= 1; }, { once: true });
    }
    return origAdd.apply(this, arguments);
  };
  const OrigRO = window.ResizeObserver;
  if (OrigRO) {
    window.ResizeObserver = class extends OrigRO {
      constructor(cb) { super(cb); r5.observers += 1; }
      observe(...args) { r5.observes += 1; return super.observe(...args); }
      disconnect() { r5.disconnects += 1; return super.disconnect(); }
    };
  }
  const oRaf = window.requestAnimationFrame.bind(window);
  const oCancel = window.cancelAnimationFrame.bind(window);
  // The page runs three RAF owners: the scene loop (world3d/runtime.js), the
  // vendor renderer's internal node-frame loop and the DOM HUD FPS sampler.
  // r5.raf() counts ONLY the scene's own loop (caller identity by URL).
  const scenePending = new Set();
  window.requestAnimationFrame = (cb) => {
    r5.rafRequests += 1;
    const scene = /world3d\/runtime\.js/.test(new Error().stack || "");
    let id;
    id = oRaf((ts) => { r5.pending.delete(id); scenePending.delete(id); cb(ts); });
    r5.pending.add(id);
    if (scene) scenePending.add(id);
    return id;
  };
  window.cancelAnimationFrame = (id) => {
    r5.rafCancels += 1;
    r5.pending.delete(id);
    scenePending.delete(id);
    return oCancel(id);
  };
  r5.raf = () => scenePending.size;
  r5.allRaf = () => r5.pending.size;
  r5.snapshot = () => ({
    adds: { ...r5.adds },
    signalListeners: r5.signalListeners,
    observers: r5.observers,
    observes: r5.observes,
    disconnects: r5.disconnects,
    diagAdds: r5.diagAdds,
  });
  document.addEventListener("DOMContentLoaded", () => {
    const mo = new MutationObserver((mutations) => {
      for (const mutation of mutations) {
        for (const node of mutation.addedNodes) {
          if (!node || node.nodeType !== 1) continue;
          if (node.classList?.contains("world3d-diag")
              || node.querySelector?.(".world3d-diag")) r5.diagAdds += 1;
        }
      }
    });
    mo.observe(document.documentElement, { childList: true, subtree: true });
  });
})();
"""


# Shortens only the 5 s world poll so the panel-driven cycles can flip the
# presence flag through the real poll -> presenceReconcile -> join -> panel.
POLL_FAST = r"""
(() => {
  const orig = window.setInterval.bind(window);
  window.setInterval = (fn, ms, ...args) => orig(fn, ms === 5000 ? 120 : ms, ...args);
})();
"""

# Disposes the runtime the instant its handle exists (during async init).
DISPOSE_ON_MOUNT = r"""
(() => {
  const timer = setInterval(() => {
    const handle = document.querySelector('.world3d-host')?.__world3d;
    if (!handle) return;
    clearInterval(timer);
    window.__disposeInit = { disposed: false };
    window.__disposeInitHandle = handle;
    try {
      handle.dispose();
      window.__disposeInit.disposed = true;
    } catch (error) {
      window.__disposeInit.error = String(error);
    }
  }, 0);
})();
"""


def _instrument(page, wait=True, extra=()):
    page.call("Page.addScriptToEvaluateOnNewDocument", {"source": INSTRUMENT})
    for source in extra:
        page.call("Page.addScriptToEvaluateOnNewDocument", {"source": source})
    page.call("Page.reload", {"ignoreCache": True})
    if wait:
        _ready(page)


def _frames(page, count=3):
    target = page.js(f"{DEBUG}.frameCount") + count
    page.wait_js(f"{DEBUG}.frameCount >= {target}")


def _free_canvas_point(page):
    return page.js("""(() => {
      const canvas = document.querySelector('.world3d-canvas');
      if (!canvas) return null;
      const r = canvas.getBoundingClientRect();
      for (let y = r.top + 40; y < r.bottom - 40; y += 40) {
        for (let x = r.left + 40; x < r.right - 40; x += 40) {
          if (document.elementFromPoint(x, y) === canvas) return [x, y];
        }
      }
      return null;
    })()""")


def _writes(page):
    return page.js("""window.__calls.filter(([method, path]) =>
      method === 'POST' && (path === '/actions' || path.startsWith('/travel/')))""")


def _canvas_point(page):
    return page.js(f"""(() => {{
      const canvas = document.querySelector('.world3d-canvas');
      const el = document.querySelector({ANCHOR2!r});
      if (!el || el.hidden || !el.checkVisibility()) return null;
      const r = el.getBoundingClientRect();
      return [r.left + r.width / 2, r.top + r.height / 2];
    }})()""")


def _screenshot(page, name):
    import base64
    OUT.mkdir(parents=True, exist_ok=True)
    data = base64.b64decode(page.call("Page.captureScreenshot", {"format": "png"})["data"])
    (OUT / f"{name}.png").write_bytes(data)


def test_contract_set_snapshot_pick_camera_resize(chromium):
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")

    # getInteractionFrame v1 shape unchanged.
    frame = page.js(f"{FRAME}()")
    assert frame["version"] == 1
    assert set(frame["camera"]) == {
        "position", "target", "yaw", "pitch", "distance", "projectionMatrix",
    }

    # getCamera contract + version stable across frames without pose change.
    cam = page.js(CAMERA)
    assert set(cam) == {
        "position", "target", "yaw", "pitch", "distance", "effectiveDistance",
        "zoom", "projectionMatrix", "version",
    }
    assert set(cam["zoom"]) == {"distance", "effectiveDistance", "atLimit"}
    assert len(cam["projectionMatrix"]) == 16
    assert all(map(math.isfinite, cam["projectionMatrix"]))
    version = cam["version"]
    _frames(page, 4)
    assert page.js(CAMERA)["version"] == version, "camera version must not move per frame"

    # Rotate (RMB drag) changes pose -> version; zoom changes version.
    _pointer(page, "mousePressed", 980, 380, button="right", buttons=2, clickCount=1)
    _pointer(page, "mouseMoved", 1020, 400, button="right", buttons=2)
    _pointer(page, "mouseReleased", 1020, 400, button="right", clickCount=1)
    rotated = page.js(CAMERA)
    assert rotated["version"] != version and rotated["yaw"] != cam["yaw"]
    page.js("""(() => {
      const c = document.querySelector('.world3d-canvas');
      const r = c.getBoundingClientRect();
      c.dispatchEvent(new WheelEvent('wheel', { deltaY: -120,
        clientX: r.left + r.width / 2, clientY: r.top + r.height / 2,
        bubbles: true, cancelable: true }));
    })()""")
    _frames(page, 1)
    zoomed = page.js(CAMERA)
    assert zoomed["version"] != rotated["version"]
    assert zoomed["distance"] < rotated["distance"]

    # Explicit numeric resize (host pixels) changes projection -> version.
    host = page.js("""(() => {
      const h = document.querySelector('.world3d-host');
      return { w: h.clientWidth, h: h.clientHeight };
    })()""")
    assert page.js(f"{DEBUG}.resize(800, 600)") is True
    assert page.js(f"{DEBUG}.resize(800, 600)") is True
    resized = page.js(CAMERA)
    assert resized["version"] != zoomed["version"]
    assert page.js(f"{DEBUG}.resize(NaN, 10)") is False
    assert page.js(f"{DEBUG}.resize(0, 0)") is False
    assert page.js(f"{DEBUG}.resize({host['w']}, {host['h']})") is True
    _frames(page, 2)

    # pick at the visible location anchor: canonical id, copied world point.
    point = _anchor_center(page, ANCHOR2)
    pick = page.js(f"{PICK}({point[0]}, {point[1]})")
    assert set(pick) == {
        "objectId", "entityId", "kind", "point", "depth", "camera",
        "worldVersion", "frameRevision", "clientPoint", "viewportBounds",
    }
    assert pick["entityId"] == "location:2"
    assert pick["kind"] == "location"
    assert str(pick["objectId"]) == "2"
    assert len(pick["point"]) == 3 and all(map(math.isfinite, pick["point"]))
    assert math.isfinite(pick["depth"]) and pick["depth"] > 0
    assert pick["clientPoint"] == {"x": point[0], "y": point[1]}
    assert set(pick["camera"]) == set(cam)
    assert pick["viewportBounds"]["width"] == page.js("""(() =>
      document.querySelector('.world3d-canvas').getBoundingClientRect().width)()""")
    # Copied point: mutating the returned array never leaks into the next pick.
    page.js(f"""(() => {{ const p = {PICK}({point[0]}, {point[1]}); p.point[0] = 9999;
      p.viewportBounds.width = -1; }})()""")
    fresh = page.js(f"{PICK}({point[0]}, {point[1]})")
    assert fresh["point"][0] != 9999 and fresh["viewportBounds"]["width"] > 0

    # Sample both synchronous operations in one JS turn so background world
    # polls and pending object fetches cannot contribute to their deltas.
    version0, after_set, after_apply = page.js(f"""(() => {{
      const runtime = {DEBUG};
      const snapshot = {{
        world: window.__api['GET /world'].body,
        locations: window.__api['GET /locations'].body,
        self: window.__api['GET /characters/1'].body,
      }};
      const version = () => runtime.pick({point[0]}, {point[1]}).worldVersion;
      const before = version();
      runtime.setSnapshot(snapshot);
      const afterSet = version();
      runtime.applySnapshot(snapshot.world, snapshot.locations, snapshot.self, null);
      return [before, afterSet, version()];
    }})()""")
    assert after_set == version0 + 1
    assert after_apply == version0 + 2
    _frames(page, 1)

    # Null cases: nonfinite, outside viewport, HUD-intercepted, suspended,
    # missing target.
    assert page.js(f"{PICK}(NaN, 10)") is None
    assert page.js(f"{PICK}(10, Infinity)") is None
    assert page.js(f"{PICK}(-50, -50)") is None
    assert page.js(f"{PICK}(100000, 100000)") is None
    hud = page.js("""(() => {
      const el = document.querySelector('.world3d-diag');
      if (!el || !el.checkVisibility()) return null;
      const r = el.getBoundingClientRect();
      return [r.left + r.width / 2, r.top + r.height / 2];
    })()""")
    assert hud, "diagnostics HUD must be visible"
    assert page.js(f"{PICK}({hud[0]}, {hud[1]})") is None, "HUD point must be intercepted"
    assert page.js(f"{DEBUG}.suspend()") is True
    assert page.js(f"{PICK}({point[0]}, {point[1]})") is None
    assert page.js(f"{DEBUG}.suspend()") is False, "suspend is idempotent"
    assert page.js(f"{DEBUG}.resume()") is True
    assert page.js(f"{DEBUG}.resume()") is False, "resume is idempotent"
    _frames(page, 1)
    assert page.js(f"{PICK}({point[0]}, {point[1]})") is not None
    missing = page.js(f"""(() => {{
      const canvas = document.querySelector('.world3d-canvas');
      const r = canvas.getBoundingClientRect();
      for (let y = r.top + 6; y < r.bottom - 6; y += 24) {{
        for (let x = r.left + 6; x < r.right - 6; x += 24) {{
          if (document.elementFromPoint(x, y) !== canvas) continue;
          if ({DEBUG}.pick(x, y) === null) return [x, y];
        }}
      }}
      return null;
    }})()""")
    assert missing, "an empty canvas point with no target must pick null"
    _no_script_errors(page)


def test_twenty_cycle_suspend_resume_keeps_scene(chromium):
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _instrument(page)
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")
    _frames(page, 2)

    page.js(f"""(() => {{
      window.__handle = {DEBUG};
      window.__canvas = document.querySelector('.world3d-canvas');
    }})()""")
    point = _anchor_center(page, ANCHOR2)
    _click(page, ANCHOR2)
    page.wait_js(f"{VIEW}.selection === 'location:2'")
    assert page.js(f"{PICK}({point[0]}, {point[1]})") is not None
    baseline = page.js("window.__r5.snapshot()")

    for cycle in range(20):
        # Rotate/tilt (RMB drag) and zoom (small alternating wheel, kept clear
        # of the near-limit lens bridge so no app lens controller wakes up).
        page.js(f"""(() => {{
          const c = document.querySelector('.world3d-canvas');
          const r = c.getBoundingClientRect();
          const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
          c.dispatchEvent(new WheelEvent('wheel', {{
            deltaY: {(-40 if cycle % 2 == 0 else 40)},
            clientX: cx, clientY: cy, bubbles: true, cancelable: true }}));
          const fire = (type, x, y, button, buttons) => c.dispatchEvent(
            new PointerEvent(type, {{ pointerId: 77, pointerType: 'mouse',
              isPrimary: true, button, buttons, clientX: x, clientY: y,
              bubbles: true, cancelable: true }}));
          fire('pointerdown', cx, cy, 2, 2);
          fire('pointermove', cx + 10, cy + 5, 2, 2);
          fire('pointerup', cx + 10, cy + 5, 2, 0);
        }})()""")
        _frames(page, 1)
        pose = page.js(CAMERA)
        assert page.js(f"{DEBUG}.suspend()") is True
        frozen = page.js(f"{DEBUG}.frameCount")
        assert page.js("window.__r5.raf()") == 0, "0 pending scene RAF while suspended"
        assert page.js(f"{PICK}({point[0]}, {point[1]})") is None
        page.js("new Promise(r => setTimeout(r, 120))", await_promise=True)
        assert page.js(f"{DEBUG}.frameCount") == frozen, "no frames while suspended"
        assert page.js(f"{DEBUG}.getCamera()")["version"] == pose["version"]
        assert page.js(f"{DEBUG}.resume()") is True
        assert page.js("window.__r5.raf()") == 1, "exactly 1 scene RAF after resume"
        page.wait_js(f"{DEBUG}.frameCount > {frozen}")
        after = page.js(CAMERA)
        assert after["yaw"] == pose["yaw"] and after["pitch"] == pose["pitch"]
        assert after["distance"] == pytest.approx(pose["distance"], abs=1e-9)
        assert after["target"] == pose["target"]
        assert page.js(f"{VIEW}.selection") == "location:2"
        assert page.js("!!document.querySelector('#poi-card')")
        assert page.js(f"{DEBUG} === window.__handle")
        assert page.js("document.querySelector('.world3d-canvas') === window.__canvas")

    settled = page.js("window.__r5.snapshot()")
    changed = {
        key: (baseline["adds"].get(key), settled["adds"].get(key))
        for key in set(baseline["adds"]) | set(settled["adds"])
        if baseline["adds"].get(key) != settled["adds"].get(key)
    }
    assert settled == baseline, ("listener/observer counts drifted", changed, baseline, settled)
    assert page.js("window.__r5.raf()") == 1
    assert page.js("window.__r5.signalListeners") > 0
    _no_script_errors(page)


def _panel_overrides():
    summary_fixture = {
        "state": "empty", "boundary": "acknowledged_snapshot",
        "through": 0, "next": 0, "has_more": False, "game_timestamp": 1500,
        "hero": {"alive": True, "location": None},
        "tasks": {"active": [], "planned": [], "completed": []}, "events": [],
    }
    return {
        **BASE,
        "GET /world": {
            "body": {**WORLD_FAST, "presence_authority_enabled": True}, "status": 200,
        },
        "POST /presence/join": {"body": receipt("returned"), "status": 200},
        "POST /presence/heartbeat": {"body": {"authority_epoch": 7}, "status": 200},
        "GET /characters/1/wishes?authority_epoch=7": {
            "body": {"game_timestamp": 1500, "offers": []}, "status": 200,
        },
        "GET /characters/1/return-summary": {"body": summary_fixture, "status": 200},
    }


def _open_panel_via_poll(page, timeout=10):
    """Open the real return-summary panel through the app's own poll ->
    presenceReconcile -> join receipt -> returnCapture -> returnRender path."""
    page.js("window.__api['GET /world'].body.presence_authority_enabled = false")
    page.wait_js("!document.getElementById('presence-status')", timeout=timeout)
    page.js("window.__api['GET /world'].body.presence_authority_enabled = true")
    # The flag-OFF poll renders the legacy off-mode summary (exempt); the
    # authoritative presence-join panel is the one carrying the join receipt.
    page.wait_js("""!!document.getElementById('presence-status')
      && (document.getElementById('return-summary')?.textContent || '')
        .includes('произошли события')""", timeout=timeout)


def _scene_state(page):
    return page.js("""(() => {
      const canvas = document.querySelector('.world3d-canvas');
      const host = document.querySelector('.world3d-host');
      const handle = host && host.__world3d;
      const backend = handle && handle.backend;
      return {
        canvasClass: canvas ? canvas.className : null,
        canvasVisible: !!(canvas && canvas.checkVisibility()),
        canvasCount: document.querySelectorAll('.world3d-canvas').length,
        canvasSize: canvas ? [canvas.width, canvas.height] : null,
        handle: !!handle,
        backend: backend ? (backend.isWebGPUBackend === true ? 'webgpu'
          : backend.isWebGLBackend === true ? 'webgl'
            : backend.constructor?.name || 'other') : null,
        backendLabel: handle ? handle.backendLabel : null,
        handleId: !!handle && window.__handle === handle,
        sameCanvas: !!canvas && window.__canvas === canvas,
        mapCardVisible: !!document.querySelector('.map-card')?.checkVisibility(),
        frameCount: handle ? handle.frameCount : null,
      };
    })()""")


def _prepare_live_scene(page):
    """Close the boot panel, wait for a rendered 3D scene, select an entity."""
    page.wait_js("!!document.getElementById('return-summary')", timeout=20)
    page.wait_js(f"!!{DEBUG}", timeout=20)
    page.js("document.querySelector('#return-summary .return-close').click()")
    page.wait_js("!document.getElementById('return-summary')")
    _ready(page)
    _frames(page, 3)
    page.js(f"""(() => {{
      window.__handle = {DEBUG};
      window.__canvas = document.querySelector('.world3d-canvas');
    }})()""")
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")
    _click(page, ANCHOR2)
    page.wait_js(f"{VIEW}.selection === 'location:2'")
    _frames(page, 2)


@pytest.mark.parametrize("width,height,name", [
    (1440, 900, "desktop"),
    (390, 844, "mobile"),
])
def test_panel_live_suspended_resumed_triplet(chromium, width, height, name):
    """Same-session renderer proof: (a) live 3D scene, (b) blocking panel open
    with the SAME canvas still mounted and the scene suspended, (c) panel
    closed with the SAME canvas resumed."""
    page = chromium(width, height, overrides=_panel_overrides(), events=EVENTS)
    page.wait_js(f"!!{DEBUG}", timeout=20)
    _instrument(page, wait=False, extra=(POLL_FAST,))
    _prepare_live_scene(page)
    live = _scene_state(page)
    assert live["handle"] and live["handleId"], live
    assert live["canvasVisible"] and live["canvasCount"] == 1, live
    assert live["canvasClass"] == "world3d-canvas", live
    assert live["backend"] in ("webgl", "webgpu"), live
    assert not live["mapCardVisible"], "3D mode hides the DOM map while live"
    live_pose = page.js(CAMERA)
    _screenshot(page, f"round2-{name}-live-3d")

    _open_panel_via_poll(page)
    opened = _scene_state(page)
    assert opened["handleId"] and opened["sameCanvas"], opened
    assert opened["canvasVisible"] and opened["canvasCount"] == 1, opened
    assert opened["canvasClass"] == live["canvasClass"], opened
    assert opened["backend"] == live["backend"], (live, opened)
    assert not opened["mapCardVisible"], opened
    assert page.js("window.__r5.raf()") == 0, "panel open: scene RAF cancelled"
    frozen = opened["frameCount"]
    assert page.js(f"{DEBUG}.pick(10, 10)") is None
    assert page.js(f"{VIEW}.selection") == "location:2"
    assert page.js(CAMERA)["version"] == live_pose["version"]
    page.js("new Promise(r => setTimeout(r, 250))", await_promise=True)
    assert page.js(f"{DEBUG}.frameCount") == frozen, "panel open: frames frozen"
    _screenshot(page, f"round2-{name}-panel-suspended")

    page.js("document.querySelector('#return-summary .return-close').click()")
    page.wait_js("!document.getElementById('return-summary')")
    assert page.js("window.__r5.raf()") == 1, "panel closed: exactly one scene RAF"
    page.wait_js(f"{DEBUG}.frameCount > {frozen}", timeout=10)
    _frames(page, 2)
    resumed = _scene_state(page)
    assert resumed["handleId"] and resumed["sameCanvas"], resumed
    assert resumed["canvasVisible"] and resumed["canvasCount"] == 1, resumed
    assert resumed["canvasClass"] == live["canvasClass"], resumed
    assert resumed["backend"] == live["backend"], (live, resumed)
    assert not resumed["mapCardVisible"], resumed
    after_pose = page.js(CAMERA)
    assert after_pose["yaw"] == live_pose["yaw"] and after_pose["pitch"] == live_pose["pitch"]
    assert after_pose["target"] == live_pose["target"]
    assert after_pose["distance"] == pytest.approx(live_pose["distance"], abs=1e-9)
    assert page.js(f"{VIEW}.selection") == "location:2"
    _screenshot(page, f"round2-{name}-scene-after-resume")
    _no_script_errors(page)


def test_panel_driven_twenty_cycles(chromium):
    """20 panel open/close cycles through the ACTUAL return-summary UI path
    (poll -> join receipt -> returnRender / close button -> returnClose),
    exercising setWorld3dBlockingCause + syncWorld3dBlocking each cycle."""
    page = chromium(1440, 900, overrides=_panel_overrides(), events=EVENTS)
    page.wait_js(f"!!{DEBUG}", timeout=20)
    _instrument(page, wait=False, extra=(POLL_FAST,))
    _prepare_live_scene(page)
    # Let the fast poll reach steady state before counting listeners.
    page.js("new Promise(r => setTimeout(r, 500))", await_promise=True)
    baseline = page.js("window.__r5.snapshot()")
    initial_pose = page.js(CAMERA)
    point = _anchor_center(page, ANCHOR2)
    assert page.js(f"{PICK}({point[0]}, {point[1]})") is not None

    for cycle in range(20):
        _open_panel_via_poll(page)
        assert page.js("window.__r5.raf()") == 0, f"cycle {cycle}: panel must suspend"
        frozen = page.js(f"{DEBUG}.frameCount")
        page.js("new Promise(r => setTimeout(r, 150))", await_promise=True)
        assert page.js(f"{DEBUG}.frameCount") == frozen, f"cycle {cycle}: frames frozen"
        assert page.js(f"{PICK}({point[0]}, {point[1]})") is None
        state = _scene_state(page)
        assert state["handleId"] and state["sameCanvas"], state
        assert state["canvasVisible"] and state["canvasCount"] == 1, state
        assert state["backend"] == "webgl" or state["backend"] == "webgpu", state
        pose = page.js(CAMERA)
        assert pose["yaw"] == initial_pose["yaw"] and pose["pitch"] == initial_pose["pitch"]
        assert pose["target"] == initial_pose["target"]
        assert pose["distance"] == pytest.approx(initial_pose["distance"], abs=1e-9)
        assert page.js(f"{VIEW}.selection") == "location:2"

        page.js("document.querySelector('#return-summary .return-close').click()")
        page.wait_js("!document.getElementById('return-summary')")
        assert page.js("window.__r5.raf()") == 1, f"cycle {cycle}: exactly 1 scene RAF"
        page.wait_js(f"{DEBUG}.frameCount > {frozen}", timeout=10)
        after = _scene_state(page)
        assert after["handleId"] and after["sameCanvas"], after
        assert after["canvasVisible"] and after["canvasCount"] == 1, after
        assert after["backend"] == state["backend"], after
        resumed_pose = page.js(CAMERA)
        assert resumed_pose["yaw"] == initial_pose["yaw"]
        assert resumed_pose["pitch"] == initial_pose["pitch"]
        assert resumed_pose["target"] == initial_pose["target"]
        assert resumed_pose["distance"] == pytest.approx(initial_pose["distance"], abs=1e-9)
        assert page.js(f"{VIEW}.selection") == "location:2"

    settled = page.js("window.__r5.snapshot()")
    changed = {
        key: (baseline["adds"].get(key), settled["adds"].get(key))
        for key in set(baseline["adds"]) | set(settled["adds"])
        if baseline["adds"].get(key) != settled["adds"].get(key)
    }
    assert settled == baseline, ("listener/observer counts drifted", changed, baseline, settled)
    _no_script_errors(page)


def test_hud_and_interrupted_gesture_are_isolated(chromium):
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")
    _frames(page, 2)
    camera = page.js(CAMERA)

    # HUD click (diagnostics panel + help toggle): zero world writes, no pan.
    diag = page.js("""(() => {
      const el = document.querySelector('.world3d-diag');
      const r = el.getBoundingClientRect();
      return [r.left + r.width / 2, r.top + r.height / 2];
    })()""")
    _pointer(page, "mousePressed", diag[0], diag[1], button="left", buttons=1, clickCount=1)
    _pointer(page, "mouseReleased", diag[0], diag[1], button="left", clickCount=1)
    _click(page, ".world3d-help-btn")
    page.press("Escape", "Escape", 27)
    page.js("new Promise(r => setTimeout(r, 300))", await_promise=True)
    assert _writes(page) == []
    after_hud = page.js(CAMERA)
    assert after_hud["target"] == camera["target"]
    assert after_hud["yaw"] == camera["yaw"] and after_hud["distance"] == camera["distance"]

    # Interrupted pointer gesture: pointerdown on canvas, the scene suspends
    # mid-gesture (blocking-panel path), pointerup arrives while suspended.
    free = _free_canvas_point(page)
    assert free, "free canvas point required"
    before = page.js(VIEW)
    page.js(f"""(() => {{
      const c = document.querySelector('.world3d-canvas');
      c.dispatchEvent(new PointerEvent('pointerdown', {{ pointerId: 7,
        pointerType: 'mouse', isPrimary: true, button: 0, buttons: 1,
        clientX: {free[0]}, clientY: {free[1]}, bubbles: true, cancelable: true }}));
    }})()""")
    assert page.js(f"{DEBUG}.suspend()") is True
    assert page.js(f"{FRAME}().pointers") == 0, "gesture state released on suspend"
    page.js(f"""(() => {{
      const c = document.querySelector('.world3d-canvas');
      c.dispatchEvent(new PointerEvent('pointermove', {{ pointerId: 7,
        pointerType: 'mouse', isPrimary: true, buttons: 1,
        clientX: {free[0] + 120}, clientY: {free[1] + 90}, bubbles: true, cancelable: true }}));
      c.dispatchEvent(new PointerEvent('pointerup', {{ pointerId: 7,
        pointerType: 'mouse', isPrimary: true, button: 0, buttons: 0,
        clientX: {free[0] + 120}, clientY: {free[1] + 90}, bubbles: true, cancelable: true }}));
      c.dispatchEvent(new MouseEvent('click', {{ clientX: {free[0] + 120},
        clientY: {free[1] + 90}, bubbles: true, cancelable: true, detail: 1 }}));
    }})()""")
    suspended_camera = page.js(CAMERA)
    assert suspended_camera["target"] == before["target"], "no pan while suspended"
    assert page.js(f"{VIEW}.selection") is None
    assert page.js("!document.querySelector('#poi-card')")
    assert _writes(page) == []
    assert page.js(f"{DEBUG}.resume()") is True
    _frames(page, 1)
    # The next real click still works (no stale click suppression).
    _click(page, ANCHOR2)
    page.wait_js("!!document.querySelector('#poi-card')")
    assert page.js(f"{VIEW}.selection") == "location:2"
    assert _writes(page) == []
    _no_script_errors(page)


def test_mouse_quote_fix_confirm_single_move(chromium):
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")
    _hover_quoted(page, ANCHOR2, 2)
    _click(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    _click(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'moving'")
    page.wait_js(ACTIONS + ".length === 1")
    page.js("new Promise(r => setTimeout(r, 400))", await_promise=True)
    assert len(page.js(ACTIONS)) == 1, "exactly one MOVE after one confirm"
    assert len(page.js(QUOTES)) == 1, "hover quote is debounced once"
    _no_script_errors(page)


def test_escape_cancel_route_emits_zero_move(chromium):
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")
    _hover_quoted(page, ANCHOR2, 2)
    assert page.js(f"{ROUTE}.state") == "quoted"
    page.press("Escape", "Escape", 27)
    page.wait_js(f"{ROUTE}.state === 'idle'")
    page.js("new Promise(r => setTimeout(r, 300))", await_promise=True)
    assert page.js(ACTIONS) == [], "Escape cancel must never emit a MOVE"
    assert len(page.js(QUOTES)) == 1, "only the hover quote was requested"
    _no_script_errors(page)


def test_rmb_cancel_route_emits_zero_move(chromium):
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")
    _hover_quoted(page, ANCHOR2, 2)
    _click(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    free = _free_canvas_point(page)
    assert free, "free canvas point for the RMB cancel click"
    _pointer(page, "mousePressed", free[0], free[1], button="right", buttons=2, clickCount=1)
    _pointer(page, "mouseReleased", free[0], free[1], button="right", clickCount=1)
    page.wait_js(f"{ROUTE}.state === 'quoted'", timeout=8)
    page.press("Escape", "Escape", 27)
    page.wait_js(f"{ROUTE}.state === 'idle'")
    page.js("new Promise(r => setTimeout(r, 300))", await_promise=True)
    assert page.js(ACTIONS) == [], "RMB cancel must never emit a MOVE"
    _no_script_errors(page)


def test_hidden_time_never_replays_or_duplicates(chromium):
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js(f"!!document.querySelector({ANCHOR2!r})?.checkVisibility()")
    _frames(page, 2)

    # Hidden during hover-quote: no duplicate quote/commands.
    point = _anchor_center(page, ANCHOR2)
    _pointer(page, "mouseMoved", 8, 8)
    _pointer(page, "mouseMoved", point[0], point[1])
    _dispatch_pointer_hover(page, ANCHOR2)
    page.js("""Object.defineProperty(document, 'hidden', { configurable: true, value: true });
      document.dispatchEvent(new Event('visibilitychange'));""")
    page.js("new Promise(r => setTimeout(r, 500))", await_promise=True)
    page.js("delete document.hidden; document.dispatchEvent(new Event('visibilitychange'));")
    _frames(page, 3)
    assert len(page.js(QUOTES)) <= 1
    assert page.js(ACTIONS) == []
    page.press("Escape", "Escape", 27)
    page.wait_js(f"{ROUTE}.state === 'idle'")

    # Confirm one MOVE, install the authoritative moving task, then hide.
    _hover_quoted(page, ANCHOR2, 2)
    _click(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'fixed'")
    _click(page, ANCHOR2)
    page.wait_js(f"{ROUTE}.state === 'moving'")
    page.wait_js(ACTIONS + ".length === 1")
    _install_active_move(page, [1, 2], started=1480, ends=1580, game_ts=1500, scale=6000)
    hero = f"{VIEW}.entities.characters.find(c => c.role === 'hero')"
    # Apply the authoritative snapshot (exact snapshot pose) and hide in the
    # SAME task so no frame can advance before the hidden interval starts.
    before_hidden = page.js(f"""(() => {{
      {DEBUG}.applySnapshot(window.__api['GET /world'].body,
        window.__api['GET /locations'].body, {{ id: '1', name: 'P', location_id: 1 }},
        window.__api['GET /characters/1/tasks'].body);
      const h = {hero};
      const pose = {{ x: h.x, z: h.z, frame: {DEBUG}.frameCount }};
      Object.defineProperty(document, 'hidden', {{ configurable: true, value: true }});
      document.dispatchEvent(new Event('visibilitychange'));
      return pose;
    }})()""")
    hidden_frame = page.js(f"{DEBUG}.frameCount")
    page.js("new Promise(r => setTimeout(r, 1100))", await_promise=True)
    assert page.js(f"{DEBUG}.frameCount") == hidden_frame, "no frames while hidden"
    # Render the first resumed frame at the visibility boundary, not after
    # an arbitrary visible delay on a busy runner. Apply and read the later
    # snapshot in that same callback: a poll can still publish time 1500,
    # but not in between applying 1560 and measuring its effect.
    resumed, progressed = page.js(f"""new Promise(resolve => {{
      const runtime = {DEBUG};
      const pose = () => {{
        const {{ x, z }} = {hero};
        return {{ x, z, frame: runtime.frameCount }};
      }};
      const requestFrame = window.requestAnimationFrame;
      const resumeAt = performance.now();
      window.requestAnimationFrame = render => requestFrame(() => {{
        render(resumeAt);
        const resumed = pose();
        runtime.setSnapshot({{
          world: {{ ...window.__api['GET /world'].body, game_timestamp: 1560 }},
          locations: window.__api['GET /locations'].body,
          self: window.__api['GET /characters/1'].body,
          ownTasks: window.__api['GET /characters/1/tasks'].body,
        }});
        resolve([resumed, pose()]);
      }});
      try {{
        delete document.hidden;
        document.dispatchEvent(new Event('visibilitychange'));
      }} finally {{
        window.requestAnimationFrame = requestFrame;
      }}
    }})""", await_promise=True)
    assert resumed["frame"] == hidden_frame + 1, "sample the first resumed scene frame"
    jump = math.hypot(resumed["x"] - before_hidden["x"], resumed["z"] - before_hidden["z"])
    assert len(page.js(ACTIONS)) == 1, "no duplicate MOVE"
    advance = math.hypot(progressed["x"] - resumed["x"], progressed["z"] - resumed["z"])
    # Replaying 1.1 s of hidden time (110 game-min) would finish the path
    # before the 1560 update and make the hidden jump exceed this advance.
    assert jump < advance, ("hidden wall time must not be replayed as motion", jump, advance)
    assert advance > 0.5, "genuine snapshot progress must move the hero"
    _no_script_errors(page)


def _sig_after_dispose(page):
    return page.js("window.__r5.signalListeners")


def test_dispose_twice_and_while_suspended_memory_settle(chromium):
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _instrument(page)
    _frames(page, 2)
    page.js(f"""(() => {{
      window.__handle = {DEBUG};
      window.__baselineMemory = {DEBUG}.memory;
      window.__handle.suspend();
      window.__handle.dispose();
      window.__handle.dispose();
    }})()""")
    assert page.js("!document.querySelector('.world3d-canvas')")
    assert page.js("document.querySelector('.world3d-host')?.__world3d === undefined")
    assert page.js("window.__r5.raf()") == 0
    assert _sig_after_dispose(page) == 0, "scene signal listeners must all be released"
    assert page.js("window.__r5.disconnects") >= 1
    frozen = page.js("window.__handle.frameCount")
    page.js("new Promise(r => setTimeout(r, 300))", await_promise=True)
    assert page.js("window.__handle.frameCount") == frozen, "stale callbacks must no-op"
    assert page.js("window.__handle.getCamera()") is None
    assert page.js("window.__handle.pick(10, 10)") is None
    baseline = page.js("window.__baselineMemory")
    assert baseline["geometries"] > 0
    deadline = time.monotonic() + 10
    settled = None
    while time.monotonic() < deadline:
        settled = page.js("window.__handle.memory")
        if settled["geometries"] <= 0 and settled["textures"] <= 0:
            break
        time.sleep(0.1)
    assert settled["geometries"] <= 0, settled
    assert settled["textures"] <= 0, settled
    _no_script_errors(page)


def test_dispose_during_async_init(chromium):
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    # The probe disposes the runtime the instant its handle exists, i.e. while
    # the renderer's async init is still pending.
    _instrument(page, wait=False, extra=(DISPOSE_ON_MOUNT,))
    page.wait_js("window.__disposeInit?.disposed === true", timeout=20)
    page.js("new Promise(r => setTimeout(r, 900))", await_promise=True)
    assert page.js("window.__disposeInit.disposed") is True
    assert "error" not in page.js("window.__disposeInit")
    assert page.js("!document.querySelector('.world3d-canvas')")
    assert page.js("!document.querySelector('.world3d-host')?.__world3d")
    assert page.js("!document.querySelector('.world3d-diag')")
    assert page.js("!document.querySelector('.world3d-host')?.querySelector('.world3d-canvas')")
    # Scene RAF count 0; scene-owned signal listeners back to the pre-mount
    # baseline (0 — the app itself registers no AbortSignal listeners).
    assert page.js("window.__r5.raf()") == 0, "no scene RAF after dispose during init"
    assert page.js("window.__r5.signalListeners") == 0, "scene listeners released"
    assert page.js("window.__r5.disconnects") >= 1, "scene ResizeObserver disconnected"
    stale = page.js("""(() => {
      const handle = window.__disposeInitHandle;
      const out = { missing: !handle };
      if (!handle) return out;
      try {
        out.pick = handle.pick(10, 10);
        out.camera = handle.getCamera();
        out.snapshot = handle.setSnapshot({ world: null, locations: [] });
        out.route = handle.getRouteState();
        out.threw = false;
      } catch (error) {
        out.threw = String(error);
      }
      return out;
    })()""")
    assert stale["missing"] is False, stale
    assert stale["threw"] is False, stale
    assert stale["pick"] is None and stale["camera"] is None, stale
    assert stale.get("snapshot") is None, stale
    adds_before = page.js("window.__r5.snapshot()['adds']")
    page.js("new Promise(r => setTimeout(r, 500))", await_promise=True)
    assert page.js("window.__r5.snapshot()['adds']") == adds_before, "stale callbacks no-op"
    assert not page.js("window.__violations.filter(v => v[0].startsWith('script-src'))")


def test_backend_loss_falls_back_without_remount_loop(chromium):
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _instrument(page)
    _frames(page, 2)
    before = page.js("window.__r5.snapshot()")
    assert before["diagAdds"] == 1
    page.js(f"""(() => {{
      const b = {DEBUG}.backend;
      if (b && b.gl) {{
        const ext = b.gl.getExtension('WEBGL_lose_context');
        if (ext) ext.loseContext();
      }}
      const canvas = document.querySelector('.world3d-canvas');
      if (canvas) canvas.dispatchEvent(new Event('webglcontextlost'));
    }})()""")
    page.wait_js("!!document.querySelector('.world3d-unavailable')?.checkVisibility()",
                 timeout=15)
    page.wait_js("document.querySelector('.map-card')?.checkVisibility()", timeout=10)
    page.js("new Promise(r => setTimeout(r, 1200))", await_promise=True)
    after = page.js("window.__r5.snapshot()")
    assert after["diagAdds"] == before["diagAdds"], "no remount loop after backend loss"
    assert not page.js("!!document.querySelector('.world3d-canvas')")
    assert not page.js("!!document.querySelector('.world3d-host')")
    assert page.js("window.__r5.raf()") == 0
    # The DOM Living Map remains usable after the fallback.
    _click(page, ".map-card .anchor[data-loc-id]")
    page.wait_js("!!document.querySelector('#poi-card')")
    assert page.js("window.__violations.filter(v => v[0].startsWith('script-src'))") == []


def test_diagnostics_20s_frame_time_smoke(chromium):
    page = chromium(1440, 900, overrides=BASE, events=EVENTS)
    _ready(page)
    page.wait_js("Number(document.querySelector('.world3d-diag-fps').textContent) > 0")
    _click(page, ".world3d-diag-measure")
    page.wait_js("document.querySelector('.world3d-diag-status').textContent === 'Замер завершён'",
                 timeout=45)
    record = page.js(f"JSON.parse(localStorage.getItem({STORE!r}))")
    assert record["schema"] == "lifesim.world3d.measure.v1"
    assert record["durationMs"] == 20000 and record["samples"] > 0
    assert record["fps"] > 0 and record["meanMs"] > 0 and record["p95Ms"] >= record["meanMs"] * 0.5
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "frame-times.json").write_text(json.dumps(record, indent=2) + "\n")
    _no_script_errors(page)
