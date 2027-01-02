"""Pilot commerce and wardrobe in Chromium against the real HTTP API."""

import asyncio
import base64
import json
import os
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

import pytest
import uvicorn
from tests.helpers import auth_client, session_cookie
from tests.m383.test_settings_browser import _CDP, _chromium_binary, _wait_for_port
from tests.m399.test_arbiter import arbiter_env
from tests.m399.test_command_adapter_routes import _seed_wearable
from tests.m399.test_direct_writes import _flag_off_settings, _publish_generation, _seed_market
from tests.m440.test_goal_tasks_browser import _button, _enter, _tab_to
from tests.m452.test_living_map_wave4 import PLACES
from websockets.sync.client import connect

from app.api.app import create_app
from app.db.models import Character, Location, User

__all__ = ["arbiter_env"]

SHARED = Path("/home/mostdef/vibe/projects/ai-playground/shared/lifesim")
VIEWPORTS = [(1440, 900), (390, 844)]


@pytest.fixture
def chromium(tmp_path):
    profile, stderr = tmp_path / "chrome", tmp_path / "chrome.stderr"
    with stderr.open("wb") as stream, subprocess.Popen(
        [
            _chromium_binary(), "--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
            "--disable-gpu", "--disable-background-networking", "--remote-debugging-port=0",
            f"--user-data-dir={profile}", "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=stream,
    ) as process:
        try:
            port = _wait_for_port(profile / "DevToolsActivePort", process, stderr)
            with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as response:
                target = next(row for row in json.load(response) if row["type"] == "page")
            with connect(target["webSocketDebuggerUrl"], open_timeout=5) as websocket:
                page = _CDP(websocket)
                for domain in ("Network", "Runtime", "Log"):
                    page.call(f"{domain}.enable")
                yield page
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


@pytest.fixture
def pilot(arbiter_env, chromium, tmp_path):
    env = arbiter_env
    with env.factory.begin() as session:
        for place in PLACES:
            row = session.get(Location, place["id"])
            if row is None:
                row = Location(id=place["id"], world_id=env.world_id)
                session.add(row)
            row.type, row.name = place["type"], place["name"]
            row.x, row.y = place["x"], place["y"]

    @contextmanager
    def start(width, height, *, presence=False, balance=100, hold_buy=False):
        offer, item = _seed_market(env, balance=balance)
        settings = env.settings if presence else _flag_off_settings(env)
        settings = settings.model_copy(update={"visual": settings.visual.model_copy(update={
            "enabled": True, "transport": "stub", "storage_dir": str(tmp_path / "visual"),
        })})
        if presence:
            _publish_generation(env)
        else:
            with env.factory.begin() as session:
                session.get(Character, env.character_id).control_mode = "DIRECT"
        app = create_app(settings, env.factory)
        buy = f"/market/offers/{offer}/buy"
        entered, release = threading.Event(), threading.Event()

        async def hold_purchase(scope, receive, send):
            # Delay delivery to the real API, never substitute a commerce response.
            if hold_buy and scope.get("path") == buy and scope.get("method") == "POST":
                entered.set()
                assert await asyncio.to_thread(release.wait, 10), "test did not release buy"
            await app(scope, receive, send)

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                hold_purchase, lifespan="on", log_level="error", timeout_graceful_shutdown=2,
            ))
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [listener]}, daemon=True,
            )
            thread.start()
            try:
                deadline = time.monotonic() + 5
                while not server.started and thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert server.started, "local LifeSim API did not start"
                chromium.call("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False,
                })
                chromium.call("Network.setCookie", {
                    "url": origin, "name": settings.api.cookie_name,
                    "value": session_cookie(settings, env.owner), "httpOnly": True,
                })
                chromium.call("Page.navigate", {"url": f"{origin}/#/world"})
                chromium.wait_js("!!document.querySelector('.living-map')", timeout=5)
                assert chromium.js("[innerWidth, innerHeight]") == [width, height]
                _click(chromium, _button("Я освоился", "body"))
                client = auth_client(app, settings, env.owner)
                try:
                    yield client, buy, item, entered, release
                finally:
                    client.close()
            finally:
                release.set()
                # The real WS loop exits on session revocation, not a TCP close alone.
                with env.factory.begin() as session:
                    session.get(User, env.owner_id).session_generation = "fixture-finished"
                chromium.call("Page.navigate", {"url": "about:blank"})
                server.should_exit = True
                thread.join(timeout=8)
                assert not thread.is_alive(), "local LifeSim API did not stop"

    return start


