"""Production assets, enforcing repository CSP, and GPU-enabled Chromium."""

import base64
import io
import json
import re
import subprocess
import threading
import time
from http import HTTPStatus
from mimetypes import guess_type
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

import pytest
from PIL import Image, ImageStat
from tests.m307.journey_harness import CATALOG
from tests.m383.test_settings_browser import _CDP, _chromium_binary, _wait_for_port
from tests.m440.test_goal_tasks_browser import _enter
from tests.m441.test_thoughts_browser import PAGE_HTML, _api, _reply
from websockets.datastructures import Headers
from websockets.http11 import Response
from websockets.sync.client import connect
from websockets.sync.server import serve

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "backend/app/web"
SCRATCH = Path("/tmp/opencode/lifesim-pr4a")
CSP = re.search(r'Content-Security-Policy "([^"]+)"', (ROOT / "deploy/Caddyfile").read_text())[1]
DEBUG = "document.querySelector('.world3d-host')?.__world3d"
STORE = "vl1.world3d.measure.v1"


@pytest.fixture
def chromium(tmp_path):
    ws_events = []
    feed_sockets = []
    missing_vendor = False

    def http(connection, request):
        path = urlsplit(request.path).path
        if missing_vendor and path == "/static/vendor/three/three.webgpu.js":
            return connection.respond(HTTPStatus.NOT_FOUND, "Not found")
        if path == "/ws":
            return None
        if path == "/":
            asset = WEB / "index.html"
        else:
            asset = (WEB / path.removeprefix("/static/")).resolve()
            if not (
                path.startswith("/static/") and asset.is_relative_to(WEB) and asset.is_file()
            ):
                return connection.respond(HTTPStatus.NOT_FOUND, "Not found")
        body = asset.read_bytes()
        return Response(200, "OK", Headers({
            "Content-Type": guess_type(asset.name)[0],
            "Content-Length": str(len(body)), "Connection": "close",
            "Content-Security-Policy": CSP,
        }), body)

    def feed(socket):
        socket.send('{"type":"hello","cursor":0}')
        if ws_events:
            socket.send(json.dumps({"type": "events", "events": ws_events}))
        feed_sockets.append(socket)
        for _ in socket:
            pass

    with serve(feed, "127.0.0.1", 0, process_request=http) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        profile = tmp_path / "chrome"
        log = tmp_path / "chrome.stderr.log"
        with log.open("wb") as stderr:
            proc = subprocess.Popen(
                [_chromium_binary(), "--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
                 "--disable-background-networking", "--no-first-run", "--no-default-browser-check",
                 "--enable-unsafe-swiftshader",
                 "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank"],
                stdout=subprocess.DEVNULL, stderr=stderr,
            )
        try:
            port = _wait_for_port(profile / "DevToolsActivePort", proc, log)
            with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as reply:
                target = next(t for t in json.load(reply) if t["type"] == "page")
            with connect(target["webSocketDebuggerUrl"], open_timeout=5) as socket:
                page = _CDP(socket)
                page.emit_world_events = lambda events: feed_sockets[-1].send(
                    json.dumps({"type": "events", "events": events})
                )
                for domain in ("Runtime", "Log", "Page"):
                    page.call(f"{domain}.enable")

                def navigate(width, height, query="?view3d=1", *, fail_init=False,
                             fail_vendor=False, overrides=None, events=()):
                    nonlocal missing_vendor
                    missing_vendor = fail_vendor
                    ws_events[:] = events
                    data = _api(False)
                    data["POST /visual/observations"] = _reply({
                        "observation": {"id": "1", "status": "failed"},
                    })
                    for loc in CATALOG:
                        data[f"GET /locations/{loc['id']}/objects"] = _reply([])
                    data.update(overrides or {})
                    source = PAGE_HTML.split("<script>", 1)[1].split("</script>", 1)[0]
                    source = source.replace("__API_DATA__", json.dumps(data))
                    source += """
                      localStorage.setItem('vl1.welcome.done', '1');
                      window.__violations = [];
                      document.addEventListener('securitypolicyviolation', ev => {
                        window.__violations.push([ev.effectiveDirective, ev.blockedURI]);
                      });
                    """
                    if fail_init:
                        source += """
                          Object.defineProperty(navigator, 'gpu', { value: undefined });
                          const getContext = HTMLCanvasElement.prototype.getContext;
                          HTMLCanvasElement.prototype.getContext = function(kind, ...args) {
                            return kind === 'webgl2' ? null : getContext.call(this, kind, ...args);
                          };
                        """
                    page.call("Page.addScriptToEvaluateOnNewDocument", {"source": source})
                    _size(page, width, height)
                    page.call("Page.navigate", {
                        "url": f"http://127.0.0.1:{server.socket.getsockname()[1]}/{query}#/world",
                    })
                    page.wait_js("document.readyState === 'complete' && "
                                 "!!document.querySelector('.world-shell')")
                    return page

                yield navigate
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            server.shutdown()
            thread.join(timeout=5)


