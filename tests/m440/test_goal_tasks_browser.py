"""#440 acceptance in real Chromium: route, layout and keyboard with a stubbed API."""

import base64
import json
import re
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import gettempdir
from urllib.request import urlopen

import pytest
from tests.m383.test_settings_browser import (
    _CDP,
    _chromium_binary,
    _make_handler,
    _wait_for_port,
)
from websockets.sync.client import connect

WEB = Path(__file__).resolve().parents[2] / "backend/app/web"
SHARED = Path("/home/mostdef/vibe/projects/ai-playground/shared/lifesim")
VIEWPORTS = [pytest.param(1440, 900, id="desktop"), pytest.param(390, 844, id="mobile")]
GOAL_TARGETS = ".topbar .tabs button, .desire-shell button, .desire-shell a"
TASK_TARGETS = ".topbar .tabs button, .tasks-shell a, .tasks-shell button"
DESIRE = "/characters/7/desire"
INTERPRET = f"{DESIRE}/interpret"
OPPORTUNITIES = f"{DESIRE}/opportunities"
TASKS = "/characters/7/tasks"
CHIP = "Хочу открыть своё дело"
TOPIC = "Дело и достаток"
DRAFT = "Хочу чинить лодки и жить этим"
OLD_GOAL = {"source_text": "Познакомиться с соседями", "status": "active"}
NEAR_GOAL = {"source_text": "Найти материалы для ремонта", "status": "active"}
OPPORTUNITY = {"title": "Заказ в мастерской", "reason": "Нужен ремонт", "link": "#/career"}

PAGE_HTML = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:,">
<link rel="stylesheet" href="/static/style.css">
<title>ВЛ1: Рейнеке — #440</title></head>
<body><div id="app"></div><div id="toast" class="toast hidden"></div>
<script>
window.__responses = __API_DATA__;
window.__net = [];
const realFetch = window.fetch.bind(window);
window.fetch = async (input, init) => {
  const url = new URL(typeof input === "string" ? input : input.url, location.href);
  if (url.origin !== location.origin || url.pathname.startsWith("/static/")) {
    return realFetch(input, init);
  }
  const method = (init?.method || input.method || "GET").toUpperCase();
  const path = url.pathname;
  const key = `${method} ${path}`;
  window.__net.push([method, path, init?.body ? JSON.parse(init.body) : null]);
  const [status, data] = window.__responses[key] || [404, {detail: "not stubbed"}];
  return new Response(JSON.stringify(data), {
    status, headers: {"content-type": "application/json"},
  });
};
</script>
<script type="module" src="/static/app.js"></script>
</body></html>
"""


def _task(task_id, kind, status, **fields):
    return {"id": task_id, "task_type": kind, "status": status, **fields}


def _api_data(desire, marker, *, unavailable=False, clarification=False):
    char = {"id": 7, "name": "Тестер", "control_mode": "AUTONOMOUS",
            "location_id": 7, "money": 100, "needs": {}, "is_owner": False}
    interpretation = {"title_ru": TOPIC}
    if marker is not None:
        interpretation["interpreted_by"] = marker
    data = {
        "GET /auth/me": (200, {"id": 1, "username": "tester", "role": "player"}),
        "GET /characters/by-user/1": (200, [char]),
        "GET /characters/7": (200, char),
        "GET /locations": (200, [{"id": 7, "name": "Причал", "type": "pier", "x": 120, "y": 80}]),
        # The estimate has already passed according to the world clock; the
        # task remains active because there is no server completion record.
        "GET /world": (200, {"game_timestamp": 1511}),
        "GET /weather": (200, None),
        "GET /world/events": (200, []),
        f"GET {TASKS}": (200, {
            "active": [
                _task(55, "DRINK", "queued"),
                _task(44, "SOCIALIZE", "STARTED"),
                _task(41, "WORK", "active", source="player", ends_at=1510,
                      parameters={"reason": "Починить лодку", "location_id": 7}),
            ],
            "planned": [_task(42, "SLEEP", "planned")],
            "recent_terminal": [
                _task(38, "BUY_ITEM", "failed", completed_at=1503,
                      parameters={"reason": "Не хватает монет"}),
                _task(36, "CONSTRUCT", "cancelled", completed_at=1502),
                _task(37, "EAT", "completed", completed_at=1501),
            ],
        }),
        "GET /characters/7/goals": (200, [NEAR_GOAL]),
        f"GET {OPPORTUNITIES}": ((503, {"detail": "unavailable"}) if unavailable else
                                 (200, {"desire": desire, "opportunities": [OPPORTUNITY]})),
        f"POST {INTERPRET}": (200, {"catalog_key": "enterprise",
                                   "interpretation": interpretation}),
    }
    if clarification:
        data[f"POST {DESIRE}"] = (200, {"desire": None, "catalog_key": None,
                                       "clarification": "Уточните новую цель"})
    return data


@pytest.fixture
def open_screen(tmp_path):
    """Same local HTTP / DevToolsActivePort / synchronous CDP path as #383."""
    chrome = _chromium_binary()
    webroot = tmp_path / "web"
    webroot.mkdir()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(WEB, webroot))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    profile = tmp_path / "chrome"
    stderr_path = tmp_path / "chrome.stderr.log"
    process = None
    try:
        with stderr_path.open("wb") as stderr:
            process = subprocess.Popen(
                [chrome, "--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
                 "--disable-gpu", "--disable-background-networking", "--no-first-run",
                 "--no-default-browser-check", "--remote-debugging-port=0",
                 f"--user-data-dir={profile}", "about:blank"],
                stdout=subprocess.DEVNULL, stderr=stderr,
            )
        port = _wait_for_port(profile / "DevToolsActivePort", process, stderr_path)
        with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as response:
            target = next(t for t in json.load(response) if t["type"] == "page")
        with connect(target["webSocketDebuggerUrl"], open_timeout=5) as socket:
            page = _CDP(socket)
            page.call("Runtime.enable")
            page.call("Log.enable")

            def navigate(screen, width, height, responses, ready):
                html = PAGE_HTML.replace("__API_DATA__", json.dumps(responses))
                (webroot / "index.html").write_text(html, encoding="utf-8")
                page.call("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False,
                })
                origin = f"http://127.0.0.1:{server.server_port}"
                page.call("Page.navigate", {"url": f"{origin}/#/{screen}"})
                page.wait_js(
                    f"document.readyState === 'complete' && !!document.querySelector({ready!r})",
                    timeout=5,
                )
                assert page.js("location.hash") == f"#/{screen}"
                assert page.js("[innerWidth, innerHeight]") == [width, height]
                assert ["GET", "/auth/me", None] in page.js("window.__net")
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


