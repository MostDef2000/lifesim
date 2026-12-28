"""R3 browser acceptance against a captured pre-refactor baseline."""

import hashlib
import json
from pathlib import Path

import pytest

from tests.m306.test_game_shell_contrast import contrast_ratio
from tests.m441.test_thoughts_browser import _api, _reply
from tests.m501.support import (
    CHAR,
    ITEMS,
    SCRATCH,
    SEMANTIC_TREE_JS,
    WEATHER,
    calls,
    facts,
    opaque_colors,
    release,
    reply,
    screenshot,
    wait,
    writes,
)

VIEWPORTS = [(1440, 900), (390, 844)]
READY = {"inventory": ".inv-item", "appearance": "#appear-preview-go"}


def snapshot(page, route):
    wait(page, "!!document.querySelector('#shell-clock-mirror')?.textContent.includes('01:00')")
    if route == "appearance":
        wait(page, """document.querySelector('#shell-weather-mirror')?.textContent.includes('ясно')
          && document.querySelector('.portrait-status')?.textContent.includes('не сгенерирован')""")
    data = facts(page, READY[route])
    tree = page.js(SEMANTIC_TREE_JS)
    data["tree"] = tree
    data["treeSha256"] = hashlib.sha256(
        json.dumps(tree, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    return data


@pytest.mark.parametrize(("width", "height"), VIEWPORTS)
@pytest.mark.parametrize("route", READY)
def test_ready_matches_baseline(open_page, width, height, route):
    page = open_page(width, height, route=route)
    actual = snapshot(page, route)
    key = f"{width}x{height}"
    (SCRATCH / f"candidate-{route}-{key}.json").write_text(
        json.dumps(actual, ensure_ascii=False, indent=2)
    )
    screenshot(page, f"{route}-{key}.png")
    baseline = json.loads(Path(__file__).with_name("baseline.json").read_text())
    assert key in baseline["viewports"]
    base = baseline[route]
    for field in ("treeSha256", "nodeCount", "calls", "writes"):
        assert actual[field] == base[field], field
    assert actual["hudCount"] == actual["dockCount"] == 1
    assert actual["navCount"] == 9
    assert actual["active"] == [f"#/{route}"]
    assert actual["clockIds"] == actual["clockMirrors"] == ["День 2, 01:00"]
    if route == "appearance":
        assert base["createdTabs"] == [{"connected": False, "buttons": 9}] * 2
        assert actual["weatherIds"] == ["Погода: ясно · 12 °C"]
        assert actual["weatherMirrors"] == [" · ясно"]
        assert contrast_ratio(*opaque_colors(page, "#appear-preview-go")) >= 4.5
    else:
        assert base["createdTabs"] == []
        assert actual["weatherIds"] == ["Погода: н/д"]
        assert actual["weatherMirrors"] == [" · Погода не уточнена"]
    assert actual["topbarCount"] == actual["createdTabButtons"] == 0
    assert actual["createdTabs"] == []
    assert actual["writes"] == []
    assert contrast_ratio(*opaque_colors(page, "header .game-header-meta", "header")) >= 4.5
    assert page.errors_since() == []


@pytest.mark.parametrize(("source", "target", "path", "stale"), [
    ("appearance", "inventory", "/characters/1", {**CHAR, "name": "Stale profile"}),
    ("inventory", "appearance", "/characters/1/inventory", []),
])
def test_section_switch_drops_late_response(open_page, source, target, path, stale):
    key = f"GET {path}"
    page = open_page(390, 844, route=source, overrides={key: _reply(stale, hold=True)})
    wait(page, f"!!window.__held[{key!r}] && !!document.querySelector('.game-state-loading')")
    if source == "inventory":
        reply(page, key, _reply(ITEMS))
    page.js(f"document.querySelector('.world-pill a[href=\"#/{target}\"]').click()")
    wait(page, f"!!document.querySelector({READY[target]!r})")
    page.js("window.mountedSection = document.querySelector('main.game-shell')")
    before = calls(page)
    release(page, key)
    page.js("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))",
            await_promise=True)
    assert page.js("window.mountedSection === document.querySelector('main.game-shell')")
    assert page.js("document.querySelector('.world-pill [aria-current=page]').hash") == (
        f"#/{target}"
    )
    assert calls(page) == before
    assert not writes(page)


def test_cold_weather_and_clock_update_keep_keyboard_focus(open_page):
    page = open_page(390, 844, route="appearance", overrides={
        "GET /world": {**_api(False)["GET /world"], "hold": True},
        "GET /weather": _reply(WEATHER, hold=True),
        "GET /characters/1": _reply({"detail": "Временный сбой"}, 503),
    })
    wait(page, "!!document.querySelector('.game-state-loading button')")
    assert len(calls(page, "/weather")) == 1
    reply(page, "GET /characters/1", _reply(CHAR))
    page.js("document.querySelector('.game-state-loading button').click()")
    wait(page, "!!document.querySelector('#appear-preview-go')")
    assert page.js("document.querySelector('#clock').textContent") == page.js(
        "document.querySelector('#shell-clock-mirror').textContent"
    )
    assert page.js("document.querySelector('#weather').textContent") == "Погода: н/д"
    assert len(calls(page, "/weather")) == 1  # unchanged through retry and ready
    assert page.js("document.querySelectorAll('.m3-chrome').length") == 1
    page.js("""const dock = document.querySelector('.world-pill');
      dock.tabIndex = -1;
      dock.focus();""")
    page.press("Tab", "Tab", 9)
    page.js("window.keyboardLink = document.querySelector('.world-pill a')")
    assert page.js("document.activeElement === window.keyboardLink")
    assert page.js("getComputedStyle(window.keyboardLink).outlineStyle !== 'none'")
    release(page, "GET /world")
    release(page, "GET /weather")
    wait(page, "document.querySelector('#shell-weather-mirror').textContent === ' · ясно'")
    wait(page, "document.querySelector('#shell-clock-mirror').textContent === 'День 2, 01:00'")
    assert page.js("document.querySelector('#clock').textContent") == "День 2, 01:00"
    assert page.js("document.querySelector('#weather').textContent") == "Погода: ясно · 12 °C"
    assert page.js("document.activeElement === window.keyboardLink")
    for route in ("inventory", "appearance"):
        page.js(f"document.querySelector('.world-pill a[href=\"#/{route}\"]').click()")
        wait(page, f"!!document.querySelector({READY[route]!r})")
    assert len(calls(page, "/weather")) == 1
    assert not writes(page)


@pytest.mark.parametrize("route", READY)
def test_no_character_defers_to_creator_without_section_reads(open_page, route):
    page = open_page(390, 844, route=route, overrides={
        "GET /characters/by-user/1": _reply([]),
    })
    wait(page, "location.hash === '#/create' && !!document.querySelector('.creator-shell')")
    assert not page.js("!!document.querySelector('.m3-chrome, .inventory-game-shell,"
                       " .appearance-game-shell')")
    assert not calls(page, "/characters/1")
    assert not calls(page, "/weather")
    assert not writes(page)


def test_outfit_change_and_isolated_preview(open_page):
    page = open_page(1440, 900, route="appearance")
    wait(page, "!!document.querySelector('#appear-preview-go')")
    page.js("window.worn = [document.querySelector('.appear-worn-list').textContent,"
            " document.querySelector('.appear-wardrobe').textContent]")
    page.js("""(() => {
      const current = document.querySelector('.appear-side select');
      current.value = 'formal';
      current.dispatchEvent(new Event('change'));
    })()""")
    wait(page, "document.querySelector('.appear-tryout select').value === 'formal'")
    assert "сохранён только режим" in page.js("document.querySelector('#toast').textContent")
    assert calls(page, "/characters/1/outfit") == [
        ["PATCH", "/characters/1/outfit", {"outfit_mode": "formal"}],
    ]
    page.js("""document.querySelector('.appear-tryout select').value = 'casual';
      document.querySelector('#appear-outfit-prompt').value = 'Синий жакет';
      document.querySelector('#appear-preview-go').click();""")
    wait(page, "document.querySelector('.appear-preview-img').naturalWidth > 0")
    assert page.js("document.querySelector('.appear-side select').value") == "formal"
    assert page.js("""JSON.stringify(window.worn) === JSON.stringify([
      document.querySelector('.appear-worn-list').textContent,
      document.querySelector('.appear-wardrobe').textContent])""")
    assert page.js("""[...document.querySelectorAll('.appear-note:not([hidden])')]
      .some(n => n.textContent.includes('персонаж и гардероб не изменены'))""")
    assert calls(page, "/visual/preview") == [["POST", "/visual/preview", {
        "sex": "m", "age": 30, "appearance_prompt": "Синий жакет",
        "outfit_mode": "casual", "mode": "full_body_outfit",
    }]]
    assert writes(page) == [["PATCH", "/characters/1/outfit"], ["POST", "/visual/preview"]]


def test_inventory_sale_refreshes_from_market(open_page):
    key = "POST /market/offers"
    page = open_page(390, 844, route="inventory", overrides={
        key: _reply({"id": 9001}, hold=True),
    })
    wait(page, "!!document.querySelector('.inv-item')")
    page.js("""document.querySelector('.inv-item[data-object-id="1"]').click();
      const price = document.querySelector('.inv-sell-row input');
      price.value = '40';
      price.dispatchEvent(new Event('input'));
      document.querySelector('#inv-sell').click();""")
    wait(page, "document.querySelector('#inv-sell').disabled")
    reply(page, "GET /market/offers?status=active", _reply([{"object_id": 1, "price": 40}]))
    release(page, key)
    wait(page, "document.querySelector('.inv-item[data-object-id=\"1\"]')"
               "?.textContent.includes('лот 40 ₽')")
    assert "Предмет выставлен" in page.js("document.querySelector('#toast').textContent")
    assert not page.js("!!document.querySelector('#inv-sell')")
    assert [row for row in calls(page, "/market/offers") if row[0] == "POST"] == [
        ["POST", "/market/offers", {"object_id": 1, "price": 40}],
    ]
    assert writes(page) == [["POST", "/market/offers"]]
    assert not calls(page, "/weather")
