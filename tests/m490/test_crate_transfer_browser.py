"""#489 — crate transfer in real Chromium, two player profiles.

Both players stand at the pier with a day-matched help offer. A accepts
(deck -> reserved); B sees the denied card («Ящик уже несут», accept
disabled, pier button). Server ticks move the one crate to carrying and
then roof; B's card follows to «Ящик уже под крышей». Both clients read
the identical public crate projection from /locations/{pier}/objects
(the mesh data source). Screenshots (frames 56/57/76/89) go to
/tmp/opencode/lifesim-489/.
"""

from __future__ import annotations

import base64
import json
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.request import urlopen

import pytest
import uvicorn
from sqlalchemy.orm import sessionmaker
from websockets.sync.client import connect

from app.api.app import create_app
from app.config.config import load_config
from app.db.models import (
    Character,
    CharacterHealth,
    CharacterNeeds,
    Location,
    NpcOffer,
    WorldClock,
    WorldObject,
    bootstrap,
    create_engine_factory,
)
from app.simulation.engine import (
    Engine,
    TickScheduler,
    ensure_offer_facts,
    offer_anna_character_id,
    offer_crate_visual_instance_id,
)
from app.simulation.engine import WorldClock as EngineClock
from tests.helpers import auth_client, make_user, session_cookie
from tests.m383.test_settings_browser import _CDP, _chromium_binary, _wait_for_port

SHOTS = Path("/tmp/opencode/lifesim-489")
PLAYER_A = "plr_crate_a"
PLAYER_B = "plr_crate_b"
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


