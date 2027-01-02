"""#441: real Chromium, production web assets, and a local API fixture."""

import base64
import json
import subprocess
import threading
from http import HTTPStatus
from mimetypes import guess_type
from pathlib import Path
from queue import Queue
from tempfile import gettempdir
from urllib.parse import urlsplit
from urllib.request import urlopen

import pytest
from tests.m307.journey_harness import CATALOG, WORLD, _base
from tests.m383.test_settings_browser import _CDP, _chromium_binary, _wait_for_port
from tests.m440.test_goal_tasks_browser import VIEWPORTS, _button, _enter, _layout, _tab_to
from websockets.datastructures import Headers
from websockets.http11 import Response
from websockets.sync.client import connect
from websockets.sync.server import serve

WEB = Path(__file__).resolve().parents[2] / "backend/app/web"
SHARED = Path("/home/mostdef/vibe/projects/ai-playground/shared/lifesim")
BUBBLE = "#thoughts-bubble"
WISHES = "/characters/1/wishes"
LOAD = f"{WISHES}?authority_epoch=7"
NEXT_LOAD = f"{WISHES}?authority_epoch=8"
ACCEPT = f"{WISHES}/51/accept"
DEFER = f"{WISHES}/53/defer"
JOIN = "/presence/join"
HEARTBEAT = "/presence/heartbeat"
SCENE = "/scene/act"
DETAIL = "/actions/44101"
OFFER = {"wish_id": 51, "status": "proposed", "source_text": "Принести воду",
         "reason": "Хочется пить", "context_revision": 23, "valid_until_game": 1700,
         "available": True}
OFFERS = [
    OFFER,
    {**OFFER, "wish_id": 52, "source_text": "Поработать", "available": False,
     "unavailable_reason": "busy"},
    {**OFFER, "wish_id": 53, "source_text": "Осмотреться"},
    {**OFFER, "wish_id": 54, "source_text": "Лишняя мысль"},
]
ACCEPTED = {"wish_id": 51, "status": "accepted", "task_id": 44101}
AMBIGUOUS = {"ok": False, "reason": "ambiguous", "detail": "Уточните, с кем поговорить",
             "options": ["Иван Кузнец", "Иван Рыбак"]}
COMMAND = "Поговорить с Иван"

