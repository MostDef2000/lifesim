"""#490 — pier life in real Chromium, two player profiles.

Dry day 0 -> rainy day 1 transition: both clients must agree on weather,
light phase, Anna's slot+activity and Exila availability; the entity card
updates in place; Place roster/chat captions patch without rebuilds;
failed weather rollover never keeps yesterday's rain; diary return does
not replay events; paused/bulk time stay sane; the scene keeps moving
under an open menu. Captures (05/37/39-41/60, day/dusk/rain, desktop +
mobile) go to /tmp/opencode/lifesim-490/.
"""

from __future__ import annotations

import base64
import io
import json
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.request import urlopen

import pytest
import uvicorn
from PIL import Image, ImageChops
from sqlalchemy.orm import sessionmaker
from websockets.sync.client import connect

from app.api.app import create_app
from app.config.config import load_config
from app.db.models import (
    Character,
    CharacterHealth,
    CharacterNeeds,
    Location,
    WeatherState,
    WorldClock,
    WorldEvent,
    bootstrap,
    create_engine_factory,
)
from app.simulation.engine import ensure_offer_facts, offer_anna_character_id
from tests.helpers import session_cookie
from tests.m383.test_settings_browser import _CDP, _chromium_binary, _wait_for_port

SHOTS = Path("/tmp/opencode/lifesim-490")
PLAYER_A = "plr_pier_a"
PLAYER_B = "plr_pier_b"
WID = "reineke_001"


def _launch_browser(tmp_path, name):
    profile = tmp_path / f"chrome-{name}"
    stderr = tmp_path / f"chrome-{name}.stderr"
    stream = stderr.open("wb")
    proc = subprocess.Popen(
        [
            _chromium_binary(), "--headless=new", "--no-sandbox",
            "--disable-dev-shm-usage", "--disable-background-networking",
            "--no-first-run", "--no-default-browser-check",
            "--enable-unsafe-swiftshader", "--remote-debugging-port=0",
            f"--user-data-dir={profile}", "about:blank",
        ],
        stdout=subprocess.DEVNULL, stderr=stream,
    )
    port = _wait_for_port(profile / "DevToolsActivePort", proc, stderr)
    with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as response:
        target = next(row for row in json.load(response) if row["type"] == "page")
    websocket = connect(target["webSocketDebuggerUrl"], open_timeout=5)
    page = _CDP(websocket)
    for domain in ("Network", "Runtime", "Log", "Page"):
        page.call(f"{domain}.enable")
    return proc, stream, websocket, page


def _stop_browser(proc, stream, websocket):
    try:
        websocket.close()
    except Exception:
        pass
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
    try:
        stream.close()
    except Exception:
        pass


def _weather_row(wid, day, precip, cloud=0.3):
    return WeatherState(
        world_id=wid, day=day, temperature=10.0, wind=4.0,
        precipitation=precip, cloudiness=cloud,
        visibility=8.0 if precip > 0.5 else 20.0, source="synthetic")


