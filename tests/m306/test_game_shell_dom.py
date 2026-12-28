"""Exercise the #306 design foundations on live game-section screens."""

import pytest
from tests.m441.test_thoughts_browser import _reply
from tests.m501.conftest import open_page as open_page
from tests.m501.support import CHAR, ITEMS, calls, release, reply, wait, writes


@pytest.mark.parametrize(("route", "panel", "title"), [
    ("inventory", ".inv-shell", "Инвентарь"),
    ("appearance", ".appear-head", "Образ и одежда"),
])
def test_header_and_panel(open_page, route, panel, title):
    page = open_page(1440, 900, route=route)
    wait(page, f"!!document.querySelector({panel!r})")
    assert page.js("""(() => {
      const h = document.querySelector('main.game-shell header.game-panel');
      const heading = h.querySelector(':scope > h1');
      const meta = h.querySelector(':scope > p.game-header-meta');
      const style = getComputedStyle(heading);
      return [heading.textContent, meta.textContent, style.fontFamily.split(',')[0],
              style.fontWeight, getComputedStyle(h).borderRadius];
    })()""") == ["ВЛ1: Рейнеке", "P · Место не уточнено · 100 ₽", "Georgia", "400", "12px"]
    assert page.js(f"document.querySelector('{panel} > h2').textContent") == title


@pytest.mark.parametrize(("route", "content", "message", "load"), [
    ("inventory", ".inv-detail-empty", "Инвентарь недоступен", "/characters/1/inventory"),
    ("appearance", ".appear-shell-unavailable", "Образ недоступен", "/characters/1"),
])
def test_unavailable_without_character(open_page, route, content, message, load):
    page = open_page(390, 844, route=route, direct_views=True, overrides={
        "GET /characters/by-user/1": _reply([]),
    })
    wait(page, "location.hash === '#/create' && !!window.sectionViews")
    assert not calls(page, load)
    # Keep route's public creator redirect intact; invoke its section guard
    # synchronously and inspect it before the next hashchange dispatch.
    method = "viewInventory" if route == "inventory" else "viewAppearance"
    assert page.js(f"""(() => {{
      sectionViews.{method}();
      const main = document.querySelector('main.game-shell');
      return [!!main.querySelector('.m3-chrome'),
              main.querySelector({content!r}).textContent.includes({message!r}),
              [...main.querySelectorAll('nav [aria-current=page]')].map(a => a.hash),
              window.__calls.filter(([, path]) => path === {load!r} || path === '/weather')];
    }})()""") == [False, True, [f"#/{route}"], []]
    assert not writes(page)


@pytest.mark.parametrize(("route", "panel", "path", "payload"), [
    ("inventory", ".inv-item", "/characters/1/inventory", ITEMS),
    ("appearance", "#appear-preview-go", "/characters/1", CHAR),
])
def test_loading_error_and_retry(open_page, route, panel, path, payload):
    key = f"GET {path}"
    page = open_page(1440, 900, route=route, overrides={
        key: _reply({"detail": "Проверочный сбой"}, 503, hold=True),
    })
    wait(page, "!!document.querySelector('.game-state-loading[role=status]')")
    assert page.js("document.querySelector('.game-state-loading').textContent") == "Загрузка…"
    assert page.js("document.querySelectorAll('.m3-chrome').length") == 1
    release(page, key)
    wait(page, "!!document.querySelector('.game-state-loading button')")
    assert page.js("""(() => {
      const b = document.querySelector('.game-state-loading button');
      const toast = document.querySelector('#toast');
      return [b.type, b.textContent, b.disabled, toast.matches('.err:not(.hidden)')
              && toast.textContent.includes('Проверочный сбой')];
    })()""") == ["button", "Повторить", False, True]
    reply(page, key, _reply(payload))
    page.js("document.querySelector('.game-state-loading button').click()")
    wait(page, f"!!document.querySelector({panel!r})")
    assert len([row for row in calls(page, path) if row[1] == path]) == 2
    assert not page.js("!!document.querySelector('.game-state-loading')")
    assert not writes(page)


def test_action_disabled_feedback_and_literal_text(open_page):
    payload = '<img id="not-a-node" src="x" onerror="window.unsafe = true">'
    key = "POST /visual/preview"
    page = open_page(390, 844, route="appearance", overrides={
        "GET /characters/by-user/1": _reply([{**CHAR, "name": payload}]),
        "GET /characters/1": _reply({**CHAR, "name": payload}),
        key: _reply({"detail": payload}, 422, hold=True),
    })
    wait(page, "!!document.querySelector('#appear-preview-go')")
    assert payload in page.js("document.querySelector('header .game-header-meta').textContent")
    assert page.js("""(() => {
      const b = document.querySelector('#appear-preview-go');
      return [b.tagName, b.type, b.textContent, b.getBoundingClientRect().height >= 24,
              document.querySelector('.world-pill a').getBoundingClientRect().height >= 44];
    })()""") == ["BUTTON", "button", "Сгенерировать предпросмотр", True, True]
    page.js("document.querySelector('#appear-preview-go').click()")
    wait(page, "document.querySelector('#appear-preview-go').disabled")
    assert page.js("document.querySelector('.appear-tryon [role=status]').textContent") == (
        "Генерация…"
    )
    page.js("document.querySelector('#appear-preview-go').click()")
    release(page, key)
    wait(page, "!!document.querySelector('.appear-tryon .err-text').textContent")
    assert payload in page.js("document.querySelector('.appear-tryon .err-text').textContent")
    assert page.js("!document.querySelector('#not-a-node') && !window.unsafe")
    assert page.js("!document.querySelector('#appear-preview-go').disabled")
    assert writes(page) == [["POST", "/visual/preview"]]