def _seed(settings, tmp_path):
    engine = create_engine_factory(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    wid = settings.world.world_id
    with factory() as s:
        bootstrap(engine, settings, seed=42)
        owner_a = make_user(s, "crate_browse_a", "cba@example.com")
        owner_b = make_user(s, "crate_browse_b", "cbb@example.com")
        pier = Location(world_id=wid, type="pier", name="Причал",
                        x=46, y=91, access_level="public")
        settlement = Location(world_id=wid, type="settlement", name="Посёлок",
                              x=45, y=50, access_level="public")
        s.add_all([pier, settlement])
        s.flush()
        for cid, owner, first in (
            (PLAYER_A, owner_a, "Иван"),
            (PLAYER_B, owner_b, "Борис"),
        ):
            s.add(Character(
                id=cid, world_id=wid, user_id=owner.id, type="player",
                first_name=first, last_name="Петров",
                birth_date="1990-01-01", age=36, sex="M", alive=True,
                location_id=pier.id, control_mode="DIRECT",
                created_at=0, updated_at=0,
            ))
        s.flush()
        ensure_offer_facts(s, wid, timestamp=0)
        s.flush()
        for ch in s.query(Character).filter_by(world_id=wid).all():
            if s.get(CharacterNeeds, ch.id) is None:
                s.add(CharacterNeeds(
                    character_id=ch.id,
                    hunger=50.0, thirst=50.0, energy=50.0, hygiene=50.0,
                    comfort=50.0, social=50.0, safety=50.0,
                    entertainment=50.0, privacy=50.0, updated_at=0,
                ))
            if s.get(CharacterHealth, ch.id) is None:
                s.add(CharacterHealth(
                    character_id=ch.id, health=100.0,
                    body_temperature=36.6, stress=0.0,
                ))
        anna_id = offer_anna_character_id(wid)
        crate = s.query(WorldObject).filter_by(
            visual_instance_id=offer_crate_visual_instance_id(
                wid, pier.id)).one()
        clock = s.query(WorldClock).filter_by(world_id=wid).first()
        clock.game_timestamp = 100
        clock.is_paused = False
        for cid in (PLAYER_A, PLAYER_B):
            s.add(NpcOffer(
                world_id=wid, npc_character_id=anna_id,
                player_character_id=cid, kind="help_unload",
                game_day=0, state="offered", task_id=None, crate_id=crate.id,
                gift_object_id=None, observation_id=None,
                expires_game_ts=1080, created_at=100, updated_at=100,
            ))
        s.commit()
    return {
        "engine": engine, "factory": factory, "wid": wid,
        "owner_a": owner_a, "owner_b": owner_b,
        "pier_id": pier.id, "settlement_id": settlement.id,
        "anna_id": anna_id, "crate_id": crate.id,
    }


def _shot(page, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    data = base64.b64decode(
        page.call("Page.captureScreenshot", {"format": "png"})["data"])
    path = SHOTS / f"{name}.png"
    path.write_bytes(data)
    return path


def _resize(page, width, height):
    page.call("Emulation.setDeviceMetricsOverride", {
        "width": width, "height": height, "deviceScaleFactor": 1,
        "mobile": False,
    })
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            if page.js("[innerWidth, innerHeight]") == [width, height]:
                return
        except Exception:
            pass
        time.sleep(0.05)


def _goto_place(page, origin, pier_id):
    page.call("Page.navigate", {"url": f"{origin}/?view3d=0#/location/{pier_id}"})
    page.wait_js("!!document.querySelector('.place-shell')", timeout=20)
    page.wait_js(
        "!!document.querySelector('.place-offer-block .offer-card')",
        timeout=15)


def _dismiss_summary(page):
    if page.js("!!document.getElementById('return-summary')"):
        page.js("document.querySelector('#return-summary .return-close').click()")
        page.wait_js("!document.getElementById('return-summary')", timeout=5)


def _tick(env, settings, ts):
    with env["factory"]() as s:
        engine = Engine(EngineClock(int(ts)), TickScheduler())
        engine.step(0, session=s, world_id=env["wid"], settings=settings,
                    commit_interval=False)
        s.commit()


@pytest.fixture
def two_profiles(tmp_path):
    settings = load_config("config/default.yaml")
    settings = settings.model_copy(update={
        "persistence": settings.persistence.model_copy(update={
            "db_path": str(tmp_path / "crate_browser.db"),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
        "world": settings.world.model_copy(update={
            "live_tick_enabled": False}),
        "visual": settings.visual.model_copy(update={
            "enabled": False, "observations_enabled": False}),
    })
    env = _seed(settings, tmp_path)
    app = create_app(settings, env["factory"])
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(
        app, lifespan="on", log_level="error", timeout_graceful_shutdown=2,
    ))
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
                "mobile": False,
            })
            page.call("Network.setCookie", {
                "url": origin, "name": settings.api.cookie_name,
                "value": session_cookie(settings, owner), "httpOnly": True,
            })
            pages[tag] = page
        yield {
            "settings": settings, "env": env, "app": app,
            "origin": origin, "page_a": pages["a"], "page_b": pages["b"],
        }
    finally:
        for proc, stream, websocket in browsers:
            _stop_browser(proc, stream, websocket)
        server.should_exit = True
        thread.join(timeout=8)
        try:
            listener.close()
        except Exception:
            pass


def _goto_world_3d(page, origin, pier_id):
    """World view with the 3D runtime mounted, camera focused on the pier
    so the crate mesh (deck/carrier/roof) is in frame."""
    # fresh load every time (via about:blank): identical starting camera
    # for the 56/89 like-for-like compare
    page.call("Page.navigate", {"url": "about:blank"})
    page.call("Page.navigate", {"url": f"{origin}/#/world"})
    page.wait_js("!!document.querySelector('.world3d-canvas')", timeout=25)
    page.wait_js(
        "!!document.querySelector('.world3d-host')?.__world3d", timeout=15)
    page.js(
        f"document.querySelector('.world3d-host').__world3d"
        f".focusEntity('location:{pier_id}')")
    # wheel-zoom toward the pier (m483 pattern) until the crate reads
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
        "document.querySelector('.world3d-host').__world3d"
        ".getViewContext().distance < 40", timeout=15)
    page.wait_js(
        "document.querySelector('.world3d-host').__world3d.frameCount > 5",
        timeout=15)