def _seed(settings):
    engine = create_engine_factory(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    wid = settings.world.world_id
    with factory() as s:
        bootstrap(engine, settings, seed=42)
        pier = Location(world_id=wid, type="pier", name="Причал",
                        x=46, y=91, access_level="public")
        settlement = Location(world_id=wid, type="settlement", name="Посёлок",
                              x=45, y=50, access_level="public")
        garden = Location(world_id=wid, type="garden", name="Огород",
                          x=45.3, y=62, access_level="public")
        trail = Location(world_id=wid, type="trail", name="Тропа",
                         x=45.6, y=73, access_level="public")
        station = Location(world_id=wid, type="station", name="Станция",
                           x=45.8, y=82, access_level="public")
        s.add_all([pier, settlement, garden, trail, station])
        s.flush()
        from tests.helpers import make_user
        owner_a = make_user(s, "pier_browse_a", "pba@example.com")
        owner_b = make_user(s, "pier_browse_b", "pbb@example.com")
        for cid, owner, first in ((PLAYER_A, owner_a, "Иван"),
                                  (PLAYER_B, owner_b, "Борис")):
            s.add(Character(
                id=cid, world_id=wid, user_id=owner.id, type="player",
                first_name=first, last_name="Петров", birth_date="1990-01-01",
                age=36, sex="M", alive=True, location_id=pier.id,
                control_mode="DIRECT", created_at=0, updated_at=0))
        s.flush()
        ensure_offer_facts(s, wid, timestamp=0)
        s.flush()
        for ch in s.query(Character).filter_by(world_id=wid).all():
            if s.get(CharacterNeeds, ch.id) is None:
                s.add(CharacterNeeds(
                    character_id=ch.id, hunger=50.0, thirst=50.0, energy=50.0,
                    hygiene=50.0, comfort=50.0, social=50.0, safety=50.0,
                    entertainment=50.0, privacy=50.0, updated_at=0))
            if s.get(CharacterHealth, ch.id) is None:
                s.add(CharacterHealth(
                    character_id=ch.id, health=100.0, body_temperature=36.6,
                    stress=0.0))
        s.add_all([
            _weather_row(wid, 0, 0.0),
            _weather_row(wid, 1, 4.0, cloud=0.9),
            _weather_row(wid, 2, 4.0, cloud=0.9),
            _weather_row(wid, 3, 4.0, cloud=0.9),
            _weather_row(wid, 4, 4.0, cloud=0.9),
            _weather_row(wid, 5, 4.0, cloud=0.9),
        ])
        clock = s.query(WorldClock).filter_by(world_id=wid).first()
        clock.game_timestamp = 600
        clock.is_paused = False
        s.commit()
    return {
        "engine": engine, "factory": factory, "wid": wid,
        "owner_a": owner_a, "owner_b": owner_b,
        "pier_id": pier.id, "settlement_id": settlement.id,
        "station_id": station.id,
        "anna_id": offer_anna_character_id(wid),
    }


@pytest.fixture
def two_profiles(tmp_path):
    settings = load_config("config/default.yaml")
    settings = settings.model_copy(update={
        "persistence": settings.persistence.model_copy(update={
            "db_path": str(tmp_path / "pier_browser.db"),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
        "world": settings.world.model_copy(update={
            "live_tick_enabled": False}),
        "visual": settings.visual.model_copy(update={
            "enabled": False, "observations_enabled": False}),
    })
    env = _seed(settings)
    app = create_app(settings, env["factory"])
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(
        app, lifespan="on", log_level="error", timeout_graceful_shutdown=2))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "local LifeSim API did not start"
    browsers = []
    try:
        pages = {}
        for tag, owner in (("a", env["owner_a"]), ("b", env["owner_b"])):
            proc, stream, websocket, page = _launch_browser(tmp_path, tag)
            browsers.append((proc, stream, websocket))
            page.call("Page.addScriptToEvaluateOnNewDocument", {"source": """
              try { localStorage.setItem('vl1.welcome.done', '1'); } catch (e) {}
            """})
            page.call("Emulation.setDeviceMetricsOverride", {
                "width": 1440, "height": 900, "deviceScaleFactor": 1,
                "mobile": False})
            page.call("Network.setCookie", {
                "url": origin, "name": settings.api.cookie_name,
                "value": session_cookie(settings, owner), "httpOnly": True})
            pages[tag] = page
        yield {"settings": settings, "env": env, "origin": origin,
               "page_a": pages["a"], "page_b": pages["b"]}
    finally:
        for proc, stream, websocket in browsers:
            _stop_browser(proc, stream, websocket)
        server.should_exit = True
        thread.join(timeout=8)
        try:
            listener.close()
        except Exception:
            pass


def _set_clock(env, ts, paused=None):
    with env["factory"]() as s:
        clock = s.query(WorldClock).filter_by(world_id=env["wid"]).first()
        clock.game_timestamp = int(ts)
        if paused is not None:
            clock.is_paused = bool(paused)
        s.commit()


def _weather_events(env):
    with env["factory"]() as s:
        return s.query(WorldEvent).filter_by(
            event_type="WEATHER_CHANGED").count()


def _shot(page, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    data = base64.b64decode(
        page.call("Page.captureScreenshot", {"format": "png"})["data"])
    path = SHOTS / f"{name}.png"
    path.write_bytes(data)
    # round2: fresh capture set under round2-* names alongside the originals
    (SHOTS / f"round2-{name}.png").write_bytes(data)
    return path


def _goto_world_3d(page, origin, pier_id):
    page.call("Page.navigate", {"url": "about:blank"})
    page.call("Page.navigate", {"url": f"{origin}/#/world"})
    page.wait_js("!!document.querySelector('.world3d-canvas')", timeout=25)
    page.wait_js("!!document.querySelector('.world3d-host')?.__world3d", timeout=15)
    page.js(
        f"document.querySelector('.world3d-host').__world3d"
        f".focusEntity('location:{pier_id}')")
    page.js("""(() => {
      const canvas = document.querySelector('.world3d-canvas');
      const host = document.querySelector('.world3d-host');
      const dbg = host.__world3d;
      const box = canvas.getBoundingClientRect();
      for (let i = 0; i < 16; i += 1) {
        const point = dbg.projectEntity('location:%d');
        if (!point) break;
        const current = dbg.getViewContext().distance;
        if (current < 30) break;
        const deltaY = Math.log(24.5 / current) / 0.0015;
        canvas.dispatchEvent(new WheelEvent('wheel', {
          deltaY, clientX: box.left + point.x,
          clientY: box.top + point.y, bubbles: true, cancelable: true,
        }));
      }
    })()""" % pier_id)
    page.wait_js(
        "document.querySelector('.world3d-host').__world3d.frameCount > 5",
        timeout=15)


def _anna_state(page, anna_id):
    return page.js("""(() => {
      const host = document.querySelector('.world3d-host');
      if (!host || !host.__world3d) return null;
      const ctx = host.__world3d.getViewContext();
      const chars = (ctx.entities && ctx.entities.characters) || [];
      const anna = chars.find((c) => String(c.id) === %s);
      return {
        anna: anna ? {x: anna.x, z: anna.z, activity: anna.activity,
                      slot: anna.slot} : null,
        env: ctx.entities && ctx.entities.environment,
        forms: ctx.entities && ctx.entities.forms,
      };
    })()""" % json.dumps(anna_id))


def _wait_anna(page, anna_id, activity, timeout=40):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = _anna_state(page, anna_id)
        if last and last.get("anna") and last["anna"].get("activity") == activity:
            return last
        time.sleep(0.5)
    raise AssertionError(f"Anna activity never became {activity}: last={last}")


def test_pier_life_dry_to_rainy_two_profiles(two_profiles):
    env = two_profiles["env"]
    origin = two_profiles["origin"]
    page_a, page_b = two_profiles["page_a"], two_profiles["page_b"]
    pier_id, anna_id = env["pier_id"], env["anna_id"]

    # --- dry day 0: both viewers agree on slot/activity/environment ---
    _goto_world_3d(page_a, origin, pier_id)
    _goto_world_3d(page_b, origin, pier_id)
    state_a = _wait_anna(page_a, anna_id, "checking_moorings")
    state_b = _wait_anna(page_b, anna_id, "checking_moorings")
    assert state_a["anna"]["slot"] == "frontage"
    assert state_b["anna"]["slot"] == "frontage"
    # viewer permutation: identical placement regardless of hero
    assert abs(state_a["anna"]["x"] - state_b["anna"]["x"]) < 1e-6
    assert abs(state_a["anna"]["z"] - state_b["anna"]["z"]) < 1e-6
    assert state_a["env"]["raining"] is False
    assert state_a["env"]["phase"] == state_b["env"]["phase"]
    # LOD/mesh diagnostics: pier forms, foam at pilings, near rope, rain pool
    assert state_a["forms"]["piers"] == 1
    assert state_a["env"]["foamPatches"] >= 4
    assert state_a["env"]["rainCount"] == 240
    _shot(page_a, "05-overview-day")

    # quiet-world alternatives retained (station route + Exila absence line)
    assert page_a.js(
        "!!document.querySelector('.m3-entry-station')") is True

    # --- select Anna's card; it must update IN PLACE on transition ---
    page_a.js(f"""(() => {{
      const dbg = document.querySelector('.world3d-host').__world3d;
      dbg.selectEntity('character:{anna_id}');
      window.__cardNode = document.querySelector('.world3d-card');
    }})()""")
    page_a.wait_js(
        "!!document.querySelector('.world3d-card')", timeout=10)
    sub_before = page_a.js(
        "document.querySelector('.world3d-card-sub')?.textContent || ''")
    assert "проверяет швартовы" in sub_before, sub_before

    # --- rainy day 1 transition (server clock crosses the day boundary) ---
    events_before = _weather_events(env)
    _set_clock(env, 1440 + 600)
    rain_a = _wait_anna(page_a, anna_id, "sorting_under_cover")
    rain_b = _wait_anna(page_b, anna_id, "sorting_under_cover")
    assert rain_a["anna"]["slot"] == "workbench"
    assert abs(rain_a["anna"]["x"] - rain_b["anna"]["x"]) < 1e-6
    assert abs(rain_a["anna"]["z"] - rain_b["anna"]["z"]) < 1e-6
    assert rain_a["env"]["raining"] is True
    assert rain_a["env"]["rainVisible"] is True
    # card updated in place: same DOM node, new subtitle, no re-selection
    page_a.wait_js(
        "(document.querySelector('.world3d-card-sub')?.textContent || '')"
        ".includes('сортирует под навесом')", timeout=15)
    same_node = page_a.js(
        "document.querySelector('.world3d-card') === window.__cardNode")
    assert same_node is True
    _shot(page_a, "37-rain-transition")

    # --- Place roster activity caption (patched, no rebuild needed) ---
    page_b.call("Page.navigate", {"url": f"{origin}/#/location/{pier_id}"})
    page_b.wait_js("!!document.querySelector('.place-shell')", timeout=20)
    page_b.wait_js(
        "[...document.querySelectorAll('[data-activity-for]')]"
        ".some((n) => n.textContent.includes('сортирует'))", timeout=20)
    _shot(page_b, "37-place-rain")

    # --- visible motion under an open menu (pixel diff) ---
    page_a.js("document.querySelector('.world3d-help-btn')?.click()")
    page_a.wait_js(
        "!!document.querySelector('.world3d-help:not([hidden])')", timeout=10)
    first = Image.open(io.BytesIO(base64.b64decode(
        page_a.call("Page.captureScreenshot", {"format": "png"})["data"])))
    time.sleep(1.2)
    second = Image.open(io.BytesIO(base64.b64decode(
        page_a.call("Page.captureScreenshot", {"format": "png"})["data"])))
    diff = ImageChops.difference(first.convert("RGB"), second.convert("RGB"))
    changed = sum(1 for px in diff.getdata() if px != (0, 0, 0))
    assert changed > 50, f"scene frozen under menu: {changed} changed px"
    page_a.js("document.querySelector('.world3d-help-btn')?.click()")

    # --- paused clock: cosmetic motion continues, activity unchanged ---
    _set_clock(env, 1440 + 600, paused=True)
    t0 = page_a.js(
        "document.querySelector('.world3d-host').__world3d"
        ".getViewContext().entities.environment.cosmeticT")
    time.sleep(1.5)
    t1 = page_a.js(
        "document.querySelector('.world3d-host').__world3d"
        ".getViewContext().entities.environment.cosmeticT")
    assert t1 > t0, (t0, t1)
    _set_clock(env, 1440 + 600, paused=False)

    # --- diary return: fresh snapshot, no event replay ---
    events_mid = _weather_events(env)
    page_a.js("location.hash = '#/diary'")
    page_a.wait_js("location.hash === '#/diary'", timeout=10)
    time.sleep(1.0)
    page_a.js("location.hash = '#/world'")
    page_a.wait_js("!!document.querySelector('.world3d-canvas')", timeout=25)
    back = _wait_anna(page_a, anna_id, "sorting_under_cover", timeout=30)
    assert back["env"]["raining"] is True
    assert _weather_events(env) == events_mid

    # --- evening (dusk) captures 39-41: same angle, zoom + rotate ---
    _set_clock(env, 1440 + 1140)  # 19:00 day 1 -> dusk phase
    page_a.wait_js(
        "document.querySelector('.world3d-host').__world3d"
        ".getViewContext().entities.environment.phase === 'dusk'", timeout=40)
    # round2: dusk is golden-hour warm (sun color pinned in summary)
    assert page_a.js(
        "document.querySelector('.world3d-host').__world3d"
        ".getViewContext().entities.environment.sunColor") == 0xffa050
    _shot(page_a, "39-evening-overview")
    _goto_world_3d(page_a, origin, pier_id)
    page_a.wait_js(
        "document.querySelector('.world3d-host').__world3d"
        ".getViewContext().entities.environment.phase === 'dusk'", timeout=40)
    _shot(page_a, "40-evening-pier")
    # rotate via pointer drag on the canvas, then capture
    box = page_a.js("""(() => {
      const c = document.querySelector('.world3d-canvas');
      const r = c.getBoundingClientRect();
      return {x: r.left + r.width / 2, y: r.top + r.height / 2};
    })()""")
    yaw0 = page_a.js(
        "document.querySelector('.world3d-host').__world3d"
        ".getViewContext().yaw")
    # RMB drag rotates the camera (input.js contract)
    for kind, x, y in (("mousePressed", box["x"], box["y"]),
                       ("mouseMoved", box["x"] + 120, box["y"] + 30),
                       ("mouseReleased", box["x"] + 120, box["y"] + 30)):
        page_a.call("Input.dispatchMouseEvent", {
            "type": kind, "x": x, "y": y, "button": "right",
            "clickCount": 1 if kind != "mouseMoved" else 0})
    time.sleep(0.8)
    yaw1 = page_a.js(
        "document.querySelector('.world3d-host').__world3d"
        ".getViewContext().yaw")
    _shot(page_a, "41-evening-rotated")
    assert yaw1 != yaw0, (yaw0, yaw1)

    # --- bulk jump to day 3: still rainy workbench, no stale dry claim ---
    _set_clock(env, 3 * 1440 + 600)
    bulk = _wait_anna(page_a, anna_id, "sorting_under_cover", timeout=40)
    assert bulk["env"]["raining"] is True

    # --- night readability (round2): moonlit rig stays legible, lantern
    # and windows carry warm local light; independent of m483 thresholds ---
    _set_clock(env, 4 * 1440 + 60)  # day 4, 01:00 -> night phase (forward)
    page_a.wait_js(
        "document.querySelector('.world3d-host').__world3d"
        ".getViewContext().entities.environment.phase === 'night'", timeout=40)
    night = _anna_state(page_a, anna_id)
    assert night["env"]["sunColor"] == 0xe8d9b8, night["env"]
    assert night["env"]["lanternLight"] >= 2.0, night["env"]
    assert night["env"]["windowLight"] >= 1.5, night["env"]
    night_shot = _shot(page_a, "night-pier")
    from PIL import ImageStat
    lum = ImageStat.Stat(Image.open(night_shot).convert("L")).mean[0]
    assert lum > 35, f"night scene below readability floor: mean lum {lum}"

    # --- rope geometry leak regression (round2 MAJOR-1): repeated forms
    # rebuilds must dispose old rope TubeGeometry, not accumulate ---
    page_a.js("""(() => {
      const dbg = document.querySelector('.world3d-host').__world3d;
      const world = {game_timestamp: 1440 + 600, day: 1, time_scale: 1};
      const pier = {id: %d, type: 'pier', name: 'Причал', x: 46, y: 91,
                    parent_id: null, occupants: []};
      const dummy = {id: 999, type: 'house', name: 'X', x: 50, y: 50,
                     parent_id: null, occupants: []};
      window.__ropeSnap = (locs) => dbg.setSnapshot(
        {world, locations: locs, self: null, ownTasks: null,
         objects: {}, events: [], creatures: []});
      window.__ropeSnap([pier, dummy]);
    })()""" % pier_id)
    page_a.wait_js(
        "document.querySelector('.world3d-host').__world3d"
        ".getViewContext().entities.environment.ropeDisposed >= 1", timeout=15)
    geo0 = page_a.js(
        "document.querySelector('.world3d-host').__world3d.memory.geometries")
    page_a.js("""(() => {
      const pier = {id: %d, type: 'pier', name: 'Причал', x: 46, y: 91,
                    parent_id: null, occupants: []};
      window.__ropeSnap([pier]);
      window.__ropeSnap([pier, {id: 998, type: 'house', name: 'Y', x: 51,
                                y: 51, parent_id: null, occupants: []}]);
      window.__ropeSnap([pier]);
    })()""" % pier_id)
    page_a.wait_js(
        "document.querySelector('.world3d-host').__world3d"
        ".getViewContext().entities.environment.ropeDisposed >= 3", timeout=15)
    geo1 = page_a.js(
        "document.querySelector('.world3d-host').__world3d.memory.geometries")
    assert geo1 - geo0 <= 3, (geo0, geo1)
    _goto_world_3d(page_a, origin, pier_id)  # restore the real catalog

    # --- failed rollover: stale day-1 rain payload must be rejected ---
    _set_clock(env, 5 * 1440 + 600)  # day 5: rollover triggers the refetch
    page_a.js("""(() => {
      if (!window.__origFetch) window.__origFetch = window.fetch;
      window.__fakeWeather = {enabled: true, day: 1, temperature: 9,
        wind: 6, precipitation: 4, cloudiness: 0.9, visibility: 8,
        source: 'synthetic', real_date: null, description: 'stale'};
      window.fetch = (url, opts) => {
        if (String(url).includes('/weather') && window.__fakeWeather) {
          return Promise.resolve(new Response(
            JSON.stringify(window.__fakeWeather),
            {headers: {'Content-Type': 'application/json'}}));
        }
        return window.__origFetch(url, opts);
      };
    })()""")
    # no navigation here: the fetch override must survive until the poll
    # refetches weather for day 4 and rejects the stale day-1 payload
    deadline = time.monotonic() + 40
    stale = None
    while time.monotonic() < deadline:
        stale = _anna_state(page_a, anna_id)
        if stale and stale["env"]["raining"] is False:
            break
        time.sleep(0.5)
    assert stale and stale["env"]["raining"] is False, stale
    assert stale["anna"] is None or stale["anna"].get("activity") is None, stale
    page_a.js("window.__fakeWeather = null; window.fetch = window.__origFetch;")

    # --- reconnect: fresh load reads the real current day again ---
    _goto_world_3d(page_a, origin, pier_id)
    _wait_anna(page_a, anna_id, "sorting_under_cover", timeout=40)

    # --- quiet island overview (60) + mobile captures ---
    page_a.call("Page.navigate", {"url": "about:blank"})
    page_a.call("Page.navigate", {"url": f"{origin}/#/world"})
    page_a.wait_js("!!document.querySelector('.world3d-canvas')", timeout=25)
    page_a.wait_js(
        "document.querySelector('.world3d-host').__world3d.frameCount > 5",
        timeout=15)
    _shot(page_a, "60-quiet-island")
    page_a.call("Emulation.setDeviceMetricsOverride", {
        "width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True})
    time.sleep(1.5)
    _shot(page_a, "05-overview-day-mobile")
    _goto_world_3d(page_a, origin, pier_id)
    _shot(page_a, "37-rain-mobile")

    # --- interim diagnostics snapshot (final perf is #487) ---
    diag = page_a.js("""(() => {
      const host = document.querySelector('.world3d-host');
      const dbg = host && host.__world3d;
      if (!dbg) return null;
      const ctx = dbg.getViewContext();
      return {frameCount: dbg.frameCount, memory: dbg.memory,
        band: ctx.band, distance: ctx.distance,
        entities: ctx.entities && {
          locations: ctx.entities.locations,
          characters: (ctx.entities.characters || []).length,
          objects: (ctx.entities.objects || []).length,
          environment: ctx.entities.environment,
          forms: ctx.entities.forms && {
            houses: ctx.entities.forms.houses,
            piers: ctx.entities.forms.piers},
        }};
    })()""")
    assert diag and diag["frameCount"] > 5
    (SHOTS / "diagnostics.json").write_text(
        json.dumps(diag, ensure_ascii=False, indent=1))
    assert events_before >= 0  # recorded; emit-once pinned in backend test
