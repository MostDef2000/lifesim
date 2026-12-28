"""Lens in real Chromium, with the m441 API shim (no visual consumer needed).

Feature: Visual inspection without moving the observer
  Scenario: Inspect a marker, then a detail of its finished image
    Given the lens is open on World
    When the player clicks a marker and drags a rectangle on its ready image
    Then the requests use normalized point and rect geometry and the child
         references the parent observation, without navigating or moving
  Scenario: The visual service is unavailable
    Given an unavailable observation with a fragment
    When the player retries and the service responds 503
    Then the client keeps the fragment and explains the failure
"""

import base64
import json
import os
from pathlib import Path

import pytest
from tests.m440.test_goal_tasks_browser import _button
from tests.m441 import test_thoughts_browser as browser
from tests.m441.test_thoughts_browser import _calls, _reply
from tests.m452.test_living_map_wave4 import PLACES, _world

OBS = "/visual/observations"
BUTTON = ".m3-lens-slot"
CARD = ".m3-lens-card"
IMAGE = ".m3-lens-image"
MAP_POINT = ".map-card .m3-lens-point"
SOURCE_RECT = ".m3-lens-source .m3-lens-rect"
ISLAND = "/static/static/map/world-island.jpg"
DETAIL = "/static/static/map/tiles/lod3/1-2.webp"

thoughts_page = browser.open_page


@pytest.fixture
def open_page(monkeypatch, request):
    monkeypatch.setattr(browser, "ENTRY_SUFFIX", b"\nexport { rerenderLivingMap };\n")
    return request.getfixturevalue("thoughts_page")


def _shot(page, name):
    dest = os.getenv("LIFESIM_LENS_SCREENSHOTS")
    if dest:
        png = page.call("Page.captureScreenshot", {"format": "png"})
        (Path(dest) / name).write_bytes(base64.b64decode(png["data"]))


def _mouse(page, kind, point, button="left"):
    button = {"button": button, "clickCount": 1} if kind != "mouseMoved" else {}
    page.call("Input.dispatchMouseEvent", {"type": kind, "x": point[0], "y": point[1], **button})


def _click_at(page, point, button="left"):
    _mouse(page, "mousePressed", point, button)
    _mouse(page, "mouseReleased", point, button)


def _box(page, selector):
    page.wait_js(f"!!document.querySelector({selector!r})")
    return page.js(f"""(() => {{
      const b = document.querySelector({selector!r}).getBoundingClientRect();
      return [b.x, b.y, b.width, b.height];
    }})()""")


def _point(box, x=0.5, y=0.5):
    return [round(box[0] + box[2] * x), round(box[1] + box[3] * y)]


def _post_reply(page, body, status=200, *, hold=False):
    page.js(f"window.__api['POST {OBS}'] = {json.dumps(_reply(body, status, hold=hold))}")


def _observation(id_, status, **changes):
    return {"observation": {
        "id": id_, "target": {"kind": "location", "id": "1"}, "status": status,
        "asset": None, "fragment_url": None, "error_code": None, "retryable": False,
        "is_current": True, "stale_reason": None, "captured_game_ts": 1500,
        **changes,
    }}


def _posts(page):
    return [body for method, _, body in _calls(page, OBS) if method == "POST"]


def _card_button(page, text):
    return page.js(f"""[...document.querySelectorAll('{CARD} button')]
      .find(node => node.textContent === {text!r}).click(); true""")


def _card_text(page):
    return page.js(f"document.querySelector('{CARD}').innerText")