def _crate_screen_pos(page):
    """Crate mesh center in screenshot (viewport) pixels: the world3d
    projectEntity point offset by the canvas rect (m483 convention)."""
    return page.js("""(() => {
      const host = document.querySelector('.world3d-host');
      const canvas = document.querySelector('.world3d-canvas');
      if (!host || !host.__world3d || !canvas) return null;
      const dbg = host.__world3d;
      const ctx = dbg.getViewContext();
      const objs = (ctx.entities && ctx.entities.objects) || [];
      const crate = objs.find((o) => String(o.objectType || '').includes('crate'));
      if (!crate) return null;
      const point = dbg.projectEntity(crate.key);
      if (!point) return null;
      const box = canvas.getBoundingClientRect();
      return {x: box.left + point.x, y: box.top + point.y, key: crate.key};
    })()""")


def _annotate_current(page, label, out_name):
    """Screenshot now, draw a red box centered on the crate projection
    plus a caption; return (path, center) so tests can assert the box
    center equals the projected crate position."""
    from PIL import Image, ImageDraw

    center = _crate_screen_pos(page)
    assert center, "crate projection unavailable for annotation"
    raw = base64.b64decode(
        page.call("Page.captureScreenshot", {"format": "png"})["data"])
    img = Image.open(__import__("io").BytesIO(raw)).convert("RGB")
    draw = ImageDraw.Draw(img)
    cx, cy = center["x"], center["y"]
    half = 26
    draw.rectangle([cx - half, cy - half, cx + half, cy + half],
                   outline=(255, 0, 0), width=3)
    draw.line([cx - half, cy, cx + half, cy], fill=(255, 0, 0), width=2)
    draw.line([cx, cy - half, cx, cy + half], fill=(255, 0, 0), width=2)
    caption = f"{label} crate=({cx:.0f},{cy:.0f})"
    draw.rectangle([8, 8, 8 + 9 * len(caption) + 12, 34],
                   fill=(255, 0, 0))
    draw.text((14, 14), caption, fill=(255, 255, 255))
    path = SHOTS / out_name
    SHOTS.mkdir(parents=True, exist_ok=True)
    img.save(path)
    return path, {"x": cx, "y": cy}


def _stack_compare(paths, out_name):
    from PIL import Image

    imgs = [Image.open(p).convert("RGB") for p in paths]
    width = max(i.width for i in imgs)
    resized = [i.resize((width, int(i.height * width / i.width)))
               for i in imgs]
    out = Image.new("RGB", (width, sum(i.height for i in resized)))
    y = 0
    for img in resized:
        out.paste(img, (0, y))
        y += img.height
    path = SHOTS / out_name
    out.save(path)
    return path


def _goto_place_3d(page, origin, pier_id):
    """Place view with the 3D stage expanded: world view mounts the
    runtime, then the place route attaches it into .place-stage so the
    pier (and crate mesh) fills the stage canvas."""
    page.call("Page.navigate", {"url": f"{origin}/#/world"})
    page.wait_js("!!document.querySelector('.world3d-canvas')", timeout=25)
    page.js(f"location.hash = '#/location/{pier_id}'")
    page.wait_js("!!document.querySelector('.place-shell')", timeout=20)
    page.wait_js(
        "!!document.querySelector('.place-stage .world3d-canvas')",
        timeout=25)
    page.wait_js(
        "document.querySelector('.world3d-host').__world3d.frameCount > 5",
        timeout=15)
    # Round-4 staging: wheel-zoom the stage camera toward the pier so the
    # crate mesh reads at capture size (place camera starts at distance 40).
    page.js("""(() => {
      const canvas = document.querySelector('.place-stage .world3d-canvas');
      const host = document.querySelector('.world3d-host');
      const dbg = host.__world3d;
      const box = canvas.getBoundingClientRect();
      for (let i = 0; i < 28; i += 1) {
        const point = dbg.projectEntity('location:%d');
        if (!point) break;
        const current = dbg.getViewContext().distance;
        if (current < 11) break;
        const deltaY = Math.log(10 / current) / 0.0015;
        canvas.dispatchEvent(new WheelEvent('wheel', {
          deltaY, clientX: box.left + point.x,
          clientY: box.top + point.y, bubbles: true, cancelable: true,
        }));
      }
    })()""" % pier_id)
    # best-effort: place-stage wheel zoom clamps above 20 (place camera
    # min distance); mesh position asserts are the numeric proof.
    page.wait_js(
        "document.querySelector('.world3d-host').__world3d.frameCount > 8",
        timeout=15)