def _size(page, width, height):
    page.call("Emulation.setDeviceMetricsOverride", {
        "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False,
    })


def _click(page, selector):
    assert page.js(f"""(() => {{
      const el = document.querySelector({selector!r});
      if (!el?.checkVisibility() || el.disabled) return false;
      el.click();
      return true;
    }})()"""), selector


def _pointer(page, event, x, y, **params):
    page.call("Input.dispatchMouseEvent", {"type": event, "x": x, "y": y, **params})


def _drag(page, x, y, button, buttons):
    _pointer(page, "mousePressed", x, y, button=button, buttons=buttons, clickCount=1)
    _pointer(page, "mouseMoved", x + 36, y + 18, button=button, buttons=buttons)
    _pointer(page, "mouseReleased", x + 36, y + 18, button=button, clickCount=1)


def _ready(page):
    try:
        page.wait_js(f"({DEBUG}?.frameCount || 0) > 2", timeout=25)
    except AssertionError as e:
        raise AssertionError((str(e), page.errors_since(), page.js("window.__violations"))) from e


def _screenshot(page, width, height, name, *, scratch=SCRATCH, prefix="round2"):
    image = base64.b64decode(page.call("Page.captureScreenshot", {"format": "png"})["data"])
    decoded = Image.open(io.BytesIO(image)).convert("RGB")
    assert decoded.size == (width, height)
    # Crop the center band to exclude HUD around the edges.
    crop = decoded.crop((width * 0.32, height * 0.3, width * 0.68, height * 0.64))
    assert max(ImageStat.Stat(crop).stddev) > 9, "scene capture is blank/uniform"
    scratch.mkdir(parents=True, exist_ok=True)
    (scratch / f"{prefix}-{name}.png").write_bytes(image)


def _no_script_errors(page):
    assert not [item for item in page.js("window.__violations") if item[0].startswith("script-src")]
    assert not [
        err for err in page.errors_since()
        if not err.startswith("log error: network Failed to load resource")
    ]