def test_world_point_poll_nested_rect_and_unavailable_retry(open_page):
    page = _world(open_page, 1920, 1080, flag=False)
    button = _box(page, BUTTON)
    assert min(button[2:]) >= 44
    assert page.js(f"""(() => {{
      const svg = document.querySelector('{BUTTON} svg');
      return svg?.getAttribute('viewBox') === '0 0 24 24'
        && svg.getAttribute('stroke') === 'currentColor'
        && svg.getBoundingClientRect().width === 20
        && svg.getBoundingClientRect().height === 20
        && !!svg.querySelector('circle') && !!svg.querySelector('line');
    }})()""")
    _click_at(page, _point(button))
    assert page.js(f"document.querySelector('{BUTTON}').getAttribute('aria-pressed')") == "true"
    assert page.js(f"!!document.querySelector('body > {CARD}:not([hidden])')")
    assert not _calls(page, OBS), "opening the lens is a local action"

    marker = _point(_box(page, '.anchor[data-loc-id="1"] .dot'))
    map_box = _box(page, ".map-card")
    page.wait_js("document.querySelector('.map-base').naturalWidth > 0")
    # A click outside every marker must not submit an unsupported bare region.
    _click_at(page, [30, 240])
    assert "выберите место или объект" in _card_text(page).lower()
    assert not _calls(page, OBS)
    _post_reply(page, _observation(71, "pending"), 202, hold=True)
    _click_at(page, marker)
    page.wait_js(f"!!window.__held['POST {OBS}']")
    assert "Готовим снимок" in _card_text(page)
    assert page.js("document.querySelector('.m3-lens-fragment').style.backgroundSize") == (
        "500% 500%"
    )
    assert _posts(page) == [{
        "observer_character_id": "1", "target": {"kind": "location", "id": "1"},
        "area": {"kind": "point", "x": round((marker[0] - map_box[0]) / map_box[2] * 1000) * 10,
                 "y": round((marker[1] - map_box[1]) / map_box[3] * 1000) * 10,
                 "w": 2000, "h": 2000},
        "camera": {"view": "scene", "yaw": 0, "pitch": 0, "zoom": 1},
    }]
    assert page.js("!document.querySelector('#poi-card')")
    area = _posts(page)[0]["area"]
    assert page.js(f"""(() => {{
      const point = document.querySelector('{MAP_POINT}');
      return point?.checkVisibility() && point.offsetWidth === 12
        && parseFloat(point.style.left) === {area["x"] / 100}
        && parseFloat(point.style.top) === {area["y"] / 100};
    }})()""")
    page.js(
        "(async () => (await import('/static/app.js')).rerenderLivingMap())()",
        await_promise=True,
    )
    assert page.js(f"!!document.querySelector('{MAP_POINT}')?.checkVisibility()")
    _shot(page, "lens-world-1920x1080.png")

    ready = _observation(71, "ready", asset={"url": ISLAND, "mime": "image/jpeg"})
    page.js(f"window.__api['GET {OBS}/71'] = {json.dumps(_reply(ready))}")
    _click_at(page, marker, "right")
    assert page.js(f"document.querySelector('{CARD}').hidden")
    assert not page.js(f"!!document.querySelector('{MAP_POINT}')")
    assert page.js("""document.querySelector('.map-card').dispatchEvent(
      new MouseEvent('contextmenu', {bubbles: true, cancelable: true, button: 2}))""")
    page.js(f"window.__held['POST {OBS}']()")
    page.wait_js(f"document.querySelector('{BUTTON}').classList.contains('has-notice')")
    assert page.js("location.hash") == "#/world"
    assert len(_calls(page, f"{OBS}/71")) == 1
    _click_at(page, _point(_box(page, BUTTON)))
    assert not page.js(f"document.querySelector('{BUTTON}').classList.contains('has-notice')")
    page.wait_js(f"document.querySelector('{IMAGE}')?.naturalWidth > 0")
    assert page.js(f"!!document.querySelector('{MAP_POINT}')?.checkVisibility()")

    image = _box(page, IMAGE)
    start, end = _point(image, .23, .24), _point(image, .66, .72)
    _post_reply(page, _observation(72, "unavailable", error_code="render_failed", retryable=True),
                hold=True)
    _mouse(page, "mousePressed", start)
    _mouse(page, "mouseMoved", end)
    assert page.js("!!document.querySelector('.m3-lens-rect')")
    page.press("Escape", "Escape", 27)
    _mouse(page, "mouseReleased", end)
    assert not page.js("!!document.querySelector('.m3-lens-rect')")
    assert not page.js(f"document.querySelector('{CARD}').hidden")
    assert len(_posts(page)) == 1
    _mouse(page, "mousePressed", start)
    _mouse(page, "mouseMoved", end)
    assert not page.js(f"""document.querySelector('{IMAGE}').dispatchEvent(
      new MouseEvent('contextmenu', {{bubbles: true, cancelable: true, button: 2}}))""")
    _mouse(page, "mouseReleased", end)
    assert not page.js("!!document.querySelector('.m3-lens-rect')")
    assert not page.js(f"document.querySelector('{CARD}').hidden")
    assert len(_posts(page)) == 1
    _mouse(page, "mousePressed", start)
    _mouse(page, "mouseMoved", end)
    _mouse(page, "mouseReleased", end)
    page.wait_js(f"!!document.querySelector('{SOURCE_RECT}')?.checkVisibility()")
    assert not page.js(f"!!document.querySelector('{MAP_POINT}')")
    page.js(f"window.__held['POST {OBS}']()")
    page.wait_js(f"document.querySelector('{CARD}').innerText.includes('render_failed')")
    child = _posts(page)[1]
    assert set(child) == {
        "observer_character_id", "parent_observation_id", "target", "area", "camera",
    }
    assert child["parent_observation_id"] == 71
    assert child["target"] == ready["observation"]["target"]
    assert child["camera"]["view"] == "macro"
    x1, y1 = [round((start[i] - image[i]) / image[i + 2] * 1000) * 10 for i in range(2)]
    x2, y2 = [round((end[i] - image[i]) / image[i + 2] * 1000) * 10 for i in range(2)]
    assert child["area"] == {"kind": "rect", "x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1}

    _post_reply(page, {"detail": "observation consumer unavailable"}, 503)
    _card_button(page, "Повторить")
    page.wait_js("document.querySelector('.m3-lens-card').innerText"
                 ".includes('Сервис осмотра недоступен')")
    assert _posts(page)[2] == {**child, "retry": True}
    assert page.js("!!document.querySelector('.m3-lens-fragment')")

    _card_button(page, "Назад")
    page.wait_js(f"document.querySelector('{IMAGE}')?.naturalWidth > 0")
    assert len(_posts(page)) == 3, "breadcrumb back uses local state only"
    nested = _observation(73, "ready", asset={"url": DETAIL, "mime": "image/webp"},
                          is_current=False, stale_reason="observer_moved")
    _post_reply(page, nested)
    _mouse(page, "mousePressed", start)
    _mouse(page, "mouseMoved", end)
    _mouse(page, "mouseReleased", end)
    page.wait_js(f"document.querySelector('{IMAGE}')?.currentSrc.endsWith('{DETAIL}')"
                 f" && document.querySelector('{IMAGE}').naturalWidth > 0")
    assert page.js(f"!!document.querySelector('{SOURCE_RECT}')?.checkVisibility()")
    assert page.js(f"""(() => {{
      const heading = document.querySelector('{CARD} h2');
      const step = document.querySelector('.m3-lens-crumb li[aria-current="step"]');
      return getComputedStyle(heading).color === 'rgb(255, 244, 216)'
        && getComputedStyle(step).color === 'rgb(255, 207, 114)'
        && getComputedStyle(step).fontWeight === '600';
    }})()""")
    assert page.js("document.querySelectorAll('.m3-lens-crumb li').length") == 2
    assert "устарел: персонаж переместился" in _card_text(page)
    assert not any(row[0] == "POST" for row in _calls(page, "/actions"))
    assert not [error for error in page.errors_since() if "Missing API fixture:" not in error]
    _shot(page, "lens-nested-ready-1920x1080.png")


def test_mobile_persistent_lens_portrait_and_inventory(open_page):
    page, _ = open_page(390, 844, flag=False, overrides={
        "GET /locations": _reply(PLACES),
        "GET /visual/characters/1/portrait": _reply({"detail": "temporary error"}, 500),
    })
    page.js(f"({_button('Я освоился', 'body')}).click()")
    _click_at(page, _point(_box(page, BUTTON)))
    page.js(f"""window.lensHost = document.querySelector('{CARD}');
      window.__api['GET /characters/1/inventory'] = {{
        body: [{{id: 42, object_type: 'food', quantity: 1}},
               {{object_type: 'food', quantity: 1}}], status: 200
      }};
      window.__api['GET /market/offers?status=active'] = {{body: [], status: 200}};
      window.__api['GET /visual/characters/1/portrait'] = {{body: {{id: 18}}, status: 200}};
      const fixtureFetch = window.fetch;
      window.fetch = (input, init) => fixtureFetch(
        input === '/visual/assets/18/file' ? '{DETAIL}' : input, init);
      location.hash = '#/inventory';""")
    page.wait_js("!!document.querySelector('.inv-item')")
    assert page.js(f"window.lensHost === document.querySelector('{CARD}')"
                   " && !window.lensHost.hidden")
    assert page.js("document.documentElement.scrollWidth === innerWidth")
    page.wait_js("document.querySelector('#m3-avatar img[data-lens-asset=\"18\"]')"
                 "?.naturalWidth > 0")

    _post_reply(page, {"detail": "inaccessible"}, 404, hold=True)
    _card_button(page, "Осмотреть центр снимка")
    page.wait_js(f"!!window.__held['POST {OBS}']")
    assert page.js("!!document.querySelector('#m3-avatar .m3-lens-point')?.checkVisibility()")
    portrait = _posts(page)[0]
    assert portrait["source_asset_id"] == 18
    assert portrait["target"] == {"kind": "character", "id": "1"}
    assert portrait["camera"]["view"] == "detail"
    assert "parent_observation_id" not in portrait

    _post_reply(page, _observation(74, "ready", asset={"url": DETAIL},
                                  target={"kind": "world_object", "id": "42"}))
    page.js("document.querySelector('.inv-item').click()")
    assert page.js("document.querySelector('.m3-lens-inspect').checkVisibility()")
    page.js("document.querySelector('.m3-lens-inspect').click()")
    page.wait_js(f"!!document.querySelector('{IMAGE}')")
    assert not page.js("!!document.querySelector('.m3-lens-point')")
    item = _posts(page)[1]
    assert item["target"] == {"kind": "world_object", "id": 42}
    assert item["area"] == {"kind": "full", "x": 0, "y": 0, "w": 10000, "h": 10000}
    assert item["camera"]["view"] == "inventory"
    assert "source_asset_id" not in item and "parent_observation_id" not in item
    page.call("Runtime.evaluate", {"expression":
              f"window.__held['POST {OBS}'](); new Promise(resolve => setTimeout(resolve, 0));",
              "awaitPromise": True})
    assert page.js(f"!!document.querySelector('{IMAGE}')")
    assert "Место или объект недоступны" not in _card_text(page)
    page.js("""document.querySelector('.inv-item[data-object-id="undefined"]').click()""")
    assert page.js("""(() => {
      const button = document.querySelector('.m3-lens-inspect');
      return button.checkVisibility() && button.disabled
        && button.title === 'Осмотр недоступен: у предмета нет идентификатора';
    })()""")
    page.js("document.querySelector('.m3-lens-inspect').click()")
    assert len(_posts(page)) == 2
    _click_at(page, _point(_box(page, BUTTON)))
    assert page.js(f"document.querySelector('{CARD}').hidden")
    assert not page.js("document.querySelector('.m3-lens-inspect').checkVisibility()")
