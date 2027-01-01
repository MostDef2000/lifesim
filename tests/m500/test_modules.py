import json
import subprocess
import threading
from contextlib import contextmanager
from http import HTTPStatus
from mimetypes import guess_type
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

import pytest
from fastapi.testclient import TestClient
from tests.m342.test_auth_popup import full_env as full_env
from tests.m383.test_settings_browser import _CDP, _chromium_binary, _wait_for_port
from tests.m499.test_chromium import _browser_api
from websockets.datastructures import Headers
from websockets.http11 import Response
from websockets.sync.client import connect
from websockets.sync.server import serve

HERE = Path(__file__).resolve().parent
WEB = HERE.parents[1] / "backend/app/web"

CASES = {
    "world": ("/", "#/world", ".world-shell"),
    "inventory": ("/#/inventory", "#/inventory", ".inventory-game-shell .inv-item"),
    "appearance": ("/#/appearance", "#/appearance", "#appear-outfit-prompt"),
    "anonymous": ("/#/inventory", "#/login", ".landing-shell"),
    "no_character": ("/#/appearance", "#/create", ".creator-shell"),
}


@pytest.mark.parametrize("filename", ["dom.test.mjs", "vm_loader.test.mjs"])
def test_node_modules(filename):
    proc = subprocess.run(
        ["node", "--experimental-vm-modules", "--test", str(HERE / filename)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_http_serves_production_module_bytes(full_env):
    client = TestClient(full_env.app)
    index = client.get("/")
    assert index.status_code == 200 and index.content == (WEB / "index.html").read_bytes()
    assert b'<script type="module" src="/static/app.js"></script>' in index.content
    for name in ("app.js", "dom.js"):
        response = client.get(f"/static/{name}")
        assert response.status_code == 200
        assert response.headers["content-type"].split(";")[0] in {
            "text/javascript", "application/javascript",
        }
        assert response.content == (WEB / name).read_bytes()


@contextmanager
def chromium(web, profile):
    """Serve the exact index/static bytes, with a controlled live WebSocket."""
    chrome = _chromium_binary()
    web = web.resolve()

    def http(connection, request):
        path = urlsplit(request.path).path
        if path == "/favicon.ico":
            return Response(
                HTTPStatus.NO_CONTENT, "No Content", Headers({"Connection": "close"}), b"",
            )
        if path == "/ws":
            return None
        if path != "/" and not path.startswith("/static/"):
            return connection.respond(HTTPStatus.NOT_FOUND, "Not found")
        asset = (web / ("index.html" if path == "/" else path.removeprefix("/static/"))).resolve()
        if not asset.is_relative_to(web) or not asset.is_file():
            return connection.respond(HTTPStatus.NOT_FOUND, "Not found")
        body = asset.read_bytes()
        return Response(200, "OK", Headers({
            "Content-Type": guess_type(asset.name)[0] or "application/octet-stream",
            "Content-Length": str(len(body)),
            "Connection": "close",
        }), body)

    def feed(socket):
        socket.send('{"type":"hello","cursor":0}')
        for _ in socket:
            pass

    with serve(feed, "127.0.0.1", 0, process_request=http) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stderr = profile.with_suffix(".stderr")
        try:
            with stderr.open("wb") as stream, subprocess.Popen(
                [chrome, "--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
                 "--disable-background-networking", "--no-first-run",
                 "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank"],
                stdout=subprocess.DEVNULL, stderr=stream,
            ) as process:
                try:
                    port = _wait_for_port(profile / "DevToolsActivePort", process, stderr)
                    with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as response:
                        target = next(t for t in json.load(response) if t["type"] == "page")
                    with connect(target["webSocketDebuggerUrl"], open_timeout=5) as socket:
                        page = _CDP(socket)
                        for domain in ("Page", "Runtime", "Log", "Network"):
                            page.call(f"{domain}.enable")
                        page.call("Network.setCacheDisabled", {"cacheDisabled": True})
                        yield page, f"http://127.0.0.1:{server.socket.getsockname()[1]}"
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


def stub_api(page, case):
    replies = _browser_api()
    if case == "anonymous":
        replies = {"GET /auth/me": {"status": 401, "body": {"detail": "Unauthorized"}}}
    elif case == "no_character":
        roster = next(key for key in replies if key.startswith("GET /characters/by-user/"))
        replies = {
            "GET /auth/me": replies["GET /auth/me"],
            roster: {"status": 200, "body": []},
            "GET /personality/presets": {"status": 200, "body": []},
        }
    page.call("Page.addScriptToEvaluateOnNewDocument", {"source": """
        window.__boot = { api: [], hashListeners: 0 };
        const listen = window.addEventListener.bind(window);
        window.addEventListener = (type, ...args) => {
          if (type === 'hashchange') window.__boot.hashListeners++;
          return listen(type, ...args);
        };
        const fixtureReplies = """ + json.dumps(replies) + """;
        const realFetch = window.fetch.bind(window);
        window.fetch = async (input, init) => {
          const url = new URL(typeof input === 'string' ? input : input.url, location.href);
          if (url.pathname.startsWith('/static/')) return realFetch(input, init);
          const key = `${(init?.method || input.method || 'GET').toUpperCase()} `
            + url.pathname + url.search;
          window.__boot.api.push(key);
          const reply = fixtureReplies[key];
          if (!reply) {
            console.error('Missing API fixture:', key);
            return new Response('{}', {status: 404});
          }
          if (reply.hold) await new Promise(() => {});
          return new Response(JSON.stringify(reply.body), {
            status: reply.status, headers: {'Content-Type': 'application/json'},
          });
        };
    """})


def boot_facts(page, event_mark, route):
    _, dest, selector = route
    ready = (
        "document.readyState === 'complete' && "
        f"location.hash === {dest!r} && !!document.querySelector({selector!r}) && "
        "window.__boot.hashListeners > 0"
    )
    try:
        page.wait_js(ready, timeout=8)
    except AssertionError as error:
        errors = page.errors_since(event_mark)
        raise AssertionError(f"boot did not render {dest}: {errors}") from error
    page.js("new Promise(resolve => setTimeout(resolve, 500))", await_promise=True)
    facts = page.js("window.__boot")
    static = []
    for ev in page.events[event_mark:]:
        if ev.get("method") == "Network.requestWillBeSent":
            path = urlsplit(ev["params"]["request"]["url"]).path
            if path.startswith("/static/"):
                static.append(path)
    assert page.errors_since(event_mark) == [], page.errors_since(event_mark)
    return {**facts, "api": sorted(facts["api"]), "static": sorted(static)}


def browser_boot(web, profile, case, *, reload):
    """Also used to record the R1 control from a scratch git archive."""
    route = CASES[case]
    with chromium(web, profile) as (page, origin):
        stub_api(page, case)
        mark = len(page.events)
        page.call("Page.navigate", {"url": origin + route[0]})
        initial = boot_facts(page, mark, route)
        if not reload:
            return [initial]
        old_context = page.js("window.__boot.oldDocument = true")
        assert old_context is True
        mark = len(page.events)
        page.call("Page.reload", {"ignoreCache": True})
        page.wait_js("!!window.__boot && !window.__boot.oldDocument", timeout=8)
        return [initial, boot_facts(page, mark, route)]


@pytest.mark.parametrize("case", CASES)
def test_browser_boot_matches_r1(tmp_path, case):
    def stable_static(paths):
        # Map tiles and landing images can vary with viewport and load timing.
        return sorted(
            path for path in paths
            if not (
                path.startswith(("/static/static/map/", "/static/static/landing/"))
                and (guess_type(path)[0] or "").startswith("image/")
            )
        )

    baseline = json.loads((HERE / "r1_boot.json").read_text(encoding="utf-8"))[case]
    expected_static = stable_static([
        *baseline["static"], "/static/dom.js", "/static/session-controller.js",
        "/static/lens-controller.js",
    ])
    reload = case not in {"anonymous", "no_character"}
    actual = browser_boot(WEB, tmp_path / "profile", case, reload=reload)
    assert len(actual) == (2 if reload else 1)
    for run in actual:
        assert run["hashListeners"] == 1
        assert run["api"].count("GET /auth/me") == 1
        assert run["api"] == baseline["api"]
        assert stable_static(run["static"]) == expected_static


def test_helpers_render_safe_nodes_in_chromium(tmp_path):
    with chromium(WEB, tmp_path / "profile") as (page, origin):
        # Navigate to an inert same-origin resource; don't run the app/boot here.
        page.call("Page.navigate", {"url": origin + "/static/dom.js"})
        page.wait_js("document.readyState === 'complete' && location.pathname === '/static/dom.js'")
        facts = page.js("""(async () => {
          const { el, appendKids } = await import('/static/dom.js');
          const order = [];
          const click = () => order.push('click');
          const strong = el('strong', {}, 'safe');
          const markup = '<img src=x onerror=alert(1)>';
          const button = el('button', {class: 'primary', 'aria-label': 'Run',
            onclick: click, onfocus: () => order.push('focus')},
            ['a', [strong, false, 0, '', null]], undefined, true);
          appendKids(button, [markup, 'z']);
          document.body.append(button);
          try {
            // CI headless Chromium can suppress native focus; test listener registration directly.
            button.dispatchEvent(new FocusEvent('focus'));
            button.click();
            return {
              className: button.className, label: button.getAttribute('aria-label'),
              clickIdentity: button.onclick === click,
              nodeIdentity: button.childNodes[1] === strong,
              children: [...button.childNodes].map(n => [n.nodeType, n.textContent]),
              markupStayedText: button.querySelector('img') === null, order,
            };
          } finally {
            button.remove();
          }
        })()""", await_promise=True)
        assert facts == {
            "className": "primary", "label": "Run", "clickIdentity": True, "nodeIdentity": True,
            "children": [[3, "a"], [1, "safe"], [3, "0"], [3, ""],
                         [3, "<img src=x onerror=alert(1)>"], [3, "z"]],
            "markupStayedText": True, "order": ["focus", "click"],
        }
        assert page.errors_since() == []