PAGE_HTML = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:,">
<link rel="stylesheet" href="/static/style.css">
</head><body><div id="app"></div><div id="toast" class="toast hidden"></div>
<script>
window.__api = __API_DATA__;
window.__calls = [];
window.__held = {};
const fetchAsset = window.fetch.bind(window);
window.fetch = async (input, init) => {
  const url = new URL(typeof input === "string" ? input : input.url, location.href);
  if (url.origin !== location.origin || url.pathname.startsWith("/static/")) {
    return fetchAsset(input, init);
  }
  const method = (init?.method || input.method || "GET").toUpperCase();
  const key = `${method} ${url.pathname}${url.search}`;
  window.__calls.push([method, url.pathname + url.search,
                       init?.body ? JSON.parse(init.body) : null]);
  const reply = window.__api[key] || (
    method === "GET" && /\\/characters\\/[^/]+\\/commands\\/[^/]+$/.test(url.pathname)
      ? {status: 503, body: {detail: "receipt fixture unavailable"}} : null
  );
  if (!reply) {
    console.error("Missing API fixture:", key);
    return new Response('{"detail":"not stubbed"}', {status: 404});
  }
  if (reply.hold) await new Promise(resolve => { window.__held[key] = resolve; });
  return new Response(JSON.stringify(reply.body), {
    status: reply.status, headers: {"content-type": "application/json"},
  });
};
</script>
<script type="module" src="/static/app.js"></script>
</body></html>
"""


def _reply(body, status=200, *, hold=False):
    return {"body": body, "status": status, "hold": hold}


def _world(flag=True, now=1500):
    return {**WORLD, "game_timestamp": now, "presence_authority_enabled": flag}


def _offers(items=OFFERS, now=1500):
    return {"game_timestamp": now, "offers": items}


def _api(flag):
    return {
        **{f"GET {path}": reply for path, reply in _base().items()},
        "GET /world": _reply(_world(flag)),
        # These journeys pin legacy writes or the ON join, not OFF summary
        # delivery. A held return read must not produce a checkpoint.
        "GET /characters/1/return-summary": _reply({
            "state": "first", "boundary": "acknowledged_snapshot",
            "through": 0, "next": 0, "has_more": False, "game_timestamp": 1500,
            "hero": {"alive": True, "location": None},
            "tasks": {"active": [], "planned": [], "completed": []}, "events": [],
        }, hold=True),
        "POST /characters/1/return-checkpoint": _reply({"event_id": 0, "game_timestamp": 1500}),
        f"POST {JOIN}": _reply({"authority_epoch": 7}),
        f"POST {HEARTBEAT}": _reply({"authority_epoch": 7}),
        f"GET {LOAD}": _reply(_offers()),
        f"GET {NEXT_LOAD}": _reply(_offers([{**OFFER, "source_text": "Новая мысль"}])),
        f"POST {ACCEPT}": _reply(ACCEPTED),
        f"POST {DEFER}": _reply({"wish_id": 53, "status": "deferred"}),
        f"GET {DETAIL}": _reply({"id": 44101, "status": "planned"}),
        f"POST {SCENE}": _reply({"ok": True}),
    }


ENTRY_SUFFIX = b""


@pytest.fixture
def open_page(tmp_path):
    chrome = _chromium_binary()
    sockets = Queue()
    html = ""

    def http(connection, request):
        path = urlsplit(request.path).path
        if path == "/ws":
            return None  # Real browser WebSocket; let the API server upgrade.
        if path == "/":
            body, media = html.encode("utf-8"), "text/html; charset=utf-8"
        else:
            asset = (WEB / path.removeprefix("/static/")).resolve()
            if (
                not path.startswith("/static/") or not asset.is_relative_to(WEB)
                or not asset.is_file()
            ):
                return connection.respond(HTTPStatus.NOT_FOUND, "Not found")
            body, media = asset.read_bytes(), guess_type(asset.name)[0]
            if path == "/static/app.js":
                body += ENTRY_SUFFIX
        headers = Headers({"Content-Type": media or "application/octet-stream",
                           "Content-Length": str(len(body)), "Connection": "close"})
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
                    [chrome, "--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
                     "--disable-gpu", "--disable-background-networking", "--no-first-run",
                     "--no-default-browser-check", "--remote-debugging-port=0",
                     f"--user-data-dir={profile}", "about:blank"],
                    stdout=subprocess.DEVNULL, stderr=stderr,
                )
            try:
                port = _wait_for_port(profile / "DevToolsActivePort", process, stderr_path)
                with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as reply:
                    target = next(t for t in json.load(reply) if t["type"] == "page")
                with connect(target["webSocketDebuggerUrl"], open_timeout=5) as socket:
                    page = _CDP(socket)
                    for domain in ("Runtime", "Log"):
                        page.call(f"{domain}.enable")

                    def navigate(width, height, *, flag=True, route="world", overrides=None):
                        nonlocal html
                        data = {**_api(flag), **(overrides or {})}
                        html = PAGE_HTML.replace("__API_DATA__", json.dumps(data))
                        page.call("Emulation.setDeviceMetricsOverride", {
                            "width": width, "height": height, "deviceScaleFactor": 1,
                            "mobile": False,
                        })
                        page.call("Emulation.setEmulatedMedia", {
                            "features": [{"name": "prefers-reduced-motion", "value": "reduce"}],
                        })
                        origin = f"http://127.0.0.1:{server.socket.getsockname()[1]}"
                        page.call("Page.navigate", {"url": f"{origin}/?view3d=0#/{route}"})
                        ready = ".world-shell" if route == "world" else "#scene-act-input"
                        page.wait_js(
                            "document.readyState === 'complete' && "
                            f"!!document.querySelector({ready!r})",
                            timeout=5,
                        )
                        assert page.js("[innerWidth, innerHeight]") == [width, height]
                        assert ["GET", "/auth/me", None] in _calls(page, "/auth/me")
                        return page, sockets

                    yield navigate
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


def _calls(page, path=""):
    return [row for row in page.js("window.__calls") if row[1].startswith(path)]


def _writes(page):
    return [row for row in _calls(page) if row[0] == "POST" and not row[1].startswith("/presence/")]


def _set_reply(page, key, reply):
    page.js(f"void (window.__api[{json.dumps(key)}] = {json.dumps(reply)})")


def _advance(page, ms):
    start = page.js("Date.now()")
    page.call("Emulation.setVirtualTimePolicy", {
        "policy": "pauseIfNetworkFetchesPending", "budget": ms,
    })
    page.wait_js(f"Date.now() >= {start + ms}", timeout=5)
    page.call("Emulation.setVirtualTimePolicy", {"policy": "pause"})


def _offer_is(page, text):
    page.wait_js(f"document.querySelector('.thoughts-text')?.innerText === {json.dumps(text)}",
                 timeout=5)


def _press(page, label, scope=BUBBLE):
    _tab_to(page, _button(label, scope))
    _enter(page)


def _bubble_text(text):
    return f"document.querySelector({BUBBLE!r})?.innerText.includes({json.dumps(text)})"


def _visible_bubble(page, *, anchored, hud_with_marker=False):
    assert page.js(f"""(() => {{
      const all = document.querySelectorAll('.thoughts-bubble');
      const bubble = document.querySelector({BUBBLE!r});
      if (all.length !== 1 || all[0] !== bubble || !bubble.checkVisibility() ||
          bubble.closest('.topbar')) return false;
      const marker = document.querySelector('#player-marker');
      const bounds = bubble.getBoundingClientRect();
      const card = marker?.closest('.map-card')?.getBoundingClientRect();
      return bounds.left >= 0 && bounds.right <= document.documentElement.clientWidth &&
        bounds.top >= 0 && bounds.bottom <= innerHeight &&
        ({str(anchored).lower()}
          ? marker?.contains(bubble) && card && bounds.left >= card.left &&
            bounds.right <= card.right && getComputedStyle(bubble).position === 'absolute'
          : ({str(hud_with_marker).lower()} || !marker) &&
            getComputedStyle(bubble).position === 'fixed');
    }})()"""), "expected one visible marker bubble or fixed HUD, never a topbar duplicate"


def _motion_and_layout(page, width, state):
    _layout(page, BUBBLE, state, width)
    assert page.js("""matchMedia('(prefers-reduced-motion: reduce)').matches &&
      [document.querySelector('#thoughts-bubble'),
       ...document.querySelectorAll('#thoughts-bubble *, .map-card .map-stage, ' +
                                    '.map-card .map-ambient, .map-card .map-ambient *')]
        .every(el => {
          const css = getComputedStyle(el);
          return css.animationName.split(',').every(t => t.trim() === 'none')
            && css.transitionDuration.split(',').every(t => parseFloat(t) === 0);
        })""")


def _undersized_targets(page):
    boxes = page.js("""[...document.querySelectorAll('#thoughts-bubble :is(button,input)')]
      .map(el => {
        const {width, height} = el.getBoundingClientRect();
        return {name: el.innerText || el.getAttribute('aria-label'), width, height,
                font: parseFloat(getComputedStyle(el).fontSize)};
    })""")
    assert boxes
    return [box for box in boxes if box["width"] < 44 or box["height"] < 44 or box["font"] < 11]


def _shot(page, name):
    capture = page.call("Page.captureScreenshot", {"format": "png"})
    data = base64.b64decode(capture["data"])
    filename = f"lifesim-w3-thoughts-{name}.png"
    try:
        SHARED.mkdir(parents=True, exist_ok=True)
        path = SHARED / filename
        path.write_bytes(data)
    except OSError:
        fallback = Path(gettempdir()) / "lifesim-m441-screenshots"
        fallback.mkdir(exist_ok=True)
        path = fallback / filename
        path.write_bytes(data)
    print(f"{path}: {len(data)} bytes")


@pytest.mark.parametrize("width,height", VIEWPORTS)
def test_marker_offers_and_hide_across_poll(open_page, width, height):
    page, _ = open_page(width, height)
    _offer_is(page, OFFER["source_text"])
    # Dismiss the first-run help through its real button so it cannot cover the card.
    _press(page, "Я освоился", "body")
    _visible_bubble(page, anchored=False, hud_with_marker=True)
    _motion_and_layout(page, width, "marker")
    assert not (small := _undersized_targets(page)), small
    assert page.js(_bubble_text("Хочется пить"))
    _tab_to(page, _button("Согласиться", BUBBLE))
    _shot(page, "desktop" if width == 1440 else "mobile")

    for index, title in enumerate(("Поработать", "Осмотреться"), 2):
        _press(page, "Другая мысль")
        _offer_is(page, title)
        assert page.js(_bubble_text(f"{index} из 3"))
        if index == 2:
            assert page.js(f"({_button('Согласиться', BUBBLE)}).disabled")
            assert page.js(f"({_button('Не сейчас', BUBBLE)})?.disabled ?? true")
            assert page.js(_bubble_text("герой занят другим делом"))
    for _ in range(6):
        assert not page.js(_bubble_text("Лишняя мысль"))
        _press(page, "Другая мысль")
    assert _writes(page) == []

    for _ in range(4):
        if page.js(_bubble_text("Осмотреться")):
            break
        _press(page, "Другая мысль")
    _offer_is(page, "Осмотреться")
    _press(page, "Не сейчас")
    page.wait_js(_bubble_text("Отложено"))
    for _ in range(4):
        if page.js(_bubble_text(OFFER["source_text"])):
            break
        _press(page, "Другая мысль")
    _offer_is(page, OFFER["source_text"])
    _press(page, "Согласиться")
    page.wait_js(_bubble_text("ждём выполнения"))
    writes = _writes(page)
    assert [row[:2] for row in writes] == [["POST", DEFER], ["POST", ACCEPT]]
    for _, _, body in writes:
        assert body["authority_epoch"] == 7 and body["idempotency_key"]
    assert writes[1][2]["context_revision"] == 23
    assert [row for row in _calls(page, WISHES) if row[0] == "GET"] == [["GET", LOAD, None]]

    _press(page, "Скрыть")
    assert not page.js("document.querySelector('.thoughts-bubble')")
    _set_reply(page, "GET /world", _reply(_world(now=1520)))
    _set_reply(page, f"GET {LOAD}", _reply(_offers(now=1520)))
    _advance(page, 6000)
    assert _calls(page, LOAD) == [["GET", LOAD, None]] * 2
    assert not page.js("document.querySelector('.thoughts-bubble')")
    assert _writes(page) == writes
    assert page.errors_since() == []


@pytest.mark.parametrize("width,height", VIEWPORTS)
def test_world_without_marker_uses_pill_above_navigation(open_page, width, height):
    catalog = [{**loc, "x": None, "y": None} if loc["id"] == 1 else loc for loc in CATALOG]
    page, _ = open_page(width, height, overrides={"GET /locations": _reply(catalog)})
    _offer_is(page, OFFER["source_text"])
    _press(page, "Я освоился", "body")
    _visible_bubble(page, anchored=False)
    assert page.js("""document.querySelector('#thoughts-bubble').getBoundingClientRect().bottom
      < document.querySelector('.world-pill').getBoundingClientRect().top""")
    _motion_and_layout(page, width, "world pill")
    assert not (small := _undersized_targets(page)), small


@pytest.mark.parametrize("width,height", VIEWPORTS)
def test_hud_own_command_waits_for_grounded_choice(open_page, width, height):
    page, _ = open_page(width, height, overrides={f"POST {SCENE}": _reply(AMBIGUOUS)})
    _offer_is(page, OFFER["source_text"])
    page.js("location.hash = '#/location/1'")
    page.wait_js("!!document.querySelector('#scene-act-input')")
    _advance(page, 6000)  # The next real poll re-parents the bubble to the HUD.
    _visible_bubble(page, anchored=False)
    _motion_and_layout(page, width, "HUD")
    _press(page, "Своя команда")
    assert page.js("document.activeElement.id === 'thoughts-command-input'")
    page.call("Input.insertText", {"text": COMMAND})
    assert page.js("document.querySelector('#thoughts-command-input').value") == COMMAND
    assert _writes(page) == []
    _press(page, "Отправить")
    for option in AMBIGUOUS["options"]:
        page.wait_js(f"!!({_button(option, BUBBLE)})")
    assert page.js(_bubble_text(AMBIGUOUS["detail"]))
    [[method, path, body]] = _writes(page)
    assert (method, path) == ("POST", SCENE)
    assert body == {"text": COMMAND, "expected_epoch": 7,
                    "idempotency_key": body["idempotency_key"]}
    assert body["idempotency_key"]
    _advance(page, 11_000)
    assert _writes(page) == [[method, path, body]]
    assert _calls(page, HEARTBEAT)
    _visible_bubble(page, anchored=False)
    _motion_and_layout(page, width, "ambiguous")
    if width == 390:
        _shot(page, "ambiguous")
    small = _undersized_targets(page)
    _set_reply(page, f"POST {SCENE}", _reply({"ok": True}))
    _press(page, "Иван Рыбак")
    page.wait_js(_bubble_text("Команда отправлена"))
    assert _writes(page) == [[method, path, body],
                            [method, path, {**body, "text": "Поговорить с Иван Рыбак"}]]
    assert page.errors_since() == []
    assert not small, small


def test_reconnect_and_heartbeat_do_not_reload_thoughts(open_page):
    page, sockets = open_page(1440, 900)
    _offer_is(page, OFFER["source_text"])
    sockets.get(timeout=5).close(code=1001, reason="fixture reconnect")
    _advance(page, 4000)
    assert sockets.get(timeout=5).request.path == "/ws"
    _advance(page, 8000)
    assert sockets.empty()
    assert len(_calls(page, JOIN)) == 1
    [[method, path, body]] = _calls(page, HEARTBEAT)
    assert (method, path, body["authority_epoch"]) == ("POST", HEARTBEAT, 7)
    assert _calls(page, WISHES) == [["GET", LOAD, None]]
    _offer_is(page, OFFER["source_text"])
    _visible_bubble(page, anchored=False, hud_with_marker=True)
    assert page.errors_since() == []


@pytest.mark.parametrize("path", [ACCEPT, SCENE], ids=["accept", "own-command"])
def test_late_response_is_discarded_after_authority_loss(open_page, path):
    reply = ACCEPTED if path == ACCEPT else {"ok": True, "task_id": 44101}
    page, _ = open_page(1440, 900, overrides={f"POST {path}": _reply(reply, hold=True)})
    _offer_is(page, OFFER["source_text"])
    if path == ACCEPT:
        _press(page, "Согласиться")
        assert page.js(f"({_button('Согласиться', BUBBLE)}).disabled")
    else:
        _press(page, "Своя команда")
        page.call("Input.insertText", {"text": COMMAND})
        _press(page, "Отправить")
    assert page.js(f"!!window.__held['POST {path}']")
    _set_reply(page, f"POST {HEARTBEAT}", _reply({"detail": "presence_stale"}, 409))
    _advance(page, 11_000)
    assert not page.js("document.querySelector('.thoughts-bubble')")
    assert page.js("document.querySelector('#presence-status').innerText") == (
        "Присутствие: нет связи"
    )
    _set_reply(page, f"POST {JOIN}", _reply({"authority_epoch": 8}))
    _set_reply(page, f"POST {HEARTBEAT}", _reply({"authority_epoch": 8}))
    _advance(page, 10_000)
    _offer_is(page, "Новая мысль")
    fresh = page.js(f"document.querySelector({BUBBLE!r}).innerText")
    page.js(f"window.__held['POST {path}']()")
    _advance(page, 100)
    assert page.js(f"document.querySelector({BUBBLE!r}).innerText") == fresh
    assert _calls(page, DETAIL) == []
    assert [row[:2] for row in _writes(page)] == [["POST", path]]
    assert [row for row in _calls(page, WISHES) if row[0] == "GET"] == [
        ["GET", LOAD, None], ["GET", NEXT_LOAD, None],
    ]
    assert page.errors_since() == []


@pytest.mark.parametrize("width,height", VIEWPORTS)
def test_flag_off_preserves_only_the_legacy_scene_command(open_page, width, height):
    page, _ = open_page(width, height, flag=False, route="location/1")
    _advance(page, 11_000)
    assert not page.js("document.querySelector('.thoughts-bubble')")
    assert not _calls(page, SCENE)
    _tab_to(page, "document.querySelector('#scene-act-input')")
    text = "Поговорить с Фаром"
    page.call("Input.insertText", {"text": text})
    _enter(page)
    page.wait_js("window.__calls.some(([, path]) => path === '/scene/act')")
    _advance(page, 6000)
    assert _calls(page, SCENE) == _writes(page) == [["POST", SCENE, {"text": text}]]
    assert not _calls(page, WISHES) and not _calls(page, "/presence/")
    assert not page.js("document.querySelector('.thoughts-bubble')")
    assert page.errors_since() == []
