"""#441 PR5: keyboard and layout evidence in real Chromium, with API fetch fixtures."""

import base64
from pathlib import Path
from tempfile import gettempdir

import pytest
from tests.m307.journey_harness import _tasks_resp
from tests.m440.test_goal_tasks_browser import VIEWPORTS, _enter, _layout, _tab_to, _targets
from tests.m441 import test_thoughts_browser as browser
from tests.m441.test_return_vm import EVENTS, JOIN, LINKS, MESSAGES, NOW, TASK, TASKS, receipt

open_page = browser.open_page
PANEL = "#return-summary"
CLOSE = f'{PANEL} button[aria-label="Закрыть"]'
ORIGIN = ".world-pill a"


def _selector(css):
    return f"document.querySelector({css!r})"


def _open(open_page, width, height, state):
    page, _ = open_page(width, height, overrides={
        f"POST {JOIN}": browser._reply(receipt(state), hold=True),
        f"GET {TASKS}": _tasks_resp(active=[{**TASK, "started_at": 1490}]),
    })
    page.wait_js("!!window.__held['POST /presence/join']")
    assert not page.js(_selector(PANEL))
    browser._press(page, "Я освоился", "body")
    _tab_to(page, _selector(ORIGIN))
    page.js("window.__held['POST /presence/join']()")
    page.wait_js(f"!!{_selector(PANEL)}", timeout=5)
    assert page.js(f"document.activeElement === {_selector(ORIGIN)}")
    [[method, path, body]] = browser._calls(page, JOIN)
    assert (method, path) == ("POST", JOIN)
    assert body["return_summary"] is True
    return page


def _check_panel(page, width, state):
    _layout(page, PANEL, state, width)
    _targets(page, f"{PANEL} button, {PANEL} a")
    assert page.js("""(() => {
      const p = document.querySelector('#return-summary');
      const rect = p.getBoundingClientRect();
      const nav = document.querySelector('.world-pill').getBoundingClientRect();
      return document.querySelectorAll('#return-summary').length === 1
        && p.tagName === 'ASIDE' && !p.hasAttribute('aria-modal')
        && !p.matches('[role=dialog], [role=alertdialog]') && p.checkVisibility()
        && rect.left >= 0 && rect.right <= document.documentElement.clientWidth
        && rect.top >= 0 && rect.bottom <= nav.top && nav.bottom <= innerHeight
        && p.scrollWidth === p.clientWidth && p.scrollHeight === p.clientHeight;
    })()"""), "the non-modal panel must fit above the usable world navigation"
    assert page.js("""matchMedia('(prefers-reduced-motion: reduce)').matches &&
      [...document.querySelectorAll('#return-summary, #return-summary *')].every(el => {
        const css = getComputedStyle(el);
        return css.animationName.split(',').every(t => t.trim() === 'none')
          && css.transitionDuration.split(',').every(t => parseFloat(t) === 0);
      })""")
    assert page.js("""[...document.querySelectorAll('#return-summary a')]
      .map(a => [a.innerText, a.getAttribute('href')])""") == LINKS
    text = page.js(f"{_selector(PANEL)}.innerText")
    assert NOW in text and MESSAGES[state] in text
    assert page.js("""[...document.querySelectorAll('#return-summary li .return-event-text')]
      .map(e => e.innerText)""") == ([e["text"] for e in EVENTS[:5]] if state == "returned" else [])
    assert not any(word in text.lower() for word in ("сервер", "выключен", "остановлен"))


def _shot(page, name):
    data = base64.b64decode(page.call("Page.captureScreenshot", {"format": "png"})["data"])
    filename = f"lifesim-w3-return-{name}.png"
    try:
        browser.SHARED.mkdir(parents=True, exist_ok=True)
        path = browser.SHARED / filename
        path.write_bytes(data)
    except OSError:
        fallback = Path(gettempdir()) / "lifesim-m441-screenshots"
        fallback.mkdir(exist_ok=True)
        path = fallback / filename
        path.write_bytes(data)
    print(f"{path}: {len(data)} bytes")


@pytest.mark.parametrize("width,height", VIEWPORTS)
def test_return_summary_keyboard_and_layout(open_page, width, height):
    page = _open(open_page, width, height, "returned")
    _check_panel(page, width, "returned")
    _tab_to(page, _selector(CLOSE))
    # Shift+Tab out of the first control must return to the page, not trap focus.
    tab = {"key": "Tab", "code": "Tab", "windowsVirtualKeyCode": 9, "modifiers": 8}
    for event_type in ("rawKeyDown", "keyUp"):
        page.call("Input.dispatchKeyEvent", {**tab, "type": event_type})
    assert page.js("!!document.activeElement.closest('#app')")
    page.press("Tab", "Tab", 9)
    assert page.js(f"document.activeElement === {_selector(CLOSE)}")
    _shot(page, "desktop" if width == 1440 else "mobile")

    if width == 1440:
        page.press("Escape", "Escape", 27)
    else:
        _enter(page)
    assert not page.js(_selector(PANEL))
    assert page.js(f"document.activeElement === {_selector(ORIGIN)}")
    assert page.js("location.hash") == "#/world"
    assert browser._writes(page) == []
    assert page.errors_since() == []


def test_incomplete_summary_links_are_native_navigation(open_page):
    page = _open(open_page, 390, 844, "incomplete")
    _check_panel(page, 390, "incomplete")
    _shot(page, "incomplete")
    for path, target in (("tasks", "#tasks-active"), ("events", "main"), ("world", ".world-shell")):
        _tab_to(page, _selector(f'{PANEL} a[href="#/{path}"]'))
        _enter(page)
        page.wait_js(f"location.hash === '#/{path}' && !!{_selector(target)}")
        if path == "tasks":
            assert page.js(f"{_selector(target)}.innerText.includes('Активно')")
        elif path == "events":
            page.wait_js("document.querySelector('main')?.innerText.includes('События мира')")
    assert not page.js(_selector(PANEL))
    assert browser._writes(page) == []
    assert page.errors_since() == []