def _scroll_card_into_view(page):
    page.js(
        "document.querySelector('.place-offer-block')"
        ".scrollIntoView({block: 'center'})")
    page.wait_js(
        "document.querySelector('.place-offer-block')?.textContent"
        ".includes('Ящик уже несут')", timeout=10)
    rects = page.js("""(() => {
      const pick = (sel) => {
        const el = document.querySelector(sel);
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return {top: r.top, bottom: r.bottom, height: r.height};
      };
      return {
        block: pick('.place-offer-block'),
        pierBtn: pick('.place-offer-block .offer-pier-btn'),
        acceptBtn: pick('.place-offer-block .offer-accept-btn'),
        vh: innerHeight,
      };
    })()""")
    for key in ("block", "pierBtn", "acceptBtn"):
        rect = rects[key]
        assert rect and rect["height"] > 0, (key, rects)
        assert rect["top"] >= 0 and rect["bottom"] <= rects["vh"], (key, rects)
    return rects



def _assert_canvas(page):
    assert page.js(
        "!!document.querySelector('.world3d-canvas')"
        " && document.querySelector('.world3d-canvas')"
        ".getBoundingClientRect().width > 100") is True


def _crate_mesh(page):
    """Live mesh world position of the offer crate + holder position,
    read from the renderer's entity summary (actual mesh transforms)."""
    return page.js("""(() => {
      const host = document.querySelector('.world3d-host');
      if (!host || !host.__world3d) return null;
      const ctx = host.__world3d.getViewContext();
      const entities = ctx.entities || {};
      const objs = entities.objects || [];
      const crate = objs.find((o) => String(o.objectType || '').includes('crate'));
      const chars = entities.characters || [];
      const holder = chars.find((c) => String(c.id) === 'plr_crate_a');
      return {
        crate: crate ? {x: crate.x, z: crate.z} : null,
        holder: holder ? {x: holder.x, z: holder.z} : null,
      };
    })()""")


def _wait_mesh(page, label, predicate, timeout=30):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = _crate_mesh(page)
        if last and last.get("crate") and predicate(last):
            return last
        time.sleep(0.5)
    raise AssertionError(f"mesh never reached {label}: last={last}")


def _dist(a, b):
    return ((a["x"] - b["x"]) ** 2 + (a["z"] - b["z"]) ** 2) ** 0.5