def _q(selector):
    return f"document.querySelector({selector!r})"


def _key(page, target):
    page.wait_js(f"!!({target})", timeout=5)
    _tab_to(page, target)
    _enter(page)


def _click(page, target):
    page.wait_js(f"!!({target})", timeout=5)
    page.js(f"({target}).click()")


def _open_market(page):
    _click(page, _q('.world-pill a[href="#/shop"]'))
    page.wait_js("!!document.querySelector('#shop-balance')", timeout=5)


def _buy(page):
    _key(page, _button("Купить", "#shop-browse"))
    _key(page, _button("Купить за 30 ₽", "#shop-confirm"))


def _responses(page, method, path, count):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        page.js("location.hash")  # Drain CDP events through the command/reply loop.
        requests = [
            event["params"]["requestId"] for event in page.events
            if event["method"] == "Network.requestWillBeSent"
            and event["params"]["request"]["method"] == method
            and urlsplit(event["params"]["request"]["url"]).path == path
        ]
        statuses = [
            event["params"]["response"]["status"] for event in page.events
            if event["method"] == "Network.responseReceived"
            and event["params"]["requestId"] in requests
        ]
        finished = {
            event["params"]["requestId"] for event in page.events
            if event["method"] == "Network.loadingFinished"
        }
        if len(statuses) >= count and set(requests) <= finished:
            assert len(requests) == count, (path, requests, statuses)
            print(f"{method} {path}: {statuses}")
            if statuses == [409]:
                response = page.call("Network.getResponseBody", {"requestId": requests[0]})
                print(f"{path}: {json.loads(response['body'])['detail']}")
            return statuses
        time.sleep(0.03)
    pytest.fail(f"{method} {path}: expected {count} responses, got {statuses}")


def _layout_and_shot(page, name, width, height):
    assert page.js(
        "[document.documentElement.scrollWidth, document.body.scrollWidth]"
        ".every(w => w <= document.documentElement.clientWidth)"
    ), name
    if os.getenv("LIFESIM_M370_SCREENSHOTS") == "1":
        path = SHARED / f"lifesim-w5-pilot-{name}-{width}x{height}.png"
        path.write_bytes(base64.b64decode(page.call("Page.captureScreenshot")["data"]))
        print(path)


def _owned(client, env):
    response = client.get(f"/characters/{env.character_id}/inventory")
    assert response.status_code == 200, response.text
    return {row["id"]: row for row in response.json()}


def _balance(client, env):
    response = client.get(f"/characters/{env.character_id}")
    assert response.status_code == 200, response.text
    return response.json()["balance"]