def _text(page, selector):
    return page.js(f"document.querySelector({selector!r})?.innerText.trim()")


def _button(label, scope):
    return (f"[...document.querySelectorAll({(scope + ' button')!r})]"
            f".find(el => el.innerText.trim() === {json.dumps(label)})")


def _tab_to(page, target):
    # CDP Tab follows the actual tab order, including the game's top bar.
    for _ in range(45):
        page.press("Tab", "Tab", 9)
        if page.js(f"document.activeElement === ({target})"):
            break
    else:
        pytest.fail(f"Tab never reached {target}")
    focus = page.js("""(() => {
      const el = document.activeElement, css = getComputedStyle(el);
      return {visible: el.matches(':focus-visible'), style: css.outlineStyle,
              width: parseFloat(css.outlineWidth), color: css.outlineColor};
    })()""")
    assert focus["visible"] and focus["style"] not in ("none", "hidden"), (target, focus)
    assert focus["width"] > 0 and focus["color"] not in ("transparent", "rgba(0, 0, 0, 0)")


def _targets(page, selector):
    boxes = page.js(f"""[...document.querySelectorAll({selector!r})].map(el => {{
      const {{x, y, width, height}} = el.getBoundingClientRect();
      const matched = {selector!r}.split(', ').find(s => el.matches(s));
      return {{selector: matched, label: el.innerText, x, y, width, height}};
    }})""")
    assert boxes, selector
    undersized = [b for b in boxes if not (b["width"] >= 44 and b["height"] >= 44)]
    assert not undersized, undersized


def _enter(page):
    # Enter activation includes the native character event; unlike an anchor,
    # a Chromium button does not activate on bare rawKeyDown.
    params = {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13}
    page.call("Input.dispatchKeyEvent", dict(params, type="keyDown", text="\r"))
    page.call("Input.dispatchKeyEvent", dict(params, type="keyUp"))