def test_desktop_view_lifecycle_and_diagnostics(chromium, tmp_path):
    """Given 3D opt-in, when the world opens, then it renders and disposes with the route."""
    page = chromium(1440, 900)
    _ready(page)
    assert page.js(f"""!!document.querySelector('.world3d-canvas')?.checkVisibility() &&
      !document.querySelector('.map-card').checkVisibility() &&
      ({DEBUG}.backend.isWebGPUBackend === true
        ? {DEBUG}.backendLabel === 'WEBGPU'
        : {DEBUG}.backend.isWebGLBackend === true && {DEBUG}.backendLabel.startsWith('WEBGL 2'))""")
    assert page.js("document.querySelector('.world3d-diag-backend').textContent") == page.js(
        f"{DEBUG}.backendLabel"
    )
    print("backend:", page.js(f"{DEBUG}.backend.constructor.name"))
    assert page.js("""document.querySelectorAll('.world3d-location:not([hidden])').length >= 7 &&
      !!document.querySelector('[data-anchor="character:1"]:not([hidden])')""")
    _screenshot(page, 1440, 900, "desktop")

    anchor = '[data-anchor="location:2"]'
    assert page.js(f"!!document.querySelector({anchor!r}).checkVisibility()")
    page.js(f"document.querySelector({anchor!r}).focus()")
    _enter(page)
    page.wait_js("document.querySelector('#poi-card')?.textContent.includes('Магазин')")
    page.press("Escape", "Escape", 27)
    assert not page.js("!!document.querySelector('#poi-card')")

    view = f"{DEBUG}.getViewContext()"
    initial = page.js(view)
    assert initial["view"] == "world"
    _drag(page, 980, 380, "left", 1)
    panned = page.js(view)
    assert panned["target"] != initial["target"] and panned["yaw"] == initial["yaw"]
    _pointer(page, "mouseWheel", 990, 390, deltaX=0, deltaY=-100)
    page.wait_js(f"{view}.distance < {panned['distance']}")
    assert page.js(view)["target"] != panned["target"]
    _drag(page, 980, 380, "right", 2)
    rotated = page.js(view)
    assert rotated["yaw"] != panned["yaw"] and rotated["pitch"] != panned["pitch"]
    _click(page, ".world3d-compass")
    assert page.js(view)["yaw"] == 0
    _click(page, ".world3d-portrait")
    assert page.js(view)["distance"] <= 72

    measure = ".world3d-diag-measure"
    state = "document.querySelector('.world3d-diag-status').textContent"
    page.wait_js("Number(document.querySelector('.world3d-diag-fps').textContent) > 0")
    _click(page, measure)
    assert "Идёт запись" in page.js(state)
    _size(page, 1400, 900)
    page.wait_js(f"{state} === 'Замер прерван'")
    assert page.js(f"localStorage.getItem({STORE!r})") is None

    _click(page, measure)
    page.js("""Object.defineProperty(document, 'hidden', { configurable: true, value: true });
        document.dispatchEvent(new Event('visibilitychange'));""")
    page.wait_js(f"{state} === 'Замер прерван'")
    page.js("delete document.hidden; document.dispatchEvent(new Event('visibilitychange'));")
    _click(page, measure)
    page.wait_js(f"{state} === 'Замер завершён'", timeout=40)
    completed = page.js(f"JSON.parse(localStorage.getItem({STORE!r}))")
    assert completed.keys() == {
        "schema", "buildId", "backend", "scenario", "viewport", "internal", "scale", "durationMs",
        "elapsedMs", "samples", "fps", "meanMs", "p95Ms", "triangles", "drawCalls",
    }
    assert completed["schema"] == "lifesim.world3d.measure.v1"
    assert completed["durationMs"] == 20_000 <= completed["elapsedMs"]
    assert completed["viewport"] == {"width": 1400, "height": 900, "devicePixelRatio": 1}
    assert completed["internal"] == page.js("""(() => {
      const canvas = document.querySelector('.world3d-canvas');
      return { width: canvas.width, height: canvas.height };
    })()""")
    for metric in ("samples", "fps", "p95Ms", "triangles", "drawCalls"):
        assert completed[metric] > 0, completed
    assert completed["backend"] == page.js(f"{DEBUG}.backendLabel")
    page.call("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(tmp_path)})
    _click(page, ".world3d-diag-export")
    for _ in range(50):
        if downloads := list(tmp_path.glob("world3d-measure-*.json")):
            break
        time.sleep(0.1)
    assert downloads and json.loads(downloads[0].read_text()) == completed
    page.js("""window.__exportText = null;
        const create = URL.createObjectURL.bind(URL);
        URL.createObjectURL = blob => {
          if (blob.type === 'application/json') {
            blob.text().then(text => { window.__exportText = text; });
          }
          return create(blob);
        };""")
    _click(page, ".world3d-diag-export")
    page.wait_js("!!window.__exportText")
    assert page.js("JSON.parse(window.__exportText)") == completed

    page.js(f"window.__left = {DEBUG}; location.hash = '#/events';")
    page.wait_js("!document.querySelector('.world3d-canvas')")
    frozen = page.js("window.__left.frameCount")
    page.js("new Promise(resolve => setTimeout(resolve, 300))", await_promise=True)
    assert frozen == page.js("window.__left.frameCount")
    page.js("location.hash = '#/world'")
    _ready(page)
    assert page.js("document.querySelector('.world3d-diag-result').textContent.includes('P95')")
    assert page.js(f"JSON.parse(localStorage.getItem({STORE!r}))") == completed
    if page.js(f"{DEBUG}.backend.isWebGLBackend === true"):
        _click(page, measure)
        page.js("""window.__loss = document.querySelector('.world3d-diag-status');
          document.querySelector('.world3d-canvas').dispatchEvent(
            new Event('webglcontextlost', {cancelable: true})
          );""")
        page.wait_js("!!document.querySelector('.world3d-unavailable')?.checkVisibility()")
        assert page.js("window.__loss.textContent") == "Замер прерван"
        assert page.js(f"JSON.parse(localStorage.getItem({STORE!r}))") == completed
    _no_script_errors(page)


def test_mobile_scene(chromium):
    page = chromium(390, 844)
    _ready(page)
    _screenshot(page, 390, 844, "mobile")
    assert page.js("""(() => {
      const diag = document.querySelector('.world3d-diag').getBoundingClientRect();
      const nav = document.querySelector('.world-pill').getBoundingClientRect();
      return diag.left >= 0 && diag.right <= innerWidth && diag.bottom <= nav.top;
    })()""")
    layout = page.js("""(() => {
      const all = [...document.querySelectorAll('.world3d-anchor')];
      const visible = all.filter(label => !label.hidden && label.checkVisibility(
        {visibilityProperty: true}
      ));
      const hud = [...document.querySelectorAll(
        '.m3-hero, .world3d-diag, .world-pill, .m3-toppill'
      )].map(node => node.getBoundingClientRect());
      const intersects = (a, b) => a.left < b.right && a.right > b.left
        && a.top < b.bottom && a.bottom > b.top;
      const overlaps = [];
      visible.forEach((label, index) => {
        const box = label.getBoundingClientRect();
        if (hud.some(rect => intersects(box, rect))) overlaps.push([label.dataset.anchor, 'HUD']);
        for (const other of visible.slice(index + 1)) {
          if (intersects(box, other.getBoundingClientRect())) {
            overlaps.push([label.dataset.anchor, other.dataset.anchor]);
          }
        }
      });
      const badge = document.querySelector('.world3d-character');
      const box = badge.getBoundingClientRect();
      const hit = document.elementFromPoint((box.left + box.right) / 2, (box.top + box.bottom) / 2);
      const pins = [...document.querySelectorAll('.world3d-pin:not([hidden])')];
      const hidden = all.filter(node => node.hidden);
      return {
        labels: visible.filter(label => label.matches('.world3d-location')).length,
        overlaps,
        badgeHit: !badge.hidden && !!hit && badge.contains(hit),
        hiddenInert: hidden.length > 0 && hidden.every(node =>
          getComputedStyle(node).pointerEvents === 'none'
        ),
        clipped: visible.filter(node => node.scrollWidth > node.clientWidth)
          .map(node => node.textContent),
        pins: pins.length,
        pinsInert: pins.every(pin => getComputedStyle(pin).pointerEvents === 'none'),
      };
    })()""")
    assert layout["labels"] >= 2, layout
    assert not layout["overlaps"], layout
    assert layout["badgeHit"] and layout["hiddenInert"], layout
    assert not layout["clipped"], layout
    assert layout["pins"] >= 1 and layout["pinsInert"], layout
    hero = page.js(f"{DEBUG}.getViewContext().heroElevation")
    # Round 4: the hero stands on the slab rather than hovering above it.
    assert hero["center"] > hero["bottom"] and hero["bottom"] == pytest.approx(
        hero["clusterTop"]
    ), hero
    _no_script_errors(page)


@pytest.mark.parametrize("query,fail_init", [
    ("?view3d=0", False), ("?view3d=1", True),
])
def test_living_map_survives_opt_out_and_init_failure(chromium, query, fail_init):
    """Given opt-out or failed 3D, when the map opens, then the original POIs still work."""
    page = chromium(1440, 900, query, fail_init=fail_init)
    if fail_init:
        page.wait_js("!!document.querySelector('.world3d-unavailable')?.checkVisibility()")
    assert page.js("""document.querySelector('.map-card').checkVisibility()
      && !document.querySelector('.world3d-host')""")
    _click(page, '.map-card .anchor[data-loc-id]')
    page.wait_js("!!document.querySelector('#poi-card')")
    if not fail_init:
        assert page.js("""!performance.getEntriesByType('resource').some(
          entry => /\\/static\\/(world3d|vendor\\/three)\\//.test(entry.name))""")
    _no_script_errors(page)
