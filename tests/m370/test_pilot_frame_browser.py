"""Chromium-only pilot coverage for late scene delivery and a Flux timeout."""

import json

from tests.m307.journey_harness import (
    CHAR1_AT_2,
    SCENE_ASSET_1,
    SCENE_ASSET_2,
    TASK_30702_PLANNED,
    _journey_responses,
    _tasks_resp,
)
from tests.m370.test_pilot_browser import _click, _key, _layout_and_shot, _q
from tests.m432.test_purchase_panel import (
    ACCEPTED,
    CHAR_SHOP_AFTER,
    INV_BREAD,
    TASK_BUY,
    TASK_BUY_DONE,
    _action,
    _base_shop,
)
from tests.m440.test_goal_tasks_browser import _button
from tests.m441.test_thoughts_browser import _advance, _calls, _reply, _set_reply, open_page
from tests.m452.test_living_map_wave4 import PLACES

__all__ = ["open_page"]


def test_late_origin_frame_and_flux_timeout_do_not_block_destination(open_page):
    scene = "/visual/scenes"
    page, _ = open_page(390, 844, flag=False, overrides={
        **{
            f"{'POST' if path in {scene, '/scene/act'} else 'GET'} {path}": reply
            for path, reply in _journey_responses().items() if path not in {"/world", "/locations"}
        },
        "GET /locations": _reply(PLACES),
        "GET /places/2/purchase-preview": _reply({
            "price": 30, "total": 30, "balance": 100, "stock": 1,
        }),
        f"POST {scene}": _reply(SCENE_ASSET_1, hold=True),
    })
    page.js("location.hash = '#/location/1'")
    inspect = _button("Показать сцену", ".place-stage")
    _click(page, inspect)
    held = f"window.__held[{json.dumps('POST ' + scene)}]"
    page.wait_js(f"!!{held}", timeout=5)

    # The destination loader reads authoritative arrival before the old response arrives.
    _set_reply(page, "GET /characters/1", _reply(CHAR1_AT_2))
    page.js("location.hash = '#/location/2'")
    page.wait_js(
        "location.hash === '#/location/2' && "
        "document.querySelector('.scene-heading')?.innerText.includes('Магазин') && "
        "document.querySelector('.place-badge')?.innerText === 'Вы здесь'", timeout=5,
    )
    page.js(f"{held}()")
    assert _calls(page, "/visual/assets/sc1/file") == []
    assert page.js("!document.querySelector('.scene-image-host img')")

    _set_reply(page, f"POST {scene}", _reply({"detail": "flux timeout"}, 504))
    _click(page, inspect)
    page.wait_js("document.querySelector('.scene-status')?.innerText === 'Визуал недоступен'")
    assert page.js("!document.querySelector('.scene-image-host img')")
    _layout_and_shot(page, "flux-timeout", 390, 844)
    page.js(f"{_q('#scene-act-input')}.focus()")
    page.call("Input.insertText", {"text": "Поговорить с Фаром"})
    _click(page, _button("Сделать", ".place-shell"))
    page.wait_js(
        "document.querySelector('.place-context')?.innerText.includes('Ожидает начала')",
        timeout=5,
    )
    assert _calls(page, scene) == [
        ["POST", scene, {"location_id": 1}],
        ["POST", scene, {"location_id": 2}],
    ]
    assert _calls(page, "/scene/act") == [["POST", "/scene/act", {"text": "Поговорить с Фаром"}]]

    # Give the fresh retry real decodable bytes; the particular image content is immaterial.
    page.js("""(() => {
      const fixtureFetch = window.fetch;
      window.fetch = (input, init) => {
        if (input !== '/visual/assets/sc2/file') return fixtureFetch(input, init);
        window.__calls.push(['GET', input, null]);
        return fixtureFetch('/static/static/map/world-island.jpg', init);
      };
    })()""")
    _set_reply(page, f"POST {scene}", _reply(SCENE_ASSET_2))
    _click(page, _button("Повторить визуализацию", ".place-stage"))
    ready = "document.querySelector('.scene-image-host img')?.naturalWidth > 0"
    page.wait_js(ready, timeout=5)
    _set_reply(page, "GET /characters/1/tasks", _tasks_resp(planned=[TASK_30702_PLANNED]))
    page.js("location.hash = '#/tasks'")
    page.wait_js("!document.querySelector('.place-stage') && location.hash === '#/tasks'")
    page.js("history.back()")
    page.wait_js(f"location.hash === '#/location/2' && {ready}", timeout=5)
    assert page.js("document.querySelector('.place-badge').innerText") == "Вы здесь"
    assert "Ожидает начала" in page.js("document.querySelector('#place-task-content').innerText")
    assert len(_calls(page, scene)) == 3
    assert _calls(page, "/visual/assets/sc2/file") == [
        ["GET", "/visual/assets/sc2/file", None],
    ]
    assert page.errors_since() == []