def _layout(page, shell, state, width):
    dimensions = page.js(
        "({root: document.documentElement.scrollWidth,"
        " client: document.documentElement.clientWidth, body: document.body.scrollWidth})"
    )
    assert dimensions["root"] == dimensions["client"], (state, dimensions)
    assert dimensions["body"] <= dimensions["client"], (state, dimensions)
    # Check every rendered text owner within the screen (not the older global chrome).
    fonts = page.js(f"""[...document.querySelectorAll({(shell + ' *')!r})]
      .filter(el => el.checkVisibility({{visibilityProperty: true}})
        && [...el.childNodes].some(n => n.nodeType === Node.TEXT_NODE && n.data.trim()))
      .map(el => parseFloat(getComputedStyle(el).fontSize))""")
    assert fonts and min(fonts) >= 11, (state, fonts)
    errors = page.errors_since()
    assert errors == [], (state, errors)
    print(f"{state} {width}px: {dimensions}; min text={min(fonts)}px; console errors={len(errors)}")


def _write_screenshot(filename, data):
    try:
        SHARED.mkdir(parents=True, exist_ok=True)
        (SHARED / filename).write_bytes(data)
    except OSError:
        # CI runners have no writable /home/mostdef; keep the screenshots in temp.
        fallback = Path(gettempdir()) / "lifesim-m440-screenshots"
        fallback.mkdir(exist_ok=True)
        (fallback / filename).write_bytes(data)


def _shot(page, name):
    # Full content (including below-the-fold mobile sections), at the tested width.
    page.js("window.scrollTo(0, 0)")
    size = page.call("Page.getLayoutMetrics")["cssContentSize"]
    png = page.call("Page.captureScreenshot", {
        "format": "png", "captureBeyondViewport": True,
        "clip": {"x": 0, "y": 0, "width": page.js("innerWidth"), "height": size["height"],
                 "scale": 1},
    })
    _write_screenshot(f"lifesim-w3-{name}.png", base64.b64decode(png["data"]))


def _writes(page):
    return page.js("window.__net.filter(([method]) => !['GET', 'HEAD'].includes(method))")


def _no_modes(page):
    assert page.js("""(() => {
      const mode = /\\b(AUTONOMOUS|GUIDED|DIRECT)\\b/;
      return !mode.test(document.getElementById('app').textContent)
        && [...document.querySelectorAll('option, [value]')]
              .every(el => !mode.test(el.value || el.getAttribute('value') || ''));
    })()""")


@pytest.mark.parametrize("width,height", VIEWPORTS)
@pytest.mark.parametrize("marker", [None, "llm", "LLM"], ids=["catalog", "llm", "other-marker"])
def test_goal_in_chromium(open_screen, width, height, marker):
    page = open_screen("desire", width, height, _api_data(None, marker), "#desire-editor")
    assert "Свободный запрос" in _text(page, "#desire-editor")
    assert page.js("""(() => {
      const el = document.querySelector('#desire-editor textarea');
      const r = el.getBoundingClientRect();
      return el.checkVisibility({visibilityProperty: true, opacityProperty: true})
        && !el.disabled && !el.readOnly && r.width >= 44 && r.height >= 44
        && r.top >= 0 && r.bottom <= innerHeight;
    })()""")
    assert "Ноль целей — нормально" in (_text(page, "#desire-empty") or "")
    _no_modes(page)
    _layout(page, ".desire-shell", "goal editor", width)
    _targets(page, GOAL_TARGETS)
    if marker is None:
        _shot(page, "goal-desktop" if width == 1440 else "goal-mobile")

    chip = _button(CHIP, "#desire-chips")
    _tab_to(page, chip)
    page.press(" ", "Space", 32)
    assert page.js("document.querySelector('textarea').value") == CHIP
    assert _writes(page) == []
    assert _text(page, "#desire-confirm") is None

    _tab_to(page, "document.querySelector('#desire-submit')")
    _enter(page)
    page.wait_js("!!document.querySelector('#desire-confirm')", timeout=5)
    preview = _text(page, "#desire-confirm")
    assert CHIP in preview and TOPIC in preview and "Интерпретация · не факт" in preview
    assert _text(page, "#desire-confirm .desire-attr-chip") == (
        "LLM" if marker == "llm" else "Разбор по каталогу"
    )
    assert ("Без LLM · доступен каталог" in preview) == (marker != "llm")
    assert _writes(page) == [["POST", INTERPRET, {"text": CHIP}]]
    assert _text(page, "#desire-active") is _text(page, "#desire-accepted") is None
    _no_modes(page)
    _layout(page, ".desire-shell", "goal preview", width)
    _targets(page, GOAL_TARGETS)


