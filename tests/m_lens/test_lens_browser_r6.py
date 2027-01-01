"""R6 (#504) D10(a) browser regressions — server-simulation labels.

The observation service is simulated at the fetch boundary (m441 shim);
the production app.js + lens-controller.js run in real Chromium.
Scenarios: a repeated identical gesture while pending coalesces to one
POST, and a poll response with a mismatched observation id commits no
substituted frame.
"""

import json

import pytest
from tests.m441 import test_thoughts_browser as browser
from tests.m441.test_thoughts_browser import _calls, _reply
from tests.m452.test_living_map_wave4 import _world
from tests.m_lens.test_lens_browser import (
    BUTTON,
    CARD,
    IMAGE,
    ISLAND,
    OBS,
    _box,
    _card_text,
    _click_at,
    _observation,
    _point,
    _post_reply,
    _posts,
)

thoughts_page = browser.open_page


@pytest.fixture
def open_page(monkeypatch, request):
    monkeypatch.setattr(browser, "ENTRY_SUFFIX", b"\nexport { rerenderLivingMap };\n")
    return request.getfixturevalue("thoughts_page")


def _open_lens_on_world(page):
    _click_at(page, _point(_box(page, BUTTON)))
    assert page.js(f"document.querySelector('{BUTTON}').getAttribute('aria-pressed')") == "true"
    page.wait_js("document.querySelector('.map-base').naturalWidth > 0")
    return _point(_box(page, '.anchor[data-loc-id="1"] .dot'))


def test_repeated_identical_gesture_coalesces_while_pending(open_page):
    """Server-simulation: POST held pending; the same marker gesture twice
    must produce exactly one POST (no double submit), then ready renders."""
    page = _world(open_page, 1920, 1080, flag=False)
    marker = _open_lens_on_world(page)
    _post_reply(page, _observation(71, "pending"), 202, hold=True)
    _click_at(page, marker)
    page.wait_js(f"!!window.__held['POST {OBS}']")
    # Instrument the capture-phase pointerup path the lens handler uses:
    # the second gesture must provably reach the page handler before the
    # single-POST assertion means anything.
    page.js("""window.__lensPointerUps = 0;
      window.addEventListener('pointerup', () => { window.__lensPointerUps += 1; }, true);""")
    _click_at(page, marker)
    page.wait_js("window.__lensPointerUps >= 1")
    page.js("new Promise(resolve => setTimeout(resolve, 300))", await_promise=True)
    assert page.js("window.__lensPointerUps") >= 1
    assert "Готовим снимок" in _card_text(page)
    assert len(_posts(page)) == 1
    ready = _observation(71, "ready", asset={"url": ISLAND, "mime": "image/jpeg"})
    page.js(f"window.__api['GET {OBS}/71'] = {json.dumps(_reply(ready))}")
    page.js(f"window.__held['POST {OBS}']()")
    page.wait_js(f"document.querySelector('{IMAGE}')?.naturalWidth > 0")
    assert len(_posts(page)) == 1
    assert not any(row[0] == "POST" for row in _calls(page, "/actions"))


def test_poll_id_mismatch_shows_no_substituted_frame(open_page):
    """Server-simulation: the poll GET answers a different observation id;
    the client must not render that substituted frame."""
    page = _world(open_page, 1920, 1080, flag=False)
    marker = _open_lens_on_world(page)
    _post_reply(page, _observation(71, "pending"), 202, hold=True)
    _click_at(page, marker)
    page.wait_js(f"!!window.__held['POST {OBS}']")
    evil = _observation(999, "ready", asset={"url": ISLAND, "mime": "image/jpeg"})
    page.js(f"window.__api['GET {OBS}/71'] = {json.dumps(_reply(evil))}")
    page.js(f"window.__held['POST {OBS}']()")
    page.wait_js(
        f"document.querySelector('{CARD}').innerText.includes('Не удалось получить снимок')",
        timeout=8,
    )
    assert not page.js(f"!!document.querySelector('{IMAGE}')")
    assert len(_posts(page)) == 1
    assert len(_calls(page, f"{OBS}/71")) == 1
    assert not any(row[0] == "POST" for row in _calls(page, "/actions"))
