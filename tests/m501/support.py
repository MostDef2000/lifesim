"""Shared Chromium/served-production-asset fixture for R3 (#501).

Extends the #499/#441 pattern: Chromium loads the on-disk production app.js
and style.css through the local HTTP fixture; API responses are stubbed at
fetch. This module also injects a small pre-module instrumentation script so
the tests can observe detached DOM construction (discarded legacy topbar tab
strips) without touching production code.
"""

import base64
import json
import subprocess
import threading
from contextlib import contextmanager
from http import HTTPStatus
from mimetypes import guess_type
from pathlib import Path
from queue import Queue
from urllib.parse import urlsplit
from urllib.request import urlopen

from websockets.datastructures import Headers
from websockets.http11 import Response
from websockets.sync.client import connect
from websockets.sync.server import serve

from tests.m307.journey_harness import CHAR1, _base
from tests.m383.test_settings_browser import (
    _CDP,
    _chromium_binary,
    _wait_for_port,
)
from tests.m441.test_thoughts_browser import PAGE_HTML as M441_PAGE_HTML
from tests.m441.test_thoughts_browser import _api, _reply

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "backend" / "app" / "web"
SCRATCH = Path("/tmp/opencode/lifesim-r3")

CHAR = {
    **CHAR1,
    "name": "P",
    "balance": 100,
    "money": 100,
    "sex": "m",
    "age": 30,
    "outfit_mode": "auto",
}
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
PNG_1X1 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8A"
    "AQUBAScY42YAAAAASUVORK5CYII="
)
WEATHER = {
    "enabled": True,
    "description": "ясно",
    "temperature": 12,
    "source": "live",
}

INSTRUMENT = """\
<script>
window.__created = [];
(() => {
  const nativeCreate = document.createElement.bind(document);
  document.createElement = function (tag, options) {
    const node = nativeCreate(tag, options);
    window.__created.push(node);
    return node;
  };
})();
</script>
"""
PAGE_HTML = M441_PAGE_HTML.replace(
    '<script type="module" src="/static/app.js"></script>',
    INSTRUMENT + '<script type="module" src="/static/app.js"></script>',
)


def browser_api(overrides=None):
    """Method-keyed responses for the m441 fixture server."""
    data = _api(False)
    for path, response in _base(char=CHAR, weather=WEATHER).items():
        if path != "/world":  # #441 supplies the feature-flagged world snapshot.
            data[f"GET {path}"] = _reply(response["body"], response["status"])
    data.update({
        "GET /characters/1": _reply(CHAR),
        "GET /characters/1/inventory": _reply(ITEMS),
        "GET /market/offers?status=active": _reply([]),
        "POST /visual/preview": _reply({"image_base64": PNG_1X1}),
        "POST /wear": _reply({"object_id": 1, "worn": True}),
        "PATCH /characters/1/outfit": _reply({"outfit_mode": "formal"}),
        "POST /market/offers": _reply({
            "id": 9001, "object_id": 1, "price": 40, "status": "active",
        }),
    })
    for key, reply in (overrides or {}).items():
        data[key] = reply
    return data