@pytest.mark.parametrize("width,height", VIEWPORTS)
def test_tasks_in_chromium(open_screen, width, height):
    page = open_screen("tasks", width, height, _api_data(OLD_GOAL, None), "#tasks-active")
    assert page.js("""(() => {
      const current = document.querySelector('#tasks-active');
      const top = current.getBoundingClientRect().top;
      return current.checkVisibility() && top >= 0 && top < innerHeight
        && [...document.querySelectorAll('.tasks-shell section')]
              .every(section => section.getBoundingClientRect().top >= top);
    })()""")
    current = _text(page, "#tasks-active")
    assert "Текущее дело" in current and "работа" in current and "Починить лодку" in current
    assert "null" not in current
    assert _text(page, "#tasks-active .tasks-src-chip") == "Источник: игрок"
    assert _text(page, "#tasks-active [role=status]") == "Активно"
    assert page.js("""[...document.querySelectorAll('#tasks-active [role=listitem]')]
      .map(el => el.innerText)""") == ["Принято", "Активно", "Завершено"]
    assert _text(page, "#tasks-active .tasks-scale-step.on") == "Активно"
    assert "Плановое окончание по оценке сервера: День 2, 01:10" in current
    assert _text(page, "section[aria-label='Следующее дело'] h2") == "Следующее"
    assert page.js(
        "[...document.querySelectorAll('.tasks-next-item')].map(el => el.textContent)"
    ) == [
        "питьё · Принято · в очереди",
        "общение · Неизвестно · начата",
        "сон · Принято · запланировано",
    ]
    assert NEAR_GOAL["source_text"] in _text(page, "#tasks-goal")
    assert OPPORTUNITY["title"] in _text(page, "#tasks-opps")
    assert NEAR_GOAL["source_text"] not in _text(page, "#tasks-opps")
    history = _text(page, "#tasks-history")
    assert "не лента событий" in history
    assert page.js(
        "[...document.querySelectorAll('#tasks-history li')].map(el => el.textContent)"
    ) == [
        "покупка · Отказ · время сервера: День 2, 01:03 · Не хватает монет",
        "строительство · Отменено · время сервера: День 2, 01:02",
        "еда · Завершено · время сервера: День 2, 01:01",
    ]
    assert _text(page, '#tasks-history a[href="#/events"]') == "Журнал событий →"
    assert not re.search(r"%|осталось|до конца|\b\d{1,2}:\d{2}:\d{2}\b", current, re.I)
    assert page.js(
        "!document.querySelector('.tasks-shell progress, .tasks-shell [role=progressbar]')"
    )
    _layout(page, ".tasks-shell", "tasks", width)
    _shot(page, "tasks-desktop" if width == 1440 else "tasks-mobile")
    _targets(page, TASK_TARGETS)

    # Advance real browser timers well past the end estimate, with the server
    # snapshot unchanged. Neither current action nor history can transition.
    start = page.js("Date.now()")
    page.call("Emulation.setVirtualTimePolicy", {
        "policy": "pauseIfNetworkFetchesPending", "budget": 60_000,
    })
    page.wait_js(f"Date.now() >= {start + 59_000}", timeout=5)
    page.call("Emulation.setVirtualTimePolicy", {"policy": "advance"})
    assert _text(page, "#tasks-active") == current
    assert _text(page, "#tasks-history") == history
    _layout(page, ".tasks-shell", "tasks after virtual time", width)
    _tab_to(page, "document.querySelector('#tasks-history a')")
    _enter(page)
    page.wait_js(
        "location.hash === '#/events' && window.__net.some(([, p]) => p === '/world/events')",
        timeout=5,
    )
    assert page.errors_since() == []
    assert _writes(page) == []


