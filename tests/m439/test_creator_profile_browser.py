"""#439: exercise both real routes with Chromium; only the HTTP API is stubbed."""

import base64
import json
import os
import re
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import gettempdir
from urllib.request import urlopen

import pytest
from tests.m383.test_settings_browser import _CDP, _chromium_binary, _make_handler, _wait_for_port
from websockets.sync.client import connect

WEB = Path(__file__).resolve().parents[2] / "backend/app/web"
SHARED = Path("/home/mostdef/vibe/projects/ai-playground/shared/lifesim")
VIEWPORTS = [pytest.param(1440, 900, id="desktop"), pytest.param(390, 844, id="mobile")]
PRESETS = "/personality/presets"
OWNER = "/characters/7"
ROSTER = "/characters/by-user/1"
PORTRAIT = "/visual/characters/7/portrait"
ROLES = f"{OWNER}/roles"
DELETE = "/auth/account/delete"
USER = {"id": 1, "username": "tester", "email": "tester@example.test", "role": "player"}
NAME = "Лада Волкова"
BIO = "Училась чинить лодки у деда."
DESCRIPTION = "Любит новые маршруты и тихие вечера."
AXES = {"sociability": 20, "openness": 80, "organization": 45, "ambition": 65}
INTERESTS = ["music", "craft", "learning"]
CATALOG = {
    "system": [{"id": "creator", "axes": AXES, "interests": INTERESTS}],
    "custom": [],
    "interests": [
        {"id": "music", "label": "Музыка"},
        {"id": "craft", "label": "Ремесло"},
        {"id": "learning", "label": "Саморазвитие"},
        {"id": "ski", "label": "Лыжный спорт"},
    ],
}
CHAR = {"id": 7, "name": NAME, "sex": "F", "age": 28, "location_id": 1,
        "is_owner": True, "control_mode": "GUIDED"}
PROFILE = {
    **CHAR, "biography": BIO, "health": {"health": 83}, "needs": {"energy": 71},
    "balance": 12, "personality": {"description": DESCRIPTION, "axes": AXES,
                                  "interests": ["craft"]},
}
ROLE = {"id": "craft", "title": "Мастер по лодкам", "reason": "Работает в мастерской"}
SAVED_NAME = "Островной мастер"
SAVED_AXES = {**AXES, "sociability": 100}
SAVED = {"name": SAVED_NAME, "axes": SAVED_AXES, "interests": INTERESTS}
DOWN = (503, {"detail": "unavailable"})
NAME_FIELD = 'input[placeholder="Имя Фамилия"]'
BIO_FIELD = 'textarea[placeholder="Биография (необязательно)"]'
SAVE_FIELD = 'input[aria-label="Название пресета"]'
DELETE_FIELD = '.danger-zone input[aria-label="Подтверждение: имя аккаунта"]'
CARD = ".creator-field:has(input[type=range])"
SUMMARY = "details.profile-axes > summary"