@contextmanager
def browser_session(tmp_path, *, web=WEB):
    """One Chromium + local HTTP/WS fixture; open_page() reloads documents."""
    chrome = _chromium_binary()
    sockets = Queue()
    state = {"html": "", "counter": 0}

    def http(connection, request):
        path = urlsplit(request.path).path
        if path == "/ws":
            return None  # Real browser WebSocket; let the API server upgrade.
        if path == "/":
            body, media = state["html"].encode("utf-8"), "text/html; charset=utf-8"
        else:
            asset = (web / path.removeprefix("/static/")).resolve()
            if (
                not path.startswith("/static/")
                or not asset.is_relative_to(web)
                or not asset.is_file()
            ):
                return connection.respond(HTTPStatus.NOT_FOUND, "Not found")
            body, media = asset.read_bytes(), guess_type(asset.name)[0]
            if asset.name == "app.js" and state.get("direct_views"):
                # The public router sends a user without a character to
                # the creator; exercise the section guards independently.
                body += b"\nwindow.sectionViews = {viewAppearance, viewInventory};\n"
        headers = Headers({
            "Cache-Control": "no-store",
            "Content-Type": media or "application/octet-stream",
            "Content-Length": str(len(body)),
            "Connection": "close",
        })
        return Response(200, "OK", headers, body)

    def feed(socket):
        socket.send('{"type":"hello","cursor":0}')
        sockets.put(socket)
        for _ in socket:
            pass

    with serve(feed, "127.0.0.1", 0, process_request=http) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        profile = tmp_path / "chrome"
        stderr_path = tmp_path / "chrome.stderr.log"
        try:
            with stderr_path.open("wb") as stderr:
                process = subprocess.Popen(
                    [
                        chrome, "--headless=new", "--no-sandbox",
                        "--disable-dev-shm-usage", "--disable-gpu",
                        "--disable-background-networking", "--no-first-run",
                        "--no-default-browser-check", "--remote-debugging-port=0",
                        f"--user-data-dir={profile}", "about:blank",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=stderr,
                )
            try:
                port = _wait_for_port(profile / "DevToolsActivePort", process, stderr_path)
                with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as reply:
                    target = next(t for t in json.load(reply) if t["type"] == "page")
                with connect(target["webSocketDebuggerUrl"], open_timeout=5) as socket:
                    page = _CDP(socket)
                    for domain in ("Runtime", "Log"):
                        page.call(f"{domain}.enable")

                    def open_page(width, height, *, route, overrides=None, direct_views=False):
                        state["counter"] += 1
                        state["direct_views"] = direct_views
                        data = browser_api(overrides)
                        state["html"] = PAGE_HTML.replace(
                            "__API_DATA__", json.dumps(data))
                        page.call("Emulation.setDeviceMetricsOverride", {
                            "width": width,
                            "height": height,
                            "deviceScaleFactor": 1,
                            "mobile": False,
                        })
                        page.call("Emulation.setEmulatedMedia", {
                            "features": [{
                                "name": "prefers-reduced-motion",
                                "value": "reduce",
                            }],
                        })
                        origin = f"http://127.0.0.1:{server.socket.getsockname()[1]}"
                        page.call("Page.navigate", {
                            "url": f"{origin}/?open={state['counter']}#/{route}",
                        })
                        page.wait_js(f"location.search === '?open={state['counter']}'")
                        page.wait_js("Array.isArray(window.__created)")
                        assert page.js("[innerWidth, innerHeight]") == [width, height]
                        return page

                    yield open_page
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        finally:
            server.shutdown()
            thread.join(timeout=5)


def wait(page, expression, timeout=10):
    page.wait_js(expression, timeout=timeout)


def calls(page, path=""):
    return [row for row in page.js("window.__calls") if row[1].startswith(path)]


def writes(page):
    return [row[:2] for row in calls(page) if row[0] not in {"GET", "HEAD"}]


def reply(page, key, response):
    page.js(f"void (window.__api[{json.dumps(key)}] = {json.dumps(response)})")


def release(page, key):
    key = json.dumps(key)
    wait(page, f"!!window.__held[{key}]")
    page.js(f"window.__held[{key}](); delete window.__held[{key}]")


def opaque_colors(page, selector, background_selector=None):
    """Read the actual foreground and opaque surface colors from Chromium."""
    fg = f"document.querySelector({selector!r})"
    bg = f"document.querySelector({background_selector or selector!r})"
    colors = page.js(f"[getComputedStyle({fg}).color, getComputedStyle({bg}).backgroundColor]")
    return [tuple(map(int, color.removeprefix("rgb(").removesuffix(")").split(", ")))
            for color in colors]


def screenshot(page, name):
    SCRATCH.mkdir(parents=True, exist_ok=True)
    path = SCRATCH / name
    png = page.call("Page.captureScreenshot", {"format": "png"})
    path.write_bytes(base64.b64decode(png["data"]))
    return path


SEMANTIC_TREE_JS = r"""(() => {
  const root = document.getElementById('app');
  const attrs = (n) => {
    const out = { tag: n.tagName };
    if (n.id) out.id = n.id;
    if (n.className) out.class = String(n.className).trim();
    for (const key of ['role', 'aria-label', 'aria-current', 'href',
                       'title', 'aria-pressed', 'type', 'placeholder']) {
      const v = n.getAttribute && n.getAttribute(key);
      if (v !== null && v !== undefined) out[key] = v;
    }
    if (n.hidden) out.hidden = true;
    if (n.disabled) out.disabled = true;
    const ownText = [...n.childNodes]
      .filter((c) => c.nodeType === 3)
      .map((c) => c.data)
      .join('');
    if (ownText.trim()) out.text = ownText.trim();
    return out;
  };
  const walk = (n) => {
    if (!n.checkVisibility({visibilityProperty: true, opacityProperty: true})) return null;
    const kids = [...n.children].map(walk).filter(Boolean);
    if (n.id === 'm3-fps') return { tag: n.tagName, id: n.id, children: [] };
    return { ...attrs(n), children: kids };
  };
  return root ? walk(root) : null;
})()"""


def facts(page, ready_selector):
    wait(page, "document.readyState === 'complete' && "
               f"!!document.querySelector({ready_selector!r})")
    return page.js(r"""(() => {
      const root = document.getElementById('app');
      const elements = root ? [...root.querySelectorAll('*')] : [];
      const nav = document.querySelector('.world-pill');
      const links = nav ? [...nav.querySelectorAll('a')] : [];
      const active = links.filter((a) => a.getAttribute('aria-current') === 'page');
      const clocks = [...document.querySelectorAll('#clock')];
      const weathers = [...document.querySelectorAll('#weather')];
      const clockMirrors = [...document.querySelectorAll('#shell-clock-mirror')];
      const weatherMirrors = [...document.querySelectorAll('#shell-weather-mirror')];
      return {
        hash: location.hash,
        nodeCount: elements.length,
        tree: null,
        hudCount: document.querySelectorAll('.m3-chrome').length,
        dockCount: document.querySelectorAll('.world-pill').length,
        navCount: links.length,
        active: active.map((a) => a.getAttribute('href')),
        topbarCount: document.querySelectorAll('.topbar').length,
        clockIds: clocks.map((n) => n.textContent),
        weatherIds: weathers.map((n) => n.textContent),
        clockMirrors: clockMirrors.map((n) => n.textContent),
        weatherMirrors: weatherMirrors.map((n) => n.textContent),
        invShellCount: document.querySelectorAll('.inv-shell').length,
        appearanceShellCount: document.querySelectorAll('.appearance-shell').length,
        loadingStateCount: document.querySelectorAll('.game-state-loading').length,
        createdTabs: window.__created
          .filter((n) => n.classList && n.classList.contains('tabs'))
          .map((n) => ({connected: n.isConnected,
                        buttons: n.querySelectorAll('button').length})),
        createdTabButtons: window.__created.filter((n) =>
          n.tagName === 'BUTTON' && n.closest &&
          (n.closest('.tabs') || n.className.includes('active'))).length,
        calls: window.__calls.map((row) => [row[0], row[1]]),
        writes: window.__calls
          .filter((row) => row[0] !== 'GET' && row[0] !== 'HEAD')
          .map((row) => [row[0], row[1]]),
      };
    })()""")