@pytest.mark.parametrize("width,height", VIEWPORTS)
def test_goal_clarification_in_chromium(open_screen, width, height):
    page = open_screen("desire", width, height, _api_data(OLD_GOAL, None, clarification=True),
                       "#desire-active")
    _targets(page, GOAL_TARGETS)
    old = _text(page, "#desire-active")
    assert OLD_GOAL["source_text"] in old and "статус: Активно" in old
    _tab_to(page, "document.querySelector('#desire-replace')")
    _enter(page)
    _tab_to(page, "document.querySelector('#desire-editor textarea')")
    for event_type in ("rawKeyDown", "keyUp"):
        page.call("Input.dispatchKeyEvent", {
            "type": event_type, "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65,
            "modifiers": 2,
        })
    page.call("Input.insertText", {"text": DRAFT})
    assert page.js("document.querySelector('textarea').value") == DRAFT
    _tab_to(page, "document.querySelector('#desire-submit')")
    _enter(page)
    page.wait_js("!!document.querySelector('#desire-confirm')", timeout=5)
    assert _writes(page) == [["POST", INTERPRET, {"text": DRAFT}]]
    _targets(page, GOAL_TARGETS)
    _tab_to(page, _button("Подтвердить", "#desire-confirm"))
    page.press(" ", "Space", 32)
    page.wait_js("!!document.querySelector('#desire-clarify')", timeout=5)
    assert "Уточните новую цель" in _text(page, "#desire-clarify")
    assert "цель не создана и не изменена" in _text(page, "#desire-clarify")
    assert page.js("document.querySelector('textarea').value") == DRAFT
    assert _text(page, "#desire-active") == old
    assert _text(page, "#desire-confirm") is _text(page, "#desire-accepted") is None
    assert _writes(page) == [["POST", INTERPRET, {"text": DRAFT}],
                             ["POST", DESIRE, {"text": DRAFT}]]
    _no_modes(page)
    _layout(page, ".desire-shell", "goal clarification", width)
    if width == 390:
        _shot(page, "goal-clarification")
    _targets(page, GOAL_TARGETS)
    _tab_to(page, _button("Отменить", "#desire-editor"))
    page.press(" ", "Space", 32)
    assert _text(page, "#desire-clarify") is None
    assert _text(page, "#desire-active") == old
    assert _writes(page) == [["POST", INTERPRET, {"text": DRAFT}],
                             ["POST", DESIRE, {"text": DRAFT}]]
    assert page.errors_since() == []


@pytest.mark.parametrize("width,height", VIEWPORTS)
def test_tasks_opportunities_fallback_in_chromium(open_screen, width, height):
    page = open_screen("tasks", width, height, _api_data(OLD_GOAL, None, unavailable=True),
                       "#tasks-opps button")
    current = _text(page, "#tasks-active")
    goal = _text(page, "#tasks-goal")
    assert "Починить лодку" in current and "Активно" in current
    assert "null" not in current
    assert NEAR_GOAL["source_text"] in goal
    opps = _text(page, "#tasks-opps")
    assert "Возможности недоступны" in opps
    assert not re.search(r"нет цели|не задан|нет возможностей", opps, re.I)
    assert OPPORTUNITY["title"] not in opps
    _layout(page, ".tasks-shell", "tasks opportunities unavailable", width)
    if width == 390:
        _shot(page, "tasks-opps-fallback")
    _targets(page, TASK_TARGETS)

    _tab_to(page, _button("Повторить", "#tasks-opps"))
    before = len(page.js("window.__net"))
    response = [200, {"desire": OLD_GOAL, "opportunities": [OPPORTUNITY]}]
    page.js(f"window.__responses['GET {OPPORTUNITIES}'] = {json.dumps(response)}")
    page.press(" ", "Space", 32)
    page.wait_js("!!document.querySelector('#tasks-opps a[href=\"#/career\"]')", timeout=5)
    assert page.js(f"window.__net.slice({before})") == [["GET", OPPORTUNITIES, None]]
    assert OPPORTUNITY["title"] in _text(page, "#tasks-opps")
    assert "недоступны" not in _text(page, "#tasks-opps")
    assert _text(page, "#tasks-active") == current and _text(page, "#tasks-goal") == goal
    _layout(page, ".tasks-shell", "tasks opportunities recovered", width)
    _targets(page, TASK_TARGETS)
    assert _writes(page) == []
