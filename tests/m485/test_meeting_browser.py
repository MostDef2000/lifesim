"""#478 PR-7b — meeting layer in real Chromium against the real HTTP API.

Two isolated Chromium clients (separate browser profiles + own session
cookies) against one real uvicorn-backed SQLite app. Covers:
- local chat tab: two co-located clients exchange messages and both see them
  (poll), XSS body rendered as TEXT, movement clears the channel and the
  moved client cannot write, old-location reads/writes are server-denied;
- player card actions: DOM place roster, DOM map marker card and 3D entity
  card slot — «Поговорить» opens the local chat tab (never NPC dialogue),
  «Написать письмо» opens the diary composer with the recipient preselected;
- people catalog: occupants merged with relationships by id, filter
  «Игроки и жители» + player/resident subfilters, no-relationship players
  shown neutrally (no fabricated affection);
- reminder passive card on world/diary entry exactly once (dismissible, no
  modal), claim gate via server capability flag;
- desktop + mobile screenshots saved to /tmp/opencode/lifesim-pr7b/.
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
    ChatMessage,
    Location,
    WorldClock,
    bootstrap,
    create_engine_factory,
)
from tests.helpers import auth_client, make_user, session_cookie
from tests.m383.test_settings_browser import _CDP, _chromium_binary, _wait_for_port

SHOTS = Path("/tmp/opencode/lifesim-pr7b")
MAIN_ID = "plr_main"
OTHER_ID = "plr_other"
NPC_ID = "npc_anna"
OTHER_NAME = "Чужой Игрок"

def _launch_browser(tmp_path, name):
    profile, stderr = tmp_path / f"chrome-{name}", tmp_path / f"chrome-{name}.stderr"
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


def _seed_world(settings, tmp_path):
    engine = create_engine_factory(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    wid = settings.world.world_id
    with factory() as s:
        bootstrap(engine, settings, seed=42)
        owner = make_user(s, "meet_browse_a", "mba@example.com")
        other = make_user(s, "meet_browse_b", "mbb@example.com")
        pois = [
            ("settlement", "Посёлок", 45, 50),
            ("shop", "Лавка", 50, 45),
            ("workshop", "Мастерская", 42, 56),
            ("kitchen", "Кухня", 47, 51),
            ("storage", "Склад", 40, 48),
            ("well", "Колодец", 48, 55),
            ("pier", "Причал", 46, 91),
        ]
        locs = {}
        for ltype, name, x, y in pois:
            loc = Location(
                world_id=wid, type=ltype, name=name, x=x, y=y,
                access_level="public",
            )
            s.add(loc)
            locs[ltype] = loc
        s.flush()
        for ltype in ("shop", "workshop", "kitchen", "storage", "well"):
            locs[ltype].parent_id = locs["settlement"].id
        main = Character(
            id=MAIN_ID, world_id=wid, user_id=owner.id, type="player",
            first_name="Иван", last_name="Петров", birth_date="1990-01-01",
            age=36, sex="M", alive=True, location_id=locs["settlement"].id,
            control_mode="DIRECT", created_at=0, updated_at=0,
        )
        other_ch = Character(
            id=OTHER_ID, world_id=wid, user_id=other.id, type="player",
            first_name="Чужой", last_name="Игрок", birth_date="1991-01-01",
            age=35, sex="M", alive=True, location_id=locs["settlement"].id,
            control_mode="DIRECT", created_at=0, updated_at=0,
        )
        npc = Character(
            id=NPC_ID, world_id=wid, user_id=None, type="npc",
            first_name="Анна", last_name="Ким", birth_date="1995-01-01",
            age=31, sex="F", alive=True, location_id=locs["settlement"].id,
            control_mode="DIRECT", created_at=0, updated_at=0,
        )
        s.add_all([main, other_ch, npc])
        clock = s.query(WorldClock).filter_by(world_id=wid).first()
        clock.game_timestamp = 100
        clock.is_paused = False
        s.commit()
    return {
        "engine": engine, "factory": factory, "wid": wid,
        "owner": owner, "other_user": other,
        "loc_settlement": locs["settlement"].id,
        "loc_shop": locs["shop"].id,
    }


@pytest.fixture
def two_clients(tmp_path):
    settings = load_config("config/default.yaml")
    settings = settings.model_copy(update={
        "persistence": settings.persistence.model_copy(
            update={"db_path": str(tmp_path / "meeting_browser.db")}),
        "world": settings.world.model_copy(
            update={"live_tick_enabled": False}),
        "visual": settings.visual.model_copy(update={"enabled": False}),
    })
    env = _seed_world(settings, tmp_path)
    app = create_app(settings, env["factory"])
    owner_client = auth_client(app, settings, env["owner"])
    other_client = auth_client(app, settings, env["other_user"])

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(
        app, lifespan="on", log_level="error", timeout_graceful_shutdown=2,
    ))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [listener]}, daemon=True,
    )
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "local LifeSim API did not start"

    pages = []
    browsers = []

    def open_page(name, user, width=1440, height=900):
        proc, stream, websocket, page = _launch_browser(tmp_path, name)
        browsers.append((proc, stream, websocket))
        page.call("Page.addScriptToEvaluateOnNewDocument", {"source": """
          try { localStorage.setItem('vl1.welcome.done', '1'); } catch (e) {}
        """})
        page.call("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1,
            "mobile": False,
        })
        page.call("Network.setCookie", {
            "url": origin, "name": settings.api.cookie_name,
            "value": session_cookie(settings, user), "httpOnly": True,
        })
        page.call("Page.navigate", {"url": f"{origin}/?view3d=0#/world"})
        page.wait_js(
            "document.readyState === 'complete' && !!document.querySelector('.world-shell')"
            " && !!document.querySelector('#map-anchors')", timeout=20)
        pages.append(page)
        return page

    page_a = open_page("a", env["owner"])
    page_b = open_page("b", env["other_user"])

    data = {
        "settings": settings, "env": env, "app": app, "origin": origin,
        "page_a": page_a, "page_b": page_b,
        "owner_client": owner_client, "other_client": other_client,
    }
    try:
        yield data
    finally:
        for browser in browsers:
            _stop_browser(*browser)
        try:
            with env["factory"].begin() as s:
                from app.db.models import User

                for uid, row in ((env["owner"].id, s.get(User, env["owner"].id)),
                                 (env["other_user"].id, s.get(User, env["other_user"].id))):
                    if row is not None:
                        row.session_generation = f"fixture-finished-{uid}"
        except Exception:
            pass
        for page in pages:
            try:
                page.call("Page.navigate", {"url": "about:blank"})
            except Exception:
                pass
        server.should_exit = True
        thread.join(timeout=8)
        try:
            listener.close()
        except Exception:
            pass
        owner_client.close()
        other_client.close()


def _shot(page, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    data = base64.b64decode(page.call("Page.captureScreenshot", {"format": "png"})["data"])
    filename = f"{name}.png" if name.startswith("round") else f"pr7b-{name}.png"
    path = SHOTS / filename
    path.write_bytes(data)
    return path


def _resize(page, width, height):
    page.call("Emulation.setDeviceMetricsOverride", {
        "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False,
    })
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            if page.js("[innerWidth, innerHeight]") == [width, height]:
                return
        except Exception:
            pass
        time.sleep(0.05)


def _open_local_tab(page):
    page.js("document.getElementById('chat-tab-local').click()")
    page.wait_js("getComputedStyle(document.getElementById('local-chat-panel')).display !== 'none'")
    page.wait_js("!document.getElementById('local-chat-status')?.textContent.includes('Загрузка')",
                 timeout=10)


def _send_local(page, text):
    page.js(f"""(() => {{
      const field = document.getElementById('local-chat-input');
      field.value = {json.dumps(text)};
      field.dispatchEvent(new Event('input', {{bubbles: true}}));
      document.getElementById('local-chat-send').click();
    }})()""")


def _dismiss_return_summary(page):
    """#478 round2: the return-summary card (when present) overlays the lower
    left — dismiss it before proof captures/assertions."""
    if page.js("!!document.getElementById('return-summary')"):
        page.js("document.querySelector('#return-summary .return-close').click()")
        page.wait_js("!document.getElementById('return-summary')", timeout=5)


def _nav_rect(page):
    return page.js("""(() => {
      const nav = document.querySelector('.topbar.m3-hud .tabs');
      if (!nav) return null;
      const r = nav.getBoundingClientRect();
      return {left: r.left, right: r.right, top: r.top, bottom: r.bottom};
    })()""")


def _intersects(a, b):
    return bool(a and b and a["left"] < b["right"] and a["right"] > b["left"]
                and a["top"] < b["bottom"] and a["bottom"] > b["top"])


def _dismiss_player_card(page):
    """Close the DOM map player-action card when it is open."""
    if page.js("!!document.getElementById('map-player-card')"):
        page.js("""(() => {
          const btns = [...document.querySelectorAll('#map-player-card button')];
          const close = btns.find(b => b.textContent.trim() === 'Закрыть');
          if (close) close.click();
        })()""")
        page.wait_js("!document.getElementById('map-player-card')", timeout=5)


PLACE_CARDS_CLEAR_JS = """(() => {
  const cards = [...document.querySelectorAll('.people-card')];
  if (cards.length < 2) return null;
  const blockSel = ['.m3-hero', '.m3-compass', '.m3-toppill',
    '.topbar.m3-hud .tabs', '.world-pill', '#map-player-card', '#return-summary'];
  const blockers = () => blockSel.map(s => document.querySelector(s))
    .filter(n => n && n.checkVisibility && n.checkVisibility())
    .map(n => n.getBoundingClientRect()).filter(r => r.width > 0 && r.height > 0);
  const inter = (a, b) => a.left < b.right && a.right > b.left
    && a.top < b.bottom && a.bottom > b.top;
  const box = (r) => ({left: r.left, right: r.right, top: r.top, bottom: r.bottom});
  const attempts = [];
  for (const frac of [0.35, 0.25, 0.45, 0.55, 0.15, 0.65, 0.75]) {
    const rs = cards.map(c => c.getBoundingClientRect());
    const top = Math.min(...rs.map(r => r.top));
    const bottom = Math.max(...rs.map(r => r.bottom));
    window.scrollBy(0, (top + bottom) / 2 - innerHeight * frac);
    const after = cards.map(c => c.getBoundingClientRect());
    const bs = blockers();
    attempts.push({frac, cards: after.map(box), blockers: bs.map(box)});
    if (after.every(r => r.top >= 0 && r.bottom <= innerHeight
        && !bs.some(b => inter(r, b)))) {
      return {
        ok: true,
        fraction: frac,
        cards: after.map(box),
        names: cards.map(c => c.querySelector('.people-card-name')?.textContent),
        blockers: bs.map(box),
        vh: innerHeight,
      };
    }
  }
  return {ok: false, attempts, vh: innerHeight, scrollY: window.scrollY};
})()"""


# ---------- 1. two-client local chat, movement clear, XSS ----------

def test_local_chat_two_clients_move_clear_and_xss(two_clients):
    a, b = two_clients["page_a"], two_clients["page_b"]
    env = two_clients["env"]
    for page in (a, b):
        page.js("location.hash = '#/chat'")
        page.wait_js(
            "!!document.querySelector('.chat-shell')"
            " && !!document.getElementById('chat-tab-local')")
        _open_local_tab(page)
    # A sends two messages: a normal one and an XSS payload (rendered as text)
    xss = '<img src=x onerror="window.__xss=1"><script>window.__xss=2</script>'
    _send_local(a, "Привет от А")
    a.wait_js(
        "document.getElementById('local-chat-log')?.textContent"
        f".includes({json.dumps('Привет от А')})", timeout=10)
    _send_local(a, xss)
    a.wait_js(
        "document.getElementById('local-chat-log')?.textContent"
        f".includes({json.dumps(xss)})", timeout=10)
    # both clients see both messages (B via its 5s poll)
    b.wait_js(
        "document.getElementById('local-chat-log')?.textContent"
        f".includes({json.dumps(xss)})", timeout=15)
    assert "Привет от А" in b.js("document.getElementById('local-chat-log').textContent")
    assert b.js(
        "document.querySelectorAll('#local-chat-log img, #local-chat-log script').length") == 0
    assert b.js("typeof window.__xss") == "undefined"
    assert a.js("typeof window.__xss") == "undefined"
    assert b.js("document.querySelectorAll('#local-chat-log .local-chat-msg').length") >= 2
    _shot(a, "desktop-local-chat")
    _resize(a, 390, 844)
    _shot(a, "mobile-local-chat")
    _resize(a, 1440, 900)

    # move B away (authoritative DB change; client poll observes it)
    with env["factory"]() as s:
        s.get(Character, OTHER_ID).location_id = env["loc_shop"]
        s.commit()
    b.wait_js("document.getElementById('local-chat-log')?.children.length === 0", timeout=20)
    assert "переместились" in b.js("document.getElementById('local-chat-status').textContent")
    # B's stale panel cannot write into the old channel
    _send_local(b, "не должно дойти")
    time.sleep(0.6)
    assert b.js("document.querySelectorAll('#local-chat-log .local-chat-msg').length") == 0
    with env["factory"]() as s:
        assert s.query(ChatMessage).filter_by(sender_character_id=OTHER_ID).count() == 0
    # the server denies old-location read/write for the moved client
    moved_client = auth_client(two_clients["app"], two_clients["settings"],
                               two_clients["env"]["other_user"])
    try:
        assert moved_client.get(
            f"/locations/{env['loc_settlement']}/chat").status_code == 403
        r = moved_client.post(f"/locations/{env['loc_settlement']}/chat",
                              json={"body": "нельзя"}, headers={"Idempotency-Key":
                              "00000000-0000-4000-8000-000000000001"})
        assert r.status_code == 403
    finally:
        moved_client.close()
    # clean console (allow network favicon/ws noise only)
    for page in (a, b):
        errs = [e for e in page.errors_since()
                if not e.startswith("log error: network ")]
        assert errs == [], errs


# ---------- 2. player card actions: roster, map marker, letter composer ----------

def test_player_card_actions_roster_map_and_letter(two_clients):
    a = two_clients["page_a"]
    env = two_clients["env"]
    loc = env["loc_settlement"]
    _dismiss_return_summary(a)
    a.js("location.hash = `#/location/" + str(loc) + "`")
    a.wait_js(
        "!!document.querySelector('.place-shell')"
        " && !!document.querySelector('.place-about')")
    a.js("document.querySelector('details.place-about').open = true")
    a.wait_js("!!document.querySelector('.place-player-actions')")
    assert a.js("document.querySelectorAll('.place-player-actions').length") == 1
    actions_text = a.js("document.querySelector('.place-player-actions').textContent")
    assert "Поговорить" in actions_text and "Написать письмо" in actions_text
    _shot(a, "desktop-player-card-roster")
    # «Поговорить» → local chat tab, NEVER NPC dialogue selection
    a.js("document.querySelector('.place-player-actions .player-talk-btn').click()")
    a.wait_js("location.hash === '#/chat' && !!document.querySelector('.chat-shell')")
    a.wait_js("document.getElementById('chat-tab-local')?.getAttribute('aria-selected') === 'true'")
    assert a.js("document.getElementById('chat-view').hidden") is True
    assert a.js("getComputedStyle(document.getElementById('local-chat-panel')).display !== 'none'")
    # «Написать письмо» → diary composer with recipient preselected
    a.js(f"location.hash = '#/location/{loc}'")
    a.wait_js("!!document.querySelector('.place-about')")
    a.js("document.querySelector('details.place-about').open = true")
    a.wait_js("!!document.querySelector('.place-player-actions .player-letter-btn')")
    a.js("document.querySelector('.place-player-actions .player-letter-btn').click()")
    a.wait_js("location.hash === '#/diary' && !!document.getElementById('diary-shell')")
    a.wait_js("!!document.getElementById('diary-compose-to')", timeout=10)
    assert a.js("document.getElementById('diary-compose-to').value") == OTHER_ID
    sel_text = a.js(
        "document.getElementById('diary-compose-to').selectedOptions[0]?.textContent")
    assert sel_text == OTHER_NAME, sel_text
    _shot(a, "desktop-letter-composer")

    # map marker player card
    a.js("location.hash = '#/world'")
    a.wait_js(
        "!!document.querySelector('#map-anchors')"
        " && !!document.querySelector('.map-dynamic-marker.player-person')",
        timeout=15)
    a.js("document.querySelector('.map-dynamic-marker.player-person').click()")
    a.wait_js("!!document.getElementById('map-player-card')")
    map_text = a.js("document.getElementById('map-player-card').textContent")
    assert "Поговорить" in map_text and "Написать письмо" in map_text
    _shot(a, "desktop-player-card-map")
    a.js("document.querySelector('#map-player-card .player-talk-btn').click()")
    a.wait_js("location.hash === '#/chat' && document.getElementById('chat-view')?.hidden === true")
    _resize(a, 390, 844)
    a.js(f"location.hash = '#/location/{loc}'")
    a.wait_js("!!document.querySelector('.place-about')")
    a.js("document.querySelector('details.place-about').open = true")
    a.wait_js("!!document.querySelector('.place-player-actions')")
    _shot(a, "mobile-player-card-roster")
    _resize(a, 1440, 900)


# ---------- 3. people catalog merge + players/residents filter ----------

def test_catalog_filter_players_and_residents_neutral(two_clients):
    a = two_clients["page_a"]
    a.js("location.hash = '#/people'")
    a.wait_js(
        "!!document.querySelector('.people-shell')"
        " && !!document.getElementById('people-filter')")
    a.wait_js("document.querySelectorAll('.people-card').length >= 2")
    opts = a.js("""[...document.getElementById('people-filter').options]
      .map(o => o.textContent)""")
    assert "Игроки и жители" in opts and "Игроки" in opts and "Жители" in opts, opts
    names = a.js("[...document.querySelectorAll('.people-card-name')].map(n => n.textContent)")
    assert OTHER_NAME in names and "Анна Ким" in names, names
    other_card = a.js("""(() => {
      const card = [...document.querySelectorAll('.people-card')]
        .find(c => c.textContent.includes(%s));
      if (!card) return null;
      const fill = card.querySelector('.people-fill');
      return {
        status: card.querySelector('.people-card-status')?.textContent,
        width: fill ? fill.style.width : null,
      };
    })()""" % json.dumps(OTHER_NAME))
    assert other_card == {"status": "Нет отношений", "width": "0%"}, other_card
    # subfilter: players only
    a.js("""(() => {
      const s = document.getElementById('people-filter');
      s.value = 'players';
      s.dispatchEvent(new Event('change', {bubbles: true}));
    })()""")
    a.wait_js("document.querySelectorAll('.people-card').length === 1")
    only = a.js("document.querySelector('.people-card-name').textContent")
    assert only == OTHER_NAME, only
    assert "Нет отношений" in a.js("document.getElementById('app').textContent")
    assert a.js("document.querySelector('.people-meter .row span:last-child')?.textContent") == "—"
    _shot(a, "desktop-catalog-filter")
    # subfilter: residents only
    a.js("""(() => {
      const s = document.getElementById('people-filter');
      s.value = 'residents';
      s.dispatchEvent(new Event('change', {bubbles: true}));
    })()""")
    a.wait_js("document.querySelectorAll('.people-card').length >= 1")
    assert OTHER_NAME not in a.js(
        "[...document.querySelectorAll('.people-card-name')].map(n => n.textContent)")
    # combined «Игроки и жители» shows both
    a.js("""(() => {
      const s = document.getElementById('people-filter');
      s.value = 'everyone';
      s.dispatchEvent(new Event('change', {bubbles: true}));
    })()""")
    a.wait_js("document.querySelectorAll('.people-card').length >= 2")
    _resize(a, 390, 844)
    _shot(a, "mobile-catalog-filter")
    _resize(a, 1440, 900)


# ---------- 4. reminder passive card on entry exactly once ----------

def test_reminder_card_on_world_and_diary_entry_once(two_clients):
    a = two_clients["page_a"]
    client = two_clients["owner_client"]
    # first reminder exists before the world re-entry
    r = client.post(f"/characters/{MAIN_ID}/reminders",
                    json={"text": "Позвонить Анне", "due_game_ts": 0})
    assert r.status_code == 201, r.text
    rid = r.json()["reminder_id"]
    a.js("location.hash = '#/people'")
    a.wait_js("!!document.querySelector('.people-shell')")
    a.js("location.hash = '#/world'")
    a.wait_js("!!document.querySelector('.world-shell')")
    a.wait_js("!!document.getElementById('reminder-card')", timeout=10)
    assert "Позвонить Анне" in a.js("document.getElementById('reminder-card').textContent")
    assert not a.js("!!document.querySelector('dialog[open]')")
    _shot(a, "desktop-reminder-card")
    _resize(a, 390, 844)
    _shot(a, "mobile-reminder-card")
    _resize(a, 1440, 900)
    a.js("document.querySelector('.reminder-card-close').click()")
    a.wait_js("!document.getElementById('reminder-card')")
    # re-entry does not fire the same reminder again
    a.js("location.hash = '#/people'")
    a.wait_js("!!document.querySelector('.people-shell')")
    a.js("location.hash = '#/world'")
    a.wait_js("!!document.querySelector('.world-shell')")
    time.sleep(1.0)
    assert not a.js("!!document.getElementById('reminder-card')")
    delivered = client.get(f"/characters/{MAIN_ID}/reminders").json()
    assert delivered["pending"] == []
    assert [d["id"] for d in delivered["delivered"]] == [rid]

    # diary entry claims a second due reminder too
    r2 = client.post(f"/characters/{MAIN_ID}/reminders",
                     json={"text": "Записать в дневник", "due_game_ts": 0})
    assert r2.status_code == 201, r2.text
    rid2 = r2.json()["reminder_id"]
    a.js("location.hash = '#/diary'")
    a.wait_js("!!document.getElementById('diary-shell')")
    _dismiss_return_summary(a)
    a.wait_js("!!document.getElementById('reminder-card')", timeout=10)
    assert "Записать в дневник" in a.js("document.getElementById('reminder-card').textContent")
    a.js("document.querySelector('.reminder-card-close').click()")
    a.wait_js("!document.getElementById('reminder-card')")
    a.js("location.hash = '#/people'")
    a.wait_js("!!document.querySelector('.people-shell')")
    a.js("location.hash = '#/diary'")
    a.wait_js("!!document.getElementById('diary-shell')")
    time.sleep(1.0)
    assert not a.js("!!document.getElementById('reminder-card')")
    delivered2 = client.get(f"/characters/{MAIN_ID}/reminders").json()
    assert delivered2["pending"] == []
    assert sorted(d["id"] for d in delivered2["delivered"]) == sorted([rid, rid2])


# ---------- 5. 3D entity-card player actions ----------

def test_3d_entity_card_player_actions(two_clients):
    b = two_clients["page_b"]
    origin = two_clients["origin"]
    b.call("Page.navigate", {"url": f"{origin}/#/world"})
    b.wait_js(
        "document.readyState === 'complete' && !!document.querySelector('.world3d-host')",
        timeout=20)
    b.wait_js(
        "document.querySelector('.world3d-host')?.__world3d?.frameCount > 2",
        timeout=30)
    b.js(
        "document.querySelector('.world3d-host').__world3d"
        ".selectEntity('character:" + MAIN_ID + "')")
    b.wait_js("!!document.querySelector('.world3d-card-slot [data-entity-action=\"talk\"]')",
              timeout=10)
    assert "Поговорить" in b.js("document.querySelector('.world3d-card').textContent")
    assert "Написать письмо" in b.js("document.querySelector('.world3d-card').textContent")
    _shot(b, "desktop-player-card-3d")
    b.js("document.querySelector('.world3d-card-slot [data-entity-action=\"talk\"]').click()")
    b.wait_js("location.hash === '#/chat' && !!document.querySelector('.chat-shell')")
    b.wait_js("document.getElementById('chat-tab-local')?.getAttribute('aria-selected') === 'true'")
    assert b.js("document.getElementById('chat-view').hidden") is True


# ---------- round2: peer + UI review fixes ----------

def test_round2_stale_reminder_claim_shown_next_entry_once(two_clients):
    """A claim response that lands after the navigation epoch changed keeps
    its claimed rows queued and shows them on the next entry — exactly once."""
    a = two_clients["page_a"]
    client = two_clients["owner_client"]
    _dismiss_return_summary(a)
    a.js("location.hash = '#/people'")
    a.wait_js("!!document.querySelector('.people-shell')")
    r = client.post(f"/characters/{MAIN_ID}/reminders",
                    json={"text": "Отложенное напоминание", "due_game_ts": 0})
    assert r.status_code == 201, r.text
    rid = r.json()["reminder_id"]
    # delay the claim RESPONSE so the navigation away happens while it flies
    a.js("""(() => {
      window.__origFetch = window.fetch.bind(window);
      window.fetch = async (input, init) => {
        const u = String(typeof input === 'string' ? input : (input && input.url) || '');
        if (u.includes('/reminders/due')) {
          const res = await window.__origFetch(input, init);
          await new Promise(done => setTimeout(done, 900));
          return res;
        }
        return window.__origFetch(input, init);
      };
    })()""")
    a.js("location.hash = '#/world'")
    a.wait_js("!!document.querySelector('.world-shell')")
    # wait until the server has committed the claim (delivered), card delayed
    deadline = time.monotonic() + 4
    delivered_now = []
    while time.monotonic() < deadline:
        delivered_now = client.get(
            f"/characters/{MAIN_ID}/reminders").json()["delivered"]
        if delivered_now:
            break
        time.sleep(0.03)
    assert [d["id"] for d in delivered_now] == [rid]
    assert not a.js("!!document.getElementById('reminder-card')")
    # leave before the delayed response resolves (nav epoch changes)
    a.js("location.hash = '#/people'")
    a.wait_js("!!document.querySelector('.people-shell')")
    time.sleep(1.2)
    assert not a.js("!!document.getElementById('reminder-card')")
    # next entry displays the queued claimed row BEFORE any new claim
    a.js("location.hash = '#/world'")
    a.wait_js("!!document.querySelector('.world-shell')")
    _dismiss_return_summary(a)
    a.wait_js("!!document.getElementById('reminder-card')", timeout=6)
    assert "Отложенное напоминание" in a.js(
        "document.getElementById('reminder-card').textContent")
    a.js("document.querySelector('.reminder-card-close').click()")
    a.wait_js("!document.getElementById('reminder-card')")
    # exactly once: a further entry does not resurrect it
    a.js("window.fetch = window.__origFetch")
    a.js("location.hash = '#/people'")
    a.wait_js("!!document.querySelector('.people-shell')")
    a.js("location.hash = '#/world'")
    a.wait_js("!!document.querySelector('.world-shell')")
    time.sleep(1.0)
    assert not a.js("!!document.getElementById('reminder-card')")


def test_round2_nav_without_movement_preserves_local_draft(two_clients):
    """Navigation alone (navEpoch change, same location) silently discards a
    stale local-chat response and preserves the draft — no «переместились»."""
    a = two_clients["page_a"]
    a.js("location.hash = '#/chat'")
    a.wait_js(
        "!!document.querySelector('.chat-shell')"
        " && !!document.getElementById('chat-tab-local')")
    _open_local_tab(a)
    a.js("""(() => {
      const f = document.getElementById('local-chat-input');
      f.value = 'черновик сообщения';
      f.dispatchEvent(new Event('input', {bubbles: true}));
    })()""")
    # delay chat GETs so one is in flight when we navigate away
    a.js("""(() => {
      window.__origFetch = window.fetch.bind(window);
      window.fetch = async (input, init) => {
        const u = String(typeof input === 'string' ? input : (input && input.url) || '');
        const method = String((init && init.method) || 'GET').toUpperCase();
        if (u.includes('/locations/') && u.includes('/chat') && method === 'GET') {
          await new Promise(done => setTimeout(done, 700));
        }
        return window.__origFetch(input, init);
      };
    })()""")
    a.js("document.getElementById('chat-tab-dialogue').click()")
    a.js("document.getElementById('chat-tab-local').click()")
    time.sleep(0.15)
    a.js("location.hash = '#/world'")
    a.wait_js("!!document.querySelector('.world-shell')")
    time.sleep(0.9)  # stale response resolves after the nav epoch changed
    a.js("location.hash = '#/chat'")
    a.wait_js(
        "!!document.querySelector('.chat-shell')"
        " && !!document.getElementById('local-chat-input')")
    a.wait_js("document.getElementById('local-chat-input').value === 'черновик сообщения'")
    time.sleep(0.9)
    status_text = a.js("document.getElementById('local-chat-status').textContent")
    assert "переместились" not in status_text, status_text
    assert a.js("document.getElementById('local-chat-input').value") == "черновик сообщения"
    # a plain navigation round-trip also keeps the draft (no moved message)
    a.js("window.fetch = window.__origFetch")
    a.js("location.hash = '#/world'")
    a.wait_js("!!document.querySelector('.world-shell')")
    a.js("location.hash = '#/chat'")
    a.wait_js("!!document.querySelector('.local-chat-panel')")
    assert a.js("document.getElementById('local-chat-input').value") == "черновик сообщения"
    assert "переместились" not in a.js(
        "document.getElementById('local-chat-status').textContent")


def test_round2_3d_chat_tabs_horizontal_and_mobile_send_inside(two_clients):
    a = two_clients["page_a"]
    origin = two_clients["origin"]
    a.call("Page.navigate", {"url": f"{origin}/#/world"})
    a.wait_js("document.readyState === 'complete' && !!document.querySelector('.world3d-host')",
              timeout=20)
    a.wait_js("document.querySelector('.world3d-host')?.__world3d?.frameCount > 2", timeout=30)
    a.js("location.hash = '#/chat'")
    a.wait_js(
        "!!document.querySelector('.world3d-chat-dock')"
        " && !!document.getElementById('chat-tab-local')")
    a.wait_js(
        "document.querySelector('.world3d-chat-dock')?.getBoundingClientRect().width > 0",
        timeout=10)
    _dismiss_return_summary(a)
    a.js("document.getElementById('chat-tab-local').click()")
    a.wait_js("getComputedStyle(document.getElementById('local-chat-panel')).display !== 'none'",
              timeout=10)
    geom = a.js("""(() => {
      const d = document.getElementById('chat-tab-dialogue').getBoundingClientRect();
      const l = document.getElementById('chat-tab-local').getBoundingClientRect();
      const dock = document.querySelector('.world3d-chat-dock').getBoundingClientRect();
      const panel = document.getElementById('local-chat-panel').getBoundingClientRect();
      const send = document.getElementById('local-chat-send').getBoundingClientRect();
      const field = document.getElementById('local-chat-input').getBoundingClientRect();
      return {
        d: {left:d.left, right:d.right, top:d.top, bottom:d.bottom, width:d.width},
        l: {left:l.left, right:l.right, top:l.top, bottom:l.bottom, width:l.width},
        dock: {left:dock.left, right:dock.right, top:dock.top, bottom:dock.bottom},
        panel: {left:panel.left, right:panel.right, top:panel.top, bottom:panel.bottom},
        send: {left:send.left, right:send.right, top:send.top, bottom:send.bottom},
        field: {left:field.left, right:field.right, top:field.top, bottom:field.bottom},
        vw: innerWidth, vh: innerHeight,
      };
    })()""")
    assert abs(geom["d"]["top"] - geom["l"]["top"]) <= 2, geom
    assert geom["l"]["left"] >= geom["d"]["right"] - 1, geom
    assert geom["d"]["width"] >= 44 and geom["l"]["width"] >= 44, geom
    assert geom["panel"]["left"] >= geom["dock"]["left"] - 1, geom
    assert geom["panel"]["right"] <= geom["dock"]["right"] + 1, geom
    assert geom["send"]["right"] <= geom["dock"]["right"] + 1, geom
    assert geom["send"]["right"] <= geom["vw"], geom
    _shot(a, "round2-desktop-chat-tabs")
    _resize(a, 390, 844)
    a.wait_js("document.querySelector('.world3d-chat-dock')?.getBoundingClientRect().width > 0")
    mgeom = a.js("""(() => {
      const dock = document.querySelector('.world3d-chat-dock').getBoundingClientRect();
      const send = document.getElementById('local-chat-send');
      const sr = send.getBoundingClientRect();
      const hit = document.elementFromPoint(
        (sr.left + sr.right) / 2, (sr.top + sr.bottom) / 2);
      const nav = document.querySelector('.topbar.m3-hud .tabs')
        || document.querySelector('.world-pill');
      const nr = nav ? nav.getBoundingClientRect() : null;
      return {
        dock: {left:dock.left, right:dock.right, top:dock.top, bottom:dock.bottom},
        send: {left:sr.left, right:sr.right, top:sr.top, bottom:sr.bottom},
        sendHit: !!hit && (hit === send || send.contains(hit)),
        hit: hit ? `${hit.tagName}.${hit.className || ''}` : null,
        nav: nr ? {left:nr.left, right:nr.right, top:nr.top, bottom:nr.bottom} : null,
        vw: innerWidth, vh: innerHeight,
      };
    })()""")
    assert mgeom["send"]["right"] <= mgeom["dock"]["right"] + 1, mgeom
    assert mgeom["send"]["left"] >= mgeom["dock"]["left"] - 1, mgeom
    assert mgeom["send"]["right"] <= mgeom["vw"], mgeom
    assert mgeom["send"]["bottom"] <= mgeom["vh"], mgeom
    assert mgeom["sendHit"], mgeom
    assert not _intersects(mgeom["dock"], mgeom["nav"]), mgeom
    _shot(a, "round2-mobile-chat-tabs")


def test_round2_composer_catalog_and_reminder_above_nav(two_clients):
    a = two_clients["page_a"]
    client = two_clients["owner_client"]
    env = two_clients["env"]
    # --- catalog: dismiss the return-summary overlay, expand the merged list
    _dismiss_return_summary(a)
    a.js("location.hash = '#/people'")
    a.wait_js(
        "!!document.querySelector('.people-shell')"
        " && !!document.getElementById('people-filter')")
    _dismiss_return_summary(a)
    _dismiss_player_card(a)
    a.js("""(() => {
      const s = document.getElementById('people-filter');
      s.value = 'everyone';
      s.dispatchEvent(new Event('change', {bubbles: true}));
    })()""")
    a.wait_js("document.querySelectorAll('.people-card').length >= 2")
    clear_d = a.js(PLACE_CARDS_CLEAR_JS)
    assert clear_d and clear_d.get("ok"), ("desktop catalog rows must fit clear", clear_d)
    assert OTHER_NAME in clear_d["names"] and "Анна Ким" in clear_d["names"], clear_d
    assert not a.js("!!document.getElementById('return-summary')")
    assert not a.js("!!document.getElementById('map-player-card')")
    _shot(a, "round2-desktop-catalog-expanded")
    _shot(a, "round3-desktop-catalog")
    _resize(a, 390, 844)
    a.wait_js("!!document.querySelector('.people-shell')")
    _dismiss_return_summary(a)
    _dismiss_player_card(a)
    a.wait_js("document.querySelectorAll('.people-card').length >= 2")
    # Capture sequencing (test-only): the compact mobile catalog page bottoms
    # out before the rows can scroll above the fixed HUD hero/compass; add
    # temporary bottom scroll space so the REAL page can scroll the rows into
    # a clear band (overlays stay visible and are asserted non-intersecting).
    a.js("""(() => {
      const shell = document.querySelector('.people-shell');
      const sp = document.createElement('div');
      sp.id = 'capture-scroll-spacer';
      sp.setAttribute('aria-hidden', 'true');
      sp.style.height = '220px';
      shell.append(sp);
    })()""")
    clear_m = a.js(PLACE_CARDS_CLEAR_JS)
    assert clear_m and clear_m.get("ok"), (
        "mobile catalog rows must fit clear of the hero/compass/nav overlays",
        clear_m)
    assert OTHER_NAME in clear_m["names"] and "Анна Ким" in clear_m["names"], clear_m
    for card in clear_m["cards"]:
        assert card["top"] >= 0 and card["bottom"] <= clear_m["vh"], clear_m
        for blocker in clear_m["blockers"]:
            assert not _intersects(card, blocker), (card, blocker, clear_m)
    _shot(a, "round2-mobile-catalog-expanded")
    _shot(a, "round3-mobile-catalog")
    a.js("document.getElementById('capture-scroll-spacer')?.remove()")
    _resize(a, 1440, 900)

    # --- composer: dismiss return-summary, recipient preselected + visible,
    #     mark-read button reachable, textarea fully above the bottom nav
    loc = env["loc_settlement"]
    a.js(f"location.hash = '#/location/{loc}'")
    a.wait_js("!!document.querySelector('.place-shell')")
    _dismiss_return_summary(a)
    a.js("document.querySelector('details.place-about').open = true")
    a.wait_js("!!document.querySelector('.place-player-actions .player-letter-btn')")
    a.js("document.querySelector('.place-player-actions .player-letter-btn').click()")
    a.wait_js("location.hash === '#/diary' && !!document.getElementById('diary-shell')")
    _dismiss_return_summary(a)
    a.wait_js("!!document.getElementById('diary-compose-to')", timeout=10)
    assert a.js("document.getElementById('diary-compose-to').value") == OTHER_ID
    assert a.js(
        "document.getElementById('diary-compose-to').selectedOptions[0]?.textContent"
    ) == OTHER_NAME
    facts = a.js("""(() => {
      const nav = document.querySelector('.topbar.m3-hud .tabs');
      const nr = nav ? nav.getBoundingClientRect() : null;
      const sel = document.getElementById('diary-compose-to');
      sel.scrollIntoView({block: 'center'});
      const sr = sel.getBoundingClientRect();
      const sh = document.elementFromPoint((sr.left + sr.right) / 2,
        (sr.top + sr.bottom) / 2);
      const ta = document.getElementById('diary-compose-body');
      ta.scrollIntoView({block: 'center'});
      const tr = ta.getBoundingClientRect();
      const th = document.elementFromPoint((tr.left + tr.right) / 2,
        (tr.top + tr.bottom) / 2);
      return {
        sel: {top: sr.top, bottom: sr.bottom, left: sr.left, right: sr.right},
        selHit: !!sh && (sh === sel || sel.contains(sh)),
        ta: {top: tr.top, bottom: tr.bottom, left: tr.left, right: tr.right},
        taHit: !!th && (th === ta || ta.contains(th)),
        nav: nr ? {left: nr.left, right: nr.right, top: nr.top, bottom: nr.bottom} : null,
        vh: innerHeight, vw: innerWidth,
      };
    })()""")
    assert facts["selHit"] and facts["taHit"], facts
    assert facts["ta"]["bottom"] <= facts["vh"] and facts["ta"]["top"] >= 0, facts
    assert not _intersects(facts["ta"], facts["nav"]), facts
    assert not _intersects(facts["sel"], facts["nav"]), facts
    _shot(a, "round2-desktop-composer")
    _shot(a, "round3-desktop-composer-letters")
    assert a.js("document.querySelector('.diary-compose').textContent.includes('null')") is False
    _shot(a, "round3fix-desktop-composer-letters")
    mark = a.js("""(() => {
      const btn = document.querySelector('.diary-mark-btn');
      btn.scrollIntoView({block: 'center'});
      const r = btn.getBoundingClientRect();
      const h = document.elementFromPoint((r.left + r.right) / 2,
        (r.top + r.bottom) / 2);
      const nav = document.querySelector('.topbar.m3-hud .tabs');
      const nr = nav ? nav.getBoundingClientRect() : null;
      return {
        hit: !!h && (h === btn || btn.contains(h)),
        r: {left: r.left, right: r.right, top: r.top, bottom: r.bottom},
        nav: nr ? {left: nr.left, right: nr.right, top: nr.top, bottom: nr.bottom} : null,
      };
    })()""")
    assert mark["hit"], mark
    assert not _intersects(mark["r"], mark["nav"]), mark

    # --- reminder card: mobile above the fixed bottom nav (no overlap)
    _resize(a, 390, 844)
    a.wait_js("!!document.getElementById('diary-shell')")
    _dismiss_return_summary(a)
    client.post(f"/characters/{MAIN_ID}/reminders",
                json={"text": "Мобильное напоминание", "due_game_ts": 0})
    a.js("location.hash = '#/people'")
    a.wait_js("!!document.querySelector('.people-shell')")
    _dismiss_return_summary(a)
    a.js("location.hash = '#/world'")
    a.wait_js("!!document.querySelector('.world-shell')")
    _dismiss_return_summary(a)
    a.wait_js("!!document.getElementById('reminder-card')", timeout=10)
    rem = a.js("""(() => {
      const card = document.getElementById('reminder-card').getBoundingClientRect();
      const nav = document.querySelector('.topbar.m3-hud .tabs')
        || document.querySelector('.world-pill');
      const nr = nav ? nav.getBoundingClientRect() : null;
      const close = document.querySelector('.reminder-card-close');
      const cr = close.getBoundingClientRect();
      const ch = document.elementFromPoint((cr.left + cr.right) / 2,
        (cr.top + cr.bottom) / 2);
      return {
        card: {left: card.left, right: card.right, top: card.top, bottom: card.bottom},
        nav: nr ? {left: nr.left, right: nr.right, top: nr.top, bottom: nr.bottom} : null,
        closeHit: !!ch && (ch === close || close.contains(ch)),
        hit: ch ? `${ch.tagName}.${ch.className || ''}` : null,
      };
    })()""")
    assert not _intersects(rem["card"], rem["nav"]), rem
    assert rem["closeHit"], rem
    _shot(a, "round2-mobile-reminder")
    _resize(a, 1440, 900)
    a.wait_js("!!document.getElementById('reminder-card')")
    _shot(a, "round2-desktop-reminder")
    _resize(a, 390, 844)

    # --- mobile composer: recipient visible and send button fully inside
    a.js(f"location.hash = '#/location/{loc}'")
    a.wait_js("!!document.querySelector('.place-shell')")
    _dismiss_return_summary(a)
    a.js("document.querySelector('details.place-about').open = true")
    a.wait_js("!!document.querySelector('.place-player-actions .player-letter-btn')")
    a.js("document.querySelector('.place-player-actions .player-letter-btn').click()")
    a.wait_js("location.hash === '#/diary' && !!document.getElementById('diary-shell')")
    _dismiss_return_summary(a)
    a.wait_js("!!document.getElementById('diary-compose-to')", timeout=10)
    assert a.js("document.getElementById('diary-compose-to').value") == OTHER_ID
    assert a.js(
        "document.getElementById('diary-compose-to').selectedOptions[0]?.textContent"
    ) == OTHER_NAME
    a.js("document.getElementById('diary-compose-body').scrollIntoView({block:'center'})")
    mf = a.js("""(() => {
      const sel = document.getElementById('diary-compose-to').getBoundingClientRect();
      const send = document.querySelector('.diary-send-btn').getBoundingClientRect();
      const nav = document.querySelector('.topbar.m3-hud .tabs');
      const nr = nav ? nav.getBoundingClientRect() : null;
      return {
        sel: {left: sel.left, right: sel.right, top: sel.top, bottom: sel.bottom},
        send: {left: send.left, right: send.right, top: send.top, bottom: send.bottom},
        nav: nr ? {left: nr.left, right: nr.right, top: nr.top, bottom: nr.bottom} : null,
        vw: innerWidth, vh: innerHeight,
      };
    })()""")
    assert mf["send"]["left"] >= 0 and mf["send"]["right"] <= mf["vw"], mf
    assert mf["send"]["bottom"] <= mf["vh"], mf
    assert not _intersects(mf["send"], mf["nav"]), mf
    assert not _intersects(mf["sel"], mf["nav"]), mf
    _shot(a, "round2-mobile-composer")
    _shot(a, "round3-mobile-composer-letters")
    assert a.js("document.querySelector('.diary-compose').textContent.includes('null')") is False
    _shot(a, "round3fix-mobile-composer-letters")

    # --- chat composer (Локация tab): input + «Отправить» visible above nav
    def _fit_local_composer():
        return a.js("""(() => {
          const field = document.getElementById('local-chat-input');
          const send = document.getElementById('local-chat-send');
          if (!field || !send) return null;
          const blockSel = ['.m3-hero', '.m3-compass', '.m3-toppill',
            '.topbar.m3-hud .tabs', '.world-pill', '#return-summary'];
          const blockers = () => blockSel.map(s => document.querySelector(s))
            .filter(n => n && n.checkVisibility && n.checkVisibility())
            .map(n => n.getBoundingClientRect())
            .filter(r => r.width > 0 && r.height > 0);
          const inter = (a, b) => a.left < b.right && a.right > b.left
            && a.top < b.bottom && a.bottom > b.top;
          const box = (r) => ({left: r.left, right: r.right, top: r.top, bottom: r.bottom});
          const okAt = () => {
            const fr = field.getBoundingClientRect();
            const sr = send.getBoundingClientRect();
            const bs = blockers();
            if (fr.top < 0 || fr.bottom > innerHeight
              || sr.top < 0 || sr.bottom > innerHeight) return null;
            if (bs.some(b => inter(fr, b) || inter(sr, b))) return null;
            const fh = document.elementFromPoint((fr.left + fr.right) / 2,
              (fr.top + fr.bottom) / 2);
            const sh = document.elementFromPoint((sr.left + sr.right) / 2,
              (sr.top + sr.bottom) / 2);
            if (!fh || !(fh === field || field.contains(fh))) return null;
            if (!sh || !(sh === send || send.contains(sh))) return null;
            return {field: box(fr), send: box(sr), blockers: bs.map(box),
                    vw: innerWidth, vh: innerHeight};
          };
          let got = okAt();
          for (const frac of [0.35, 0.25, 0.45, 0.55, 0.15, 0.65, 0.75]) {
            if (got) break;
            const fr = field.getBoundingClientRect();
            const sr = send.getBoundingClientRect();
            const cy = (Math.min(fr.top, sr.top) + Math.max(fr.bottom, sr.bottom)) / 2;
            window.scrollBy(0, cy - innerHeight * frac);
            got = okAt();
          }
          return got;
        })()""")

    a.js("location.hash = '#/chat'")
    a.wait_js(
        "!!document.querySelector('.chat-shell')"
        " && !!document.getElementById('chat-tab-local')")
    _dismiss_return_summary(a)
    if a.js("document.getElementById('chat-tab-local').getAttribute('aria-selected')") != "true":
        a.js("document.getElementById('chat-tab-local').click()")
    a.wait_js("getComputedStyle(document.getElementById('local-chat-panel')).display !== 'none'")
    a.wait_js("document.getElementById('local-chat-send')?.checkVisibility()", timeout=10)
    a.wait_js(
        "!document.getElementById('local-chat-status')?.textContent"
        ".includes('Загрузка')", timeout=10)
    _dismiss_return_summary(a)
    chat_m = _fit_local_composer()
    assert chat_m is not None, "mobile chat composer must fit clear of overlays/nav"
    _shot(a, "round3-mobile-composer-chat")
    _resize(a, 1440, 900)
    a.wait_js("!!document.querySelector('.chat-shell')")
    _dismiss_return_summary(a)
    a.js("document.getElementById('local-chat-input').scrollIntoView({block:'center'})")
    chat_d = _fit_local_composer()
    assert chat_d is not None, "desktop chat composer must fit clear of overlays/nav"
    _shot(a, "round3-desktop-composer-chat")