def test_place_purchase_acceptance_is_not_completion(open_page):
    page, _ = open_page(1440, 900, flag=False, overrides={
        **{f"GET {path}": reply for path, reply in _base_shop().items() if path != "/world"},
        "POST /actions": _reply(ACCEPTED, 201),
        "GET /actions/43201": _action(TASK_BUY),
        "GET /market/offers?status=active": _reply([]),
    })
    page.js("location.hash = '#/location/2'")
    page.wait_js("document.querySelector('#purchase-status')?.innerText === 'Готово к покупке'")
    assert _calls(page, "/actions") == []
    _key(page, _q(".purchase-buy"))
    page.wait_js("document.querySelector('#purchase-status')?.innerText.includes('Ожидает начала')")
    assert page.js("document.querySelector('#purchase-balance').innerText") == "1000 ₽"
    assert page.js("document.querySelector('#purchase-journal').innerText") == ""
    assert page.js("document.querySelector('.purchase-buy').disabled")

    _set_reply(page, "GET /actions/43201", _action(TASK_BUY_DONE))
    _set_reply(page, "GET /characters/1/tasks", _tasks_resp(recent=[TASK_BUY_DONE]))
    _set_reply(page, "GET /characters/1", _reply(CHAR_SHOP_AFTER))
    _set_reply(page, "GET /characters/1/inventory", _reply(INV_BREAD))
    page.wait_js(
        "document.querySelector('#purchase-status')?.innerText === 'Покупка завершена'",
        timeout=10,
    )
    assert page.js("document.querySelector('#purchase-balance').innerText") == "120 ₽"
    page.js("location.hash = '#/inventory'")
    page.wait_js("!!document.querySelector('.inv-item[data-object-id=\"77\"]')", timeout=5)
    assert [row for row in _calls(page, "/actions") if row[0] == "POST"] == [
        ["POST", "/actions", {"character_id": "1", "action_type": "BUY_ITEM", "params": {}}],
    ]
    assert page.errors_since() == []


def test_reconnect_does_not_replay_move_before_explicit_retry(open_page):
    page, _ = open_page(390, 844, flag=False, overrides={
        "GET /locations": _reply(PLACES),
        "POST /actions": _reply({"task_id": 30701, "task_type": "MOVE", "status": "planned"}),
        "GET /actions/30701": _reply({"task_id": 30701, "task_type": "MOVE", "status": "planned"}),
    })
    _click(page, _button("Я освоился", "body"))
    page.js("""(() => {
      const fixtureFetch = window.fetch;
      window.pilotDisconnected = true;
      window.fetch = (input, init) => {
        if (input !== '/actions' || !window.pilotDisconnected) return fixtureFetch(input, init);
        window.__calls.push(['POST', input, JSON.parse(init.body)]);
        return Promise.reject(new TypeError('Failed to fetch'));
      };
    })()""")

    def send():
        _click(page, _q('.location-anchor[data-loc-id="2"]'))
        _click(page, _button("Пойти сюда", "#poi-card"))
        page.wait_js("!document.querySelector('#poi-card')", timeout=5)

    _click(page, _button("Район", ".living-map"))
    send()
    assert _calls(page, "/actions/30701") == []
    assert page.js("document.querySelector('#player-marker').dataset.locationId") == "1"
    page.js("window.pilotDisconnected = false")
    _advance(page, 6000)
    assert len(_calls(page, "/actions")) == 1, "reconnect replayed an unconfirmed MOVE"
    page.call("Emulation.setVirtualTimePolicy", {"policy": "advance"})
    send()
    page.wait_js(
        "document.querySelector('.world-now-status')?.innerText.includes('Ожидает начала')",
        timeout=5,
    )
    assert [row for row in _calls(page, "/actions") if row[0] == "POST"] == [
        ["POST", "/actions", {"character_id": "1", "action_type": "MOVE",
                              "params": {"location_id": 2}}],
    ] * 2
    assert page.errors_since() == []