@pytest.mark.parametrize("width,height", VIEWPORTS)
def test_island_market_clothes(chromium, pilot, arbiter_env, width, height):
    page, env = chromium, arbiter_env
    with pilot(width, height, hold_buy=True) as (client, buy, item, entered, release):
        _layout_and_shot(page, "island", width, height)
        _open_market(page)
        _key(page, _button("Купить", "#shop-browse"))
        assert not entered.is_set(), "opening confirmation bought the item"
        _layout_and_shot(page, "confirm", width, height)
        confirm = _button("Купить за 30 ₽", "#shop-confirm")
        _key(page, confirm)
        assert entered.wait(5)
        assert page.js(f"({confirm}).disabled")
        _enter(page)
        assert page.js(f"{_q('#shop-balance')}.innerText") == "100 ₽"
        assert _balance(client, env) == 100 and item not in _owned(client, env)
        release.set()
        assert _responses(page, "POST", buy, 1) == [200]
        page.wait_js(f"{_q('#shop-balance')}?.innerText === '70 ₽'", timeout=5)
        assert _balance(client, env) == 70 and item in _owned(client, env)

        _key(page, _button("Инвентарь", ".topbar"))
        card = _q(f'.inv-item[data-object-id="{item}"]')
        _key(page, card)
        assert page.js(f"{card}.getAttribute('aria-pressed')") == "true"
        assert page.js(f"{_q('#inv-wear')}.innerText") == "Надеть"
        page.js(f"{_q('#inv-search')}.focus()")
        page.call("Input.insertText", {"text": "zzz"})
        assert page.js(
            f"!({card}) && {_q('.inv-empty-filter')}.innerText.includes('Ничего не найдено')"
        )
        _key(page, _button("Сбросить фильтр", ".inventory-game-shell"))
        assert page.js(f"{card}.getAttribute('aria-pressed')") == "true"
        _key(page, _q("#inv-wear"))
        assert _responses(page, "POST", "/wear", 1) == [200]
        page.wait_js(f"{card}?.innerText.includes('надето')", timeout=5)
        assert _owned(client, env)[item]["worn"] is True
        _layout_and_shot(page, "worn", width, height)

        _key(page, _q('.inventory-game-shell a[href="#/appearance"]'))
        _key(page, _q("#appear-preview-go"))
        assert _responses(page, "POST", "/visual/preview", 1) == [200]
        image = _q(".appear-preview-img")
        page.wait_js(f"{image}?.naturalWidth > 0 && !{image}.hidden", timeout=8)
        _layout_and_shot(page, "preview", width, height)
        assert _owned(client, env)[item]["worn"] is True
        _click(page, _q(".appear-shell-back"))
        page.wait_js(f"{_q('.world-who-top .world-money')}?.innerText === '70 ₽'", timeout=5)
        assert page.js(f"{_q('#player-marker')}.dataset.locationId") == "1"
        assert _responses(page, "POST", "/wear", 1) == [200]
        assert _responses(page, "POST", buy, 1) == [200]
        # This player has no canonical portrait yet; the app already renders a fallback.
        assert [
            error for error in page.errors_since()
            if not (error.startswith("log error: network ") and "404" in error
                    and error.endswith(f"/visual/characters/{env.character_id}/portrait"))
        ] == []


@pytest.mark.parametrize("surface", ["market", "inventory"])
def test_present_autonomous_character_can_buy_and_wear(chromium, pilot, arbiter_env, surface):
    page, env = chromium, arbiter_env
    with pilot(1440, 900, presence=True) as (client, buy, _, _, _):
        page.wait_js(
            f"{_q('#presence-status')}?.innerText === 'Присутствие: в мире'", timeout=5,
        )
        if surface == "market":
            _open_market(page)
            _buy(page)
            status, state = _responses(page, "POST", buy, 1), _balance(client, env)
            expected = ([200], 70)
        else:
            item = _seed_wearable(env)
            page.js("location.hash = '#/inventory'")
            _key(page, _q(f'.inv-item[data-object-id="{item}"]'))
            _key(page, _q("#inv-wear"))
            status, state = _responses(page, "POST", "/wear", 1), bool(
                _owned(client, env)[item]["worn"]
            )
            expected = ([200], True)
        if status != expected[0]:
            _layout_and_shot(page, f"present-{surface}-refused", 1440, 900)
        assert (status, state) == expected


def test_market_insufficient_funds_then_stale_session(chromium, pilot, arbiter_env):
    page, env = chromium, arbiter_env
    with pilot(390, 844, balance=20) as (client, buy, item, _, _):
        page.js("location.hash = '#/inventory'")
        page.wait_js("document.querySelector('#app').innerText.includes('Пусто — купите')")
        assert "Ничего не найдено" not in page.js("document.querySelector('#app').innerText")
        page.js("location.hash = '#/world'")
        _open_market(page)
        _buy(page)
        assert _responses(page, "POST", buy, 1) == [402]
        page.wait_js(f"{_q('.shop-status')}?.innerText.includes('Недостаточно средств')")
        assert page.js("!!" + _q('.shop-status a[href="#/desire"]'))
        assert page.js(f"{_q('#shop-balance')}.innerText") == "20 ₽"
        assert _balance(client, env) == 20 and item not in _owned(client, env)
        _layout_and_shot(page, "insufficient", 390, 844)
        with env.factory.begin() as session:
            session.get(User, env.owner_id).session_generation = "revoked"
        _key(page, _button("Купить за 30 ₽", "#shop-confirm"))
        assert _responses(page, "POST", buy, 2) == [402, 401]
        page.wait_js("location.hash === '#/login' && !document.querySelector('#shop-confirm')")