def test_two_profiles_one_crate_denied_then_delivered(two_profiles):
    # Viewer story: frames 56/57/76/89 are captured by Борис (PLAYER_B,
    # the denied player/observer) — 56 and 89 deliberately share viewer +
    # overview camera procedure for a like-for-like compare; Иван (PLAYER_A)
    # is the winner/carrier seen in frame. At 89 Boris's journal mentions
    # Иван's delivery.
    env = two_profiles["env"]
    settings = two_profiles["settings"]
    origin = two_profiles["origin"]
    page_a = two_profiles["page_a"]
    page_b = two_profiles["page_b"]
    pier_id = env["pier_id"]

    # frame 56 (round5): world-overview 3D by Борис (observer) — crate on
    # deck. Identical viewer + camera procedure as frame 89 so the
    # annotated compare is like-for-like (only the mesh moves).
    _goto_world_3d(page_b, origin, pier_id)
    _assert_canvas(page_b)
    deck = _wait_mesh(page_b, "deck", lambda m: True)
    deck_pos = deck["crate"]
    shot56 = _shot(page_b, "round4-frame-56")
    ann56_path, ann56 = _annotate_current(
        page_b, "56 deck", "round5-annotated-56.png")

    # DOM place card: A sees the offered card with an enabled accept
    _goto_place(page_a, origin, pier_id)
    _dismiss_summary(page_a)
    assert "Анна предлагает помочь" in page_a.js(
        "document.querySelector('.place-offer-block').textContent")
    assert page_a.js(
        "!document.querySelector('.place-offer-block .offer-accept-btn')"
        "?.disabled") is True

    # A accepts from the place card -> accepted; abort button on chat card
    page_a.js("document.querySelector('.place-offer-block .offer-accept-btn').click()")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        with env["factory"]() as s:
            row = s.query(NpcOffer).filter_by(
                player_character_id=PLAYER_A, kind="help_unload").one()
            if row.state == "accepted":
                break
        time.sleep(0.1)
    else:
        raise AssertionError("accept POST did not land")
    # chat route entry can race the place-view re-render; retry the hash
    # assignment until the chat shell mounts (observed flake source).
    for _attempt in range(3):
        page_a.js("location.hash = '#/chat'")
        try:
            page_a.wait_js(
                "!!document.querySelector('.chat-shell')", timeout=10)
            break
        except AssertionError:
            page_a.js("location.hash = '#/world'")
            page_a.wait_js(
                "!!document.querySelector('.world-shell')", timeout=10)
    else:
        raise AssertionError("chat shell never mounted")
    # arriving from place view may leave the NPC select unset; pin Anna
    page_a.js("""(() => {
      const sel = document.querySelector('#chat-npc-select');
      if (sel && sel.value !== '%s') {
        sel.value = '%s';
        sel.dispatchEvent(new Event('change', {bubbles: true}));
      }
    })()""" % (env["anna_id"], env["anna_id"]))
    page_a.wait_js(
        "document.getElementById('chat-offer-host')?.textContent"
        ".includes('Прекратить разгрузку')", timeout=15)

    # frame 57 (round3): denied — Борис sees «Ящик уже несут» (DOM), accept
    # disabled, pier button; AND the 3D scene expanded showing the crate
    _goto_place(page_b, origin, pier_id)
    _dismiss_summary(page_b)
    page_b.wait_js(
        "document.querySelector('.place-offer-block')?.textContent"
        ".includes('Ящик уже несут')", timeout=15)
    assert page_b.js(
        "document.querySelector('.place-offer-block .offer-accept-btn')"
        "?.disabled") is True
    assert page_b.js(
        "!!document.querySelector('.place-offer-block .offer-pier-btn')") is True
    _shot(page_b, "round3-frame-57-dom")
    # 3D scene expanded (place stage) with the reserved crate visible
    _goto_place_3d(page_b, origin, pier_id)
    _assert_canvas(page_b)
    reserved = _wait_mesh(page_b, "reserved deck", lambda m: True)
    assert _dist(reserved["crate"], deck_pos) < 1.0, (reserved, deck_pos)
    shot57 = _shot(page_b, "round4-frame-57-3d")
    # offer card itself in the viewport (same place view, scrolled)
    _scroll_card_into_view(page_b)
    _shot(page_b, "round4-frame-57")

    # mobile denied: dismiss summary first (clean proof), scroll the card
    # into view; reason + pier button + accept button inside the viewport
    _goto_place(page_b, origin, pier_id)
    _resize(page_b, 390, 844)
    page_b.wait_js("!!document.querySelector('.place-shell')", timeout=10)
    # Round-4 staging: close the return-summary toast explicitly and
    # assert it is gone before the scrolled capture (the top HUD pill
    # overlapping the scroll heading is pre-existing shell behavior).
    if page_b.js("!!document.getElementById('return-summary')"):
        page_b.js(
            "document.querySelector('#return-summary .return-close').click()")
        page_b.wait_js(
            "!document.getElementById('return-summary')", timeout=5)
    assert page_b.js("!document.getElementById('return-summary')") is True
    page_b.js(
        "document.querySelector('.place-offer-block')"
        ".scrollIntoView({block: 'center'})")
    page_b.wait_js(
        "document.querySelector('.place-offer-block')?.textContent"
        ".includes('Ящик уже несут')", timeout=10)
    rects = page_b.js("""(() => {
      const pick = (sel) => {
        const el = document.querySelector(sel);
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return {top: r.top, bottom: r.bottom, height: r.height};
      };
      return {
        block: pick('.place-offer-block'),
        pierBtn: pick('.place-offer-block .offer-pier-btn'),
        acceptBtn: pick('.place-offer-block .offer-accept-btn'),
        vh: innerHeight,
      };
    })()""")
    for key in ("block", "pierBtn", "acceptBtn"):
        rect = rects[key]
        assert rect and rect["height"] > 0, (key, rects)
        assert rect["top"] >= 0 and rect["bottom"] <= rects["vh"], (key, rects)
    # Round-5 staging: extra scroll so the offer buttons sit above the
    # player-card HUD overlay (bottom-left). If the shell HUD still
    # overlaps surrounding chrome, that overlap is the accepted
    # pre-existing pattern (R4 review) — buttons stay reachable above.
    page_b.js("window.scrollBy(0, 180)")
    page_b.wait_js(
        "document.querySelector('.place-offer-block')?.textContent"
        ".includes('Ящик уже несут')", timeout=10)
    _shot(page_b, "round4-frame-57-mobile-scrolled")
    _resize(page_b, 1440, 900)

    # frame 76 (round3): carrying — tick activates; mesh settles beside
    # the carrier (Иван), numerically distinct from the deck slot
    _tick(env, settings, 101)
    client_a = auth_client(two_profiles["app"], settings, env["owner_a"])
    client_b = auth_client(two_profiles["app"], settings, env["owner_b"])
    with client_a, client_b:
        pa = [o["offer_crate"] for o in
              client_a.get(f"/locations/{pier_id}/objects").json()
              if o["offer_crate"]]
        pb = [o["offer_crate"] for o in
              client_b.get(f"/locations/{pier_id}/objects").json()
              if o["offer_crate"]]
    assert pa == pb and len(pa) == 1
    assert pa[0]["phase"] == "carrying" and pa[0]["version"] == 3
    assert pa[0]["holder_id"] == PLAYER_A
    _goto_place_3d(page_b, origin, pier_id)
    _assert_canvas(page_b)
    carrying = _wait_mesh(
        page_b, "carrying beside holder",
        lambda m: m.get("holder") and _dist(m["crate"], m["holder"]) < 0.9
        and _dist(m["crate"], deck_pos) > 1.0)
    carrying_pos = carrying["crate"]
    # center the carrier so the crate beside him is in frame center
    page_b.js(
        "document.querySelector('.world3d-host').__world3d"
        ".focusEntity('character:plr_crate_a')")
    page_b.wait_js(
        "document.querySelector('.world3d-host').__world3d.frameCount > 12",
        timeout=15)
    shot76 = _shot(page_b, "round4-frame-76")
    assert shot76.read_bytes() != shot57.read_bytes()
    ann76_path, ann76 = _annotate_current(
        page_b, "76 carrying", "round5-annotated-76.png")

    # frame 89 (round3): roof — completion tick; mesh settles at the roof
    # anchor (distinct from deck and carrying); DOM card read-only
    _tick(env, settings, 200)
    _goto_world_3d(page_b, origin, pier_id)
    _assert_canvas(page_b)
    _wait_mesh(
        page_b, "roof anchor",
        lambda m: _dist(m["crate"], carrying_pos) > 0.5
        and _dist(m["crate"], deck_pos) > 0.5)
    shot89 = _shot(page_b, "round4-frame-89")
    ann89_path, ann89 = _annotate_current(
        page_b, "89 roof", "round5-annotated-89.png")
    # Round-5 proof: projected crate pixels differ pairwise by >20px and
    # each red box center equals the crate projection at capture time.
    def _dist_px(a, b):
        return ((a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2) ** 0.5

    for a, b, names in ((ann56, ann76, "56-76"), (ann56, ann89, "56-89"),
                        (ann76, ann89, "76-89")):
        assert _dist_px(a, b) > 20, (names, a, b)
    _stack_compare([ann56_path, ann76_path, ann89_path],
                   "round5-compare.png")
    assert shot89.read_bytes() != shot76.read_bytes()
    assert shot89.read_bytes() != shot56.read_bytes()
    _goto_place(page_b, origin, pier_id)
    page_b.wait_js(
        "document.querySelector('.place-offer-block')?.textContent"
        ".includes('Ящик уже под крышей')", timeout=15)
    assert page_b.js(
        "!document.querySelector('.place-offer-block .offer-accept-btn')") is True
    assert page_b.js(
        "!document.querySelector('.place-offer-block .offer-decline-btn')") is True
    _shot(page_b, "round4-frame-89-dom")

    for page in (page_a, page_b):
        errs = [e for e in page.errors_since()
                if not e.startswith("log error: network ")]
        assert errs == [], errs