HTML = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:,">
<link rel="stylesheet" href="/static/style.css">
<title>ВЛ1: Рейнеке — #439</title></head>
<body><div id="app"></div><div id="toast" class="toast hidden"></div>
<script>
window.responses = __API_DATA__;
window.requests = [];
const realFetch = window.fetch.bind(window);
window.fetch = async (input, init) => {
  const url = new URL(typeof input === "string" ? input : input.url, location.href);
  if (url.origin !== location.origin || url.pathname.startsWith("/static/")) {
    return realFetch(input, init);
  }
  const method = (init?.method || input.method || "GET").toUpperCase();
  const body = init?.body ? JSON.parse(init.body) : null;
  const path = url.pathname;
  window.requests.push([method, path, body]);
  let [status, data, mime] = window.responses[`${method} ${path}`]
    || [404, {detail: "not stubbed"}];
  if (method === "POST" && path === "/auth/account/delete" && body.confirm !== "tester") {
    [status, data] = [409, {detail: "confirm does not match username"}];
  }
  if (method === "POST" && status === 200 &&
      ["/auth/logout", "/auth/account/delete"].includes(path)) {
    window.responses["GET /auth/me"] = [401, {detail: "unauthenticated"}];
  }
  return new Response(mime ? data : JSON.stringify(data), {
    status, headers: {"content-type": mime || "application/json"},
  });
};
</script>
<script type="module" src="/static/app.js"></script>
</body></html>
"""


@pytest.fixture
def open_route(tmp_path):
    chrome = _chromium_binary()  # PATH, then sandbox binary; missing is a failure.
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(WEB, tmp_path))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    profile, log = tmp_path / "chrome", tmp_path / "chrome.stderr.log"
    process = None
    try:
        with log.open("wb") as stderr:
            process = subprocess.Popen(
                [chrome, "--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
                 "--disable-gpu", "--disable-background-networking", "--no-first-run",
                 "--no-default-browser-check", "--remote-debugging-port=0",
                 f"--user-data-dir={profile}", "about:blank"],
                stdout=subprocess.DEVNULL, stderr=stderr,
            )
        port = _wait_for_port(profile / "DevToolsActivePort", process, log)
        with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as response:
            target = next(item for item in json.load(response) if item["type"] == "page")
        with connect(target["webSocketDebuggerUrl"], open_timeout=5) as socket:
            page = _CDP(socket)
            page.call("Runtime.enable")
            page.call("Log.enable")

            def navigate(route, width, height, api, ready):
                html = HTML.replace("__API_DATA__", json.dumps(api))
                (tmp_path / "index.html").write_text(html, encoding="utf-8")
                page.call("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False,
                })
                origin = f"http://127.0.0.1:{server.server_port}"
                page.call("Page.navigate", {"url": f"{origin}/#/{route}"})
                page.wait_js(f"document.readyState === 'complete' && !!({ready})", timeout=5)
                assert page.js("location.hash") == f"#/{route}"
                assert page.js("[innerWidth, innerHeight]") == [width, height]
                assert page.js("requests.slice(0, 2)") == [_get("/auth/me"), _get(ROSTER)]
                return page

            yield navigate
    finally:
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _api(roster, **extra):
    return {
        "GET /auth/me": (200, USER),
        f"GET {ROSTER}": (200, roster),
        f"GET {PRESETS}": (200, CATALOG),
        "GET /world": (200, {"game_timestamp": 600}),
        "GET /locations/1": (200, {"id": 1, "name": "Причал"}),
        "GET /visual/references": (200, []),
        f"GET {OWNER}/desire": (200, {"desire": None}),
        f"GET {ROLES}": (200, {"roles": [ROLE]}),
        **extra,
    }


def _get(path):
    return ["GET", path, None]


def _writes(page):
    return page.js("requests.filter(([method]) => method !== 'GET')")


def _q(selector):
    return f"document.querySelector({json.dumps(selector)})"


def _button(label, scope="#app"):
    return (f"[...document.querySelectorAll({json.dumps(scope + ' button')})]"
            f".find(el => el.innerText.trim() === {json.dumps(label)})")


def _text(page, selector):
    return page.js(f"{_q(selector)}?.innerText.trim()")


def _wait_text(page, selector, text):
    page.wait_js(f"{_q(selector)}?.innerText.includes({json.dumps(text)})", timeout=5)


def _tab_to(page, target, *, unobscured=False):
    for _ in range(90):
        page.press("Tab", "Tab", 9)
        if page.js(f"document.activeElement === ({target})"):
            break
    else:
        pytest.fail(f"Tab never reached {target}")
    focus = page.js("""(() => {
      const el = document.activeElement, css = getComputedStyle(el);
      return [el.matches(':focus-visible'), css.outlineStyle,
              parseFloat(css.outlineWidth), css.outlineColor];
    })()""")
    visible, style, width, color = focus
    assert visible and style not in ("none", "hidden") and width > 0, (target, focus)
    assert color not in ("transparent", "rgba(0, 0, 0, 0)"), (target, focus)
    if unobscured:
        # Native Tab must scroll the target into view without a dock hiding any of it.
        hit = page.js("""(() => {
          const el = document.activeElement, r = el.getBoundingClientRect();
          return [r.top + 2, (r.top + r.bottom) / 2, r.bottom - 2].every(y =>
            el.contains(document.elementFromPoint((r.left + r.right) / 2, y)));
        })()""")
        assert hit, f"Focused control outside the viewport or covered: {target}"


def _key(page, key):
    if key == "Space":
        page.press(" ", "Space", 32)
    else:
        params = {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13}
        page.call("Input.dispatchKeyEvent", dict(params, type="keyDown", text="\r"))
        page.call("Input.dispatchKeyEvent", dict(params, type="keyUp"))


def _type(page, target, text):
    # Focus only for text entry; keyboard activation and navigation are tested separately.
    page.js(f"({target}).focus(); ({target}).select()")
    page.call("Input.insertText", {"text": text})
    assert page.js(f"({target}).value") == text


def _layout(page, shell, state):
    dimensions = page.js(
        "[document.documentElement.scrollWidth, document.documentElement.clientWidth,"
        " document.body.scrollWidth]"
    )
    fonts = page.js(f"""[...document.querySelectorAll({json.dumps(shell + ' *')})]
      .filter(el => el.checkVisibility({{visibilityProperty: true}})
        && (el.matches('input[placeholder], select, textarea')
          || [...el.childNodes].some(n => n.nodeType === Node.TEXT_NODE && n.data.trim())))
      .map(el => parseFloat(getComputedStyle(el).fontSize))""")
    errors = page.errors_since()
    root, client, body = dimensions
    print(f"{state} {client}px: root/client/body={dimensions}, "
          f"min text={min(fonts, default=0)}px, console errors={len(errors)}")
    assert root == client and body <= client, (state, dimensions)
    assert fonts and min(fonts) >= 11, (state, fonts)
    assert errors == [], (state, errors)


def _small_targets(page, selector):
    boxes = page.js(f"""[...document.querySelectorAll({json.dumps(selector)})].map(el => {{
      const {{width, height}} = el.getBoundingClientRect();
      return [el.innerText.trim() || el.getAttribute('aria-label') ||
        el.parentElement.innerText.trim(), width, height];
    }})""")
    assert boxes, selector
    return [box for box in boxes if min(box[1:]) < 44]


def _no_modes(page):
    text = page.js("""[document.getElementById('app').textContent,
      ...[...document.querySelectorAll('option, [value]')].map(el => el.value)].join(' ')""")
    assert not re.search(r"\b(?:AUTONOMOUS|GUIDED|DIRECT)\b", text)


def _shot(page, name):
    page.js("window.scrollTo(0, 0)")
    size = page.call("Page.getLayoutMetrics")["cssContentSize"]
    png = page.call("Page.captureScreenshot", {
        "format": "png", "captureBeyondViewport": True,
        "clip": {"x": 0, "y": 0, "width": page.js("innerWidth"), "height": size["height"],
                 "scale": 1},
    })
    data = base64.b64decode(png["data"])
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    filename = f"lifesim-w3-{name}.png"
    path = Path(os.environ.get("M439_SCREENSHOT_DIR", SHARED)) / filename
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    except OSError:
        path = Path(gettempdir()) / "lifesim-m439-screenshots" / filename
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
    print(f"{path}: {path.stat().st_size} bytes")


@pytest.mark.parametrize("width,height", VIEWPORTS)
def test_creator_in_chromium(open_route, width, height):
    preset, save = _button("Творец", CARD), _button("Сохранить пресет", CARD)
    confirm = _button("Появиться на острове", ".creator-confirm")
    logout = _button("Вернуться ко входу", ".creator-confirm")
    retry = _button("Перечитать", ".creator-confirm")
    mobile = width == 390
    api = _api([], **{
        f"POST {PRESETS}": (201, {"id": "island", **SAVED}),
        "POST /characters": (200, {"character": None, "clarification": "Уточните имя"}),
        f"GET {OWNER}": DOWN,
        "POST /auth/logout": (200, {"ok": True}),
    })
    page = open_route("create", width, height, api, _q(NAME_FIELD))
    assert page.js("requests").count(_get(PRESETS)) == 1
    page.wait_js(f"!!({preset})", timeout=5)
    assert "Пресеты загружены." in _text(page, CARD)
    assert "черновик" in _text(page, ".creator-hero").casefold().splitlines()
    assert page.js(f"""[...document.querySelectorAll('{CARD} input[type=range]')]
      .map(el => el.labels[0].innerText.trim())""") == [
        "Общительность", "Открытость", "Организованность", "Амбициозность",
    ]
    assert page.js(f"""[...document.querySelectorAll('{CARD} input[type=checkbox]')]
      .map(el => el.labels[0].innerText.trim())""") == [
        item["label"] for item in CATALOG["interests"]
    ]
    _layout(page, ".creator-shell", "creator")
    _shot(page, "create-mobile" if mobile else "create-desktop")

    _tab_to(page, preset, unobscured=mobile)
    _key(page, "Space")
    ranges = f"{CARD} input[type=range]"
    assert page.js(f"[...document.querySelectorAll('{ranges}')].map(el => +el.value)") == list(
        AXES.values()
    )
    assert page.js(f"""[...document.querySelectorAll('{CARD} input:checked')]
      .map(el => el.labels[0].innerText.trim())""") == ["Музыка", "Ремесло", "Саморазвитие"]
    initial = ("предпочитает уединение и редкие контакты; открыт новому опыту и переменам; "
               "сочетает план и импровизацию; умеренно настойчив в своих целях. "
               "Интересы: Музыка, Ремесло, Саморазвитие.")
    assert initial in _text(page, CARD)
    assert _writes(page) == []
    _tab_to(page, _q(ranges), unobscured=mobile)
    page.press("End", "End", 35)
    edited = initial.replace("предпочитает уединение и редкие контакты",
                             "тянется к людям и активному общению")
    assert edited in _text(page, CARD)
    fourth = f"[...document.querySelectorAll('{CARD} input[type=checkbox]')].at(-1)"
    _tab_to(page, fourth, unobscured=mobile)
    _key(page, "Space")
    assert page.js(f"({fourth}).checked") is False
    assert "Можно выбрать не более трёх интересов." in _text(page, CARD)
    assert edited in _text(page, CARD) and _writes(page) == []

    _tab_to(page, _q(SAVE_FIELD), unobscured=mobile)
    _type(page, _q(SAVE_FIELD), f"  {SAVED_NAME}  ")
    _tab_to(page, save, unobscured=mobile)
    _key(page, "Enter")
    page.wait_js(f"!!({_button(SAVED_NAME, CARD)})", timeout=5)
    save_request = ["POST", PRESETS, SAVED]
    assert _writes(page) == [save_request]
    if mobile:
        _tab_to(page, preset, unobscured=True)
        _key(page, "Enter")
        assert initial in _text(page, CARD)

    _type(page, _q(NAME_FIELD), "   ")
    _tab_to(page, confirm, unobscured=mobile)
    _key(page, "Enter")
    _wait_text(page, ".creator-confirm", "Введите имя персонажа")
    assert _writes(page) == [save_request]

    _type(page, _q(NAME_FIELD), f"  {NAME}  ")
    _type(page, _q(BIO_FIELD), BIO)
    _tab_to(page, confirm, unobscured=mobile)
    before = len(page.js("requests"))
    _key(page, "Space")
    _wait_text(page, ".creator-confirm", "Персонаж не создан")
    assert "Черновик сохранён" in _text(page, ".creator-confirm")
    assert page.js("location.hash") == "#/create"
    assert page.js(f"[{_q(NAME_FIELD)}.value, {_q(BIO_FIELD)}.value, ({confirm}).disabled]") == [
        f"  {NAME}  ", BIO, False,
    ]
    assert (initial if mobile else edited) in _text(page, CARD)
    request = ["POST", "/characters", {
        "name": NAME, "sex": "F", "age": 28, "biography": BIO, "outfit_mode": "auto",
        "personality": {"preset": "creator"} if mobile else {
            "axes": SAVED_AXES, "interests": INTERESTS,
        },
    }]
    assert page.js(f"requests.slice({before})") == [request]
    _layout(page, ".creator-shell", "creator clarification")
    if mobile:
        _shot(page, "create-clarification")

    page.js(f"responses['POST /characters'] = {json.dumps([201, CHAR])}")
    # Start before the last focusable control rather than tabbing out of the page.
    page.js(f"{_q(BIO_FIELD)}.focus()")
    _tab_to(page, confirm, unobscured=mobile)
    _key(page, "Enter")
    _wait_text(page, ".creator-confirm", "Персонаж создан на острове")
    assert page.js(f"({confirm}).disabled") is True
    assert page.js(f"requests.slice({before})") == [request, request, _get(OWNER)]
    _tab_to(page, retry, unobscured=mobile)
    _key(page, "Space")
    _wait_text(page, ".creator-confirm", "Персонаж уже создан — повторите чтение")
    assert page.js(f"({confirm}).disabled") is True
    assert page.js(f"requests.slice({before})") == [request, request, _get(OWNER), _get(OWNER)]
    _layout(page, ".creator-shell", "creator accepted, GET retry failed")
    small_targets = _small_targets(page, f"{CARD} > .creator-tag-row > .creator-tag, "
                                   f"{ranges}, {CARD} button, {SAVE_FIELD}, "
                                   ".creator-confirm button")

    _tab_to(page, logout, unobscured=mobile)
    before_logout = len(page.js("requests"))
    _key(page, "Enter")
    page.wait_js("location.hash === '#/login' && !!document.querySelector('.landing-shell')",
                 timeout=5)
    assert _writes(page) == [save_request, request, request, ["POST", "/auth/logout", {}]]
    assert page.js(f"requests.slice({before_logout})") == [
        ["POST", "/auth/logout", {}], _get("/auth/me"),
    ]
    assert not page.js(f"!!{_q(NAME_FIELD)}")
    assert page.errors_since() == []
    assert not small_targets, small_targets


def _profile_api(*, missing="personality", failed=None):
    owner = PROFILE if not failed else {**PROFILE, "health": {}, "needs": {"energy": None},
                                        "balance": None}
    # Omit exactly one owner field, never location, to exercise each hydration trigger.
    roster = {key: value for key, value in owner.items() if key != missing}
    file = "/visual/assets/portrait-test/file"
    silhouette = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="300" height="180">'
        '<rect width="300" height="180" fill="#d9c5a5"/>'
        '<circle cx="150" cy="63" r="31" fill="#856c52"/>'
        '<ellipse cx="150" cy="170" rx="66" ry="64" fill="#856c52"/></svg>'
    )
    return _api([roster], **{
        f"GET {OWNER}": (200, owner),
        f"GET {PORTRAIT}": DOWN if failed == PORTRAIT else (200, {"id": "portrait-test"}),
        f"GET {file}": (200, silhouette, "image/svg+xml"),
        f"GET {ROLES}": DOWN if failed == ROLES else (200, {"roles": [ROLE]}),
        f"POST {DELETE}": (200, {"ok": True}),
    })


def _read_only_profile(page):
    assert page.js(f"!!{_q(SUMMARY)}"), "Missing read-only personality axes"
    _wait_text(page, ".profile-interests", "Ремесло")
    assert _text(page, ".profile-name") == NAME
    assert _text(page, ".profile-personality-desc") == DESCRIPTION
    assert _text(page, ".profile-interests") == "Интересы: Ремесло"
    assert _text(page, ".profile-biography") == BIO
    vector = _text(page, ".profile-lifevector")
    assert vector.startswith(f"Жизненный вектор: {DESCRIPTION}")
    assert page.js("""!document.querySelector('.profile-personality-desc')
      .closest('.panel').querySelector('input,textarea,select,button,[contenteditable]')""")
    _no_modes(page)
    assert _writes(page) == []
    return vector


@pytest.mark.parametrize("width,height", VIEWPORTS)
def test_profile_in_chromium(open_route, width, height):
    page = open_route("profile", width, height, _profile_api(), _q(".profile-shell"))
    assert page.js("requests").count(_get(OWNER)) == 1
    _wait_text(page, ".profile-rolelist", ROLE["reason"])
    page.wait_js("document.querySelector('.portrait-img')?.naturalWidth > 0", timeout=5)
    vector = _read_only_profile(page)
    assert all(text in vector for text in ("энергия 71", "здоровье 83", ROLE["title"]))
    assert page.js("""[...document.querySelectorAll(
      '.profile-hero .profile-name, .profile-side h2')].map(el => el.innerText)""") == [
        NAME, "Характер", "Основное", "Текущая ситуация", "Желание", "Роли", "Одежда", "Аккаунт",
    ]
    assert page.js("""(() => {
      const hero = document.querySelector('.profile-hero').getBoundingClientRect();
      const cards = [...document.querySelectorAll('.profile-side > .panel')]
        .map(el => el.getBoundingClientRect());
      return (hero.right <= cards[0].left || hero.bottom <= cards[0].top)
        && cards.slice(1).every((card, i) => card.top >= cards[i].bottom);
    })()""")
    _layout(page, ".profile-shell", "profile")
    _shot(page, "profile-mobile" if width == 390 else "profile-desktop")
    assert not (small_targets := _small_targets(page, SUMMARY)), small_targets
    assert page.js("document.querySelector('details.profile-axes').open") is False
    _tab_to(page, _q(SUMMARY))
    _key(page, "Space")
    assert page.js("""[...document.querySelectorAll('details.profile-axes[open] .profile-row')]
      .map(el => [...el.children].map(c => c.innerText))""") == [
        ["Общительность", "20"], ["Открытость", "80"],
        ["Организованность", "45"], ["Амбициозность", "65"],
    ]
    _layout(page, ".profile-shell", "profile axes expanded")
    assert _writes(page) == []

    # The API rejects a blank or wrong confirmation; navigating away must not
    # replay a previously typed matching username from the new, blank control.
    remove = _button("Удалить аккаунт", ".danger-zone")
    _type(page, _q(DELETE_FIELD), "wrong-user")
    _tab_to(page, remove)
    _key(page, "Enter")
    _wait_text(page, "#toast", "confirm does not match username")
    assert page.js("location.hash") == "#/profile"
    _type(page, _q(DELETE_FIELD), USER["username"])
    _tab_to(page, _q('.profile-shell a[href="#/settings"]'))
    _key(page, "Enter")
    page.wait_js("location.hash === '#/settings' && !!document.querySelector('.settings-shell')",
                 timeout=5)
    _tab_to(page, _button("Профиль", ".topbar"))
    _key(page, "Enter")
    page.wait_js(f"location.hash === '#/profile' && !!{_q(DELETE_FIELD)}", timeout=5)
    assert page.js(f"{_q(DELETE_FIELD)}.value") == ""
    _tab_to(page, remove)
    _key(page, "Space")
    assert page.js("location.hash") == "#/profile"
    assert _writes(page) == [
        ["POST", DELETE, {"confirm": "wrong-user"}], ["POST", DELETE, {"confirm": ""}],
    ]
    _type(page, _q(DELETE_FIELD), USER["username"])
    _tab_to(page, remove)
    _key(page, "Enter")
    page.wait_js("location.hash === '#/login' && !!document.querySelector('.landing-shell')",
                 timeout=5)
    assert _writes(page) == [
        ["POST", DELETE, {"confirm": "wrong-user"}], ["POST", DELETE, {"confirm": ""}],
        ["POST", DELETE, {"confirm": USER["username"]}],
    ]
    assert page.errors_since() == []


@pytest.mark.parametrize("failed", [PORTRAIT, ROLES], ids=["portrait", "roles"])
def test_profile_isolates_failed_read_in_chromium(open_route, failed):
    missing = "biography" if failed == PORTRAIT else "needs"
    page = open_route("profile", 390, 844, _profile_api(missing=missing, failed=failed),
                      _q(".profile-shell"))
    assert page.js("requests").count(_get(OWNER)) == 1
    if failed == PORTRAIT:
        _wait_text(page, ".portrait-status", "Портрет-сервис недоступен")
        assert not page.js("!!document.querySelector('.portrait-img')")
        _wait_text(page, ".profile-rolelist", ROLE["title"])
    else:
        _wait_text(page, ".profile-roles", "Роли: недоступны")
        page.wait_js("document.querySelector('.portrait-img')?.naturalWidth > 0", timeout=5)
    vector = _read_only_profile(page)
    assert (ROLE["title"] in vector) == (failed == PORTRAIT)
    assert not re.search(r"(?:энергия|здоровье|стресс)\s+0\b", vector)
    assert page.js("""[...document.querySelectorAll('.profile-stat .row')]
      .map(el => [...el.children].map(c => c.innerText))""") == [
        ["Здоровье", "—"], ["Энергия", "—"], ["Деньги", "—"],
    ]
    assert all(_get(path) in page.js("requests") for path in (OWNER, PORTRAIT, ROLES))
    _layout(page, ".profile-shell", f"profile {failed.rsplit('/', 1)[-1]} fallback")
    if failed == PORTRAIT:
        _shot(page, "profile-fallback")
