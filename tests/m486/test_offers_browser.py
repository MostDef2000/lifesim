"""#480 PR-8a — NPC offers in real Chromium against the real HTTP API.

Desktop + mobile screenshots to /tmp/opencode/lifesim-pr8a/.
Covers: offers board sections, dialogue/place offer card, accept flow with
busy retry, navigation during execution, unavailable frame state, evening
gift accept creating exactly one fish object, expired variant line.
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
    CharacterTask,
    Location,
    NpcOffer,
    WorldClock,
    WorldObject,
    bootstrap,
    create_engine_factory,
)
from app.simulation.engine import (
    ensure_offer_facts,
    offer_anna_character_id,
    offer_crate_visual_instance_id,
)
from tests.helpers import auth_client, make_user, session_cookie
from tests.m383.test_settings_browser import _CDP, _chromium_binary, _wait_for_port

SHOTS = Path("/tmp/opencode/lifesim-pr8a")
PLAYER = "plr_browse_offer"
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
        owner = make_user(s, "offer_browse", "ob@example.com")
        pier = Location(world_id=wid, type="pier", name="Причал",
                        x=46, y=91, access_level="public")
        settlement = Location(world_id=wid, type="settlement", name="Посёлок",
                              x=45, y=50, access_level="public")
        s.add_all([pier, settlement])
        s.flush()
        player = Character(
            id=PLAYER, world_id=wid, user_id=owner.id, type="player",
            first_name="Иван", last_name="Петров", birth_date="1990-01-01",
            age=36, sex="M", alive=True, location_id=pier.id,
            control_mode="DIRECT", created_at=0, updated_at=0,
        )
        s.add(player)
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
            visual_instance_id=offer_crate_visual_instance_id(wid, pier.id)).one()
        clock = s.query(WorldClock).filter_by(world_id=wid).first()
        clock.game_timestamp = 100
        clock.is_paused = False
        s.add_all([
            NpcOffer(
                world_id=wid, npc_character_id=anna_id,
                player_character_id=PLAYER, kind="help_unload",
                game_day=0, state="offered", task_id=None, crate_id=crate.id,
                gift_object_id=None, observation_id=None,
                expires_game_ts=1080, created_at=100, updated_at=100,
            ),
            NpcOffer(
                world_id=wid, npc_character_id=anna_id,
                player_character_id=PLAYER, kind="evening_fish",
                game_day=0, state="completed", task_id=None, crate_id=crate.id,
                gift_object_id=None, observation_id=None,
                expires_game_ts=1440, created_at=100, updated_at=100,
            ),
        ])
        s.commit()
    return {
        "engine": engine, "factory": factory, "wid": wid, "owner": owner,
        "pier_id": pier.id, "settlement_id": settlement.id,
        "anna_id": anna_id, "crate_id": crate.id,
    }


@pytest.fixture
def page_env(tmp_path):
    settings = load_config("config/default.yaml")
    settings = settings.model_copy(update={
        "persistence": settings.persistence.model_copy(update={
            "db_path": str(tmp_path / "offers_browser.db"),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
        "world": settings.world.model_copy(update={
            "live_tick_enabled": False}),
        "visual": settings.visual.model_copy(update={
            "enabled": False, "observations_enabled": False}),
    })
    env = _seed(settings, tmp_path)
    app = create_app(settings, env["factory"])
    owner_client = auth_client(app, settings, env["owner"])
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
    proc, stream, websocket, page = _launch_browser(tmp_path, "offers")
    page.call("Page.addScriptToEvaluateOnNewDocument", {"source": """
      try { localStorage.setItem('vl1.welcome.done', '1'); } catch (e) {}
    """})
    page.call("Emulation.setDeviceMetricsOverride", {
        "width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False,
    })
    page.call("Network.setCookie", {
        "url": origin, "name": settings.api.cookie_name,
        "value": session_cookie(settings, env["owner"]), "httpOnly": True,
    })
    data = {
        "settings": settings, "env": env, "app": app, "origin": origin,
        "page": page, "owner_client": owner_client,
    }
    try:
        yield data
    finally:
        _stop_browser(proc, stream, websocket)
        try:
            with env["factory"].begin() as s:
                from app.db.models import User
                row = s.get(User, env["owner"].id)
                if row is not None:
                    row.session_generation = "fixture-finished"
        except Exception:
            pass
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


def _shot(page, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    data = base64.b64decode(page.call("Page.captureScreenshot", {"format": "png"})["data"])
    filename = f"{name}.png" if name.startswith("round") else f"pr8a-{name}.png"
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


def _goto(page, origin, hash_path):
    page.call("Page.navigate", {"url": f"{origin}/?view3d=0{hash_path}"})


def _dismiss_summary(page):
    if page.js("!!document.getElementById('return-summary')"):
        page.js("document.querySelector('#return-summary .return-close').click()")
        page.wait_js("!document.getElementById('return-summary')", timeout=5)


def _assert_summary_stacking(page):
    page.wait_js("!!document.getElementById('return-summary')", timeout=10)
    res = page.js("""(() => {
      const btn = document.querySelector('#chat-offer-host .offer-accept-btn');
      const summary = document.getElementById('return-summary');
      if (!btn || !summary) return { ok: false, btn: !!btn, summary: !!summary };
      const r = btn.getBoundingClientRect();
      const hit = document.elementFromPoint((r.left + r.right) / 2,
        (r.top + r.bottom) / 2);
      const shell = document.querySelector('.world3d-conversation-shell')
        || document.querySelector('.chat-shell');
      const zShell = Number(getComputedStyle(shell).zIndex) || 0;
      const zSummary = Number(getComputedStyle(summary).zIndex) || 0;
      return {
        ok: !!hit && (hit === btn || btn.contains(hit)) && zShell > zSummary,
        hit: hit ? `${hit.tagName}.${hit.className || ''}` : null,
        zShell, zSummary,
        btn: { left: r.left, right: r.right, top: r.top, bottom: r.bottom },
        summary: (() => {
          const s = summary.getBoundingClientRect();
          return { left: s.left, right: s.right, top: s.top, bottom: s.bottom };
        })(),
      };
    })()""")
    assert res["ok"], res


def _assert_offer_buttons_44(page, scope="#chat-offer-host"):
    res = page.js(f"""(() => {{
      const nodes = [...document.querySelectorAll(
        {scope!r} + ' .offer-card-actions button')];
      return nodes.map(n => {{
        const r = n.getBoundingClientRect();
        return {{ text: n.textContent, width: r.width, height: r.height }};
      }});
    }})()""")
    assert len(res) >= 1, res
    assert all(r["width"] >= 44 and r["height"] >= 44 for r in res), res


def _assert_book_clear_of_sections(page):
    res = page.js("""(() => {
      const book = document.querySelector('.ctx-topbar .m3-lens-slot.diary-book');
      const summary = document.querySelector('.ctx-topbar .ctx-sections > summary');
      if (!book || !summary) return { ok: false, book: !!book, summary: !!summary };
      const b = book.getBoundingClientRect();
      const s = summary.getBoundingClientRect();
      const inter = b.left < s.right && b.right > s.left
        && b.top < s.bottom && b.bottom > s.top;
      return {
        ok: !inter && b.width >= 44 && b.height >= 44
          && s.width >= 44 && s.height >= 44,
        inter,
        book: { left: b.left, right: b.right, top: b.top, bottom: b.bottom },
        summary: { left: s.left, right: s.right, top: s.top, bottom: s.bottom },
      };
    })()""")
    assert res["ok"], res


def _assert_portrait_not_clipped(page):
    res = page.js("""(() => {
      const hero = document.querySelector('.chat-shell .chat-hero');
      const status = hero && hero.querySelector('.portrait-status');
      if (!hero || !status) return { ok: false, hero: !!hero, status: !!status };
      const cs = getComputedStyle(status);
      const hr = hero.getBoundingClientRect();
      const sr = status.getBoundingClientRect();
      const inside = sr.left >= hr.left - 1 && sr.right <= hr.right + 1
        && sr.top >= hr.top - 1 && sr.bottom <= hr.bottom + 1;
      return {
        ok: cs.overflow === 'hidden' && cs.textOverflow === 'ellipsis' && inside,
        overflow: cs.overflow, textOverflow: cs.textOverflow,
        hero: { left: hr.left, right: hr.right, top: hr.top, bottom: hr.bottom },
        status: { left: sr.left, right: sr.right, top: sr.top, bottom: sr.bottom },
      };
    })()""")
    assert res["ok"], res


def test_offer_card_boards_evening_desktop_mobile(page_env):
    page = page_env["page"]
    env = page_env["env"]
    origin = page_env["origin"]
    factory = env["factory"]

    # ---- boards: available (help) + completed today (evening) sections ----
    _goto(page, origin, "#/tasks")
    page.wait_js(
        "document.readyState === 'complete' && !!document.querySelector('.tasks-shell')",
        timeout=20)
    page.wait_js("!!document.querySelector('#tasks-offers .offer-card')", timeout=15)
    board_text = page.js("document.getElementById('tasks-offers').textContent")
    assert "Предложения Анны" in board_text
    assert "Доступные" in board_text and "Завершённые" in board_text
    assert "Анна предлагает помочь" in board_text
    assert "Помочь" in board_text and "Отклонить" in board_text
    assert "Анна предлагает рыбу" in board_text
    _dismiss_summary(page)
    _assert_offer_buttons_44(page, "#tasks-offers")
    _shot(page, "round2-desktop-boards")
    _resize(page, 390, 844)
    page.wait_js("!!document.querySelector('.tasks-shell')")
    board_layout = page.js("""(() => {
      const shell = document.querySelector('.tasks-shell');
      const nav = document.querySelector('.topbar.m3-hud .tabs');
      const scrollport = document.scrollingElement;
      scrollport.scrollTop = scrollport.scrollHeight;
      const targetRows = [
        shell.querySelector('[aria-label="Следующее дело"] :is(.tasks-empty, .tasks-next-list)'),
        shell.querySelector('#tasks-opps h2'),
      ].map(el => el && el.getBoundingClientRect().toJSON());
      const leaves = [...document.querySelectorAll('.tasks-shell *')]
        .filter(el => el.checkVisibility()
          && !['SCRIPT', 'STYLE', 'BUTTON', 'A'].includes(el.tagName)
          && [...el.childNodes].some(n => n.nodeType === 3 && n.data.trim()));
      const rows = leaves.map(el => el.getBoundingClientRect())
        .filter(r => r.width > 0 && r.height > 0)
        .sort((a, b) => b.bottom - a.bottom);
      const last = rows[0] || null;
      const nr = nav ? nav.getBoundingClientRect() : null;
      return {
        paddingBottom: parseFloat(getComputedStyle(shell).paddingBottom),
        lastBottom: last ? last.bottom : null,
        navTop: nr ? nr.top : null,
        targetRows,
        scrollTop: scrollport.scrollTop,
        maxScroll: scrollport.scrollHeight - scrollport.clientHeight,
      };
    })()""")
    assert board_layout["paddingBottom"] >= 120, board_layout
    assert board_layout["scrollTop"] == board_layout["maxScroll"] > 0, board_layout
    assert board_layout["lastBottom"] is not None, board_layout
    assert board_layout["navTop"] is not None, board_layout
    assert all(
        row and row["width"] > 0
        and 0 <= row["top"] < row["bottom"] <= board_layout["navTop"]
        for row in board_layout["targetRows"]
    ), board_layout
    assert board_layout["lastBottom"] <= board_layout["navTop"], board_layout
    _shot(page, "round3-mobile-boards-scrolled")
    _resize(page, 1440, 900)
    assert page.js("document.documentElement.scrollWidth === document.documentElement.clientWidth")

    # ---- dialogue card + summary stacking (summary from the world entry) ----
    _goto(page, origin, "#/world")
    page.wait_js("!!document.querySelector('.world-shell')", timeout=20)
    page.call("Page.reload")
    page.wait_js(
        "document.readyState === 'complete' && !!document.querySelector('.world-shell')",
        timeout=20)
    page.wait_js("!!document.getElementById('return-summary')", timeout=10)
    page.js("location.hash = '#/chat'")
    page.wait_js("!!document.querySelector('.chat-shell')", timeout=20)
    page.wait_js(
        "!!document.querySelector('#chat-offer-host .offer-card[data-offer-state=\"offered\"]')",
        timeout=15)
    card_text = page.js("document.getElementById('chat-offer-host').textContent")
    assert "Анна предлагает помочь" in card_text
    assert "Помочь" in card_text and "Отклонить" in card_text
    _assert_summary_stacking(page)
    _assert_offer_buttons_44(page)
    _assert_portrait_not_clipped(page)
    page.wait_js("!!document.querySelector('.chat-hero .portrait-status')", timeout=10)
    _assert_portrait_not_clipped(page)
    _dismiss_summary(page)
    _shot(page, "round2-desktop-offer-card")
    _resize(page, 390, 844)
    page.wait_js("!!document.querySelector('.chat-shell')")
    _assert_book_clear_of_sections(page)
    _assert_offer_buttons_44(page)
    _assert_portrait_not_clipped(page)
    _shot(page, "round2-mobile-offer-card")
    _resize(page, 1440, 900)

    # place context card too
    _goto(page, origin, f"#/location/{env['pier_id']}")
    page.wait_js("!!document.querySelector('.place-shell')", timeout=20)
    page.wait_js("!!document.querySelector('.place-offer-block .offer-card')", timeout=15)
    assert "Анна предлагает помочь" in page.js(
        "document.querySelector('.place-offer-block').textContent")
    _dismiss_summary(page)
    _resize(page, 390, 844)
    page.wait_js("!!document.querySelector('.place-shell')")
    _assert_book_clear_of_sections(page)
    _resize(page, 1440, 900)

    # ---- busy retry then accept ----
    _goto(page, origin, "#/chat")
    page.wait_js(
        "!!document.querySelector('#chat-offer-host .offer-card[data-offer-state="
        "\"offered\"] .offer-accept-btn')",
        timeout=20)
    _dismiss_summary(page)
    with factory() as s:
        s.add(CharacterTask(
            character_id=PLAYER, priority=0, task_type="SLEEP",
            status="active", source="player", parameters="{}",
            created_at=90, started_at=90, ends_at=500,
        ))
        s.commit()
    page.js("document.querySelector('#chat-offer-host .offer-accept-btn').click()")
    page.wait_js(
        "document.getElementById('toast')?.textContent.includes('занят')",
        timeout=10)
    with factory() as s:
        help_row = s.query(NpcOffer).filter_by(kind="help_unload").one()
        assert help_row.state == "offered"
        assert s.query(CharacterTask).filter_by(
            character_id=PLAYER, task_type="HELP_UNLOAD").count() == 0
        # recover from BUSY and retry
        active = s.query(CharacterTask).filter_by(
            character_id=PLAYER, status="active", task_type="SLEEP").one()
        s.delete(active)
        s.commit()
    page.wait_js(
        "!document.querySelector('#chat-offer-host .offer-accept-btn')?.disabled",
        timeout=10)
    page.js("document.querySelector('#chat-offer-host .offer-accept-btn').click()")
    page.wait_js(
        "document.getElementById('chat-offer-host')?.textContent.includes('Помощь принята')",
        timeout=15)
    with factory() as s:
        help_row = s.query(NpcOffer).filter_by(kind="help_unload").one()
        assert help_row.state == "accepted" and help_row.task_id is not None
        task = s.get(CharacterTask, help_row.task_id)
        assert task.task_type == "HELP_UNLOAD" and task.source == "player"
    # navigation during execution (task is planned/active; adapter survives)
    page.js("location.hash = '#/world'")
    page.wait_js("!!document.querySelector('.world-shell')", timeout=15)
    page.js("location.hash = '#/tasks'")
    page.wait_js("!!document.querySelector('.tasks-shell')", timeout=15)
    page.wait_js(
        "document.getElementById('tasks-active')?.textContent.includes('Разгрузка ящика')",
        timeout=10)

    # ---- unavailable frame state (completed help, observations disabled) ----
    with factory() as s:
        help_row = s.query(NpcOffer).filter_by(kind="help_unload").one()
        help_row.state = "completed"
        help_row.observation_id = None
        evening_row = s.query(NpcOffer).filter_by(kind="evening_fish").one()
        evening_row.state = "expired"
        s.commit()
    _goto(page, origin, "#/chat")
    page.wait_js("!!document.querySelector('.chat-shell')", timeout=20)
    page.wait_js(
        "document.getElementById('chat-offer-host')?.textContent"
        ".includes('Кадр встречи недоступен')",
        timeout=15)
    assert "Помощь выполнена" in page.js("document.getElementById('chat-offer-host').textContent")
    _dismiss_summary(page)
    _shot(page, "round2-desktop-completed-frame")

    # ---- evening gift card + accept (exactly one fish) ----
    with factory() as s:
        evening = s.query(NpcOffer).filter_by(kind="evening_fish").one()
        evening.state = "offered"
        evening.gift_object_id = None
        evening.expires_game_ts = 1440
        clock = s.query(WorldClock).filter_by(world_id=env["wid"]).first()
        clock.game_timestamp = 1200
        s.commit()
    _goto(page, origin, "#/world")
    page.wait_js("!!document.querySelector('.world-shell')", timeout=20)
    page.js("location.hash = '#/chat'")
    page.wait_js(
        "document.querySelector('#chat-offer-host')?.textContent.includes('Анна предлагает рыбу')",
        timeout=15)
    page.wait_js(
        "!!document.querySelector('#chat-offer-host .offer-card[data-offer-state="
        "\"offered\"] .offer-accept-btn')",
        timeout=10)
    evening_text = page.js("document.getElementById('chat-offer-host').textContent")
    assert "Принять рыбу" in evening_text
    _dismiss_summary(page)
    _assert_offer_buttons_44(page)
    _shot(page, "round2-desktop-evening")
    _resize(page, 390, 844)
    _assert_book_clear_of_sections(page)
    _shot(page, "round2-mobile-evening")
    _resize(page, 1440, 900)
    page.js("document.querySelector('#chat-offer-host .offer-accept-btn').click()")
    page.wait_js(
        "document.getElementById('chat-offer-host')?.textContent.includes('Рыба получена')",
        timeout=15)
    with factory() as s:
        fish = s.query(WorldObject).filter_by(object_type="fish").all()
        assert len(fish) == 1
        assert fish[0].owner_character_id == PLAYER
        assert fish[0].location_id == env["pier_id"]
        assert fish[0].object_metadata == "{}"
        assert fish[0].visual_instance_id
        assert s.query(NpcOffer).filter_by(kind="evening_fish").one().state == "completed"

    # ---- expired help variant ----
    with factory() as s:
        s.query(NpcOffer).filter_by(kind="help_unload").one().state = "expired"
        s.query(NpcOffer).filter_by(kind="evening_fish").one().state = "expired"
        s.commit()
    _goto(page, origin, "#/world")
    page.wait_js("!!document.querySelector('.world-shell')", timeout=20)
    page.js("location.hash = '#/chat'")
    page.wait_js(
        "document.getElementById('chat-offer-host')?.textContent.includes('Разгрузили сами')",
        timeout=15)
    _dismiss_summary(page)
    expired_visible = page.js("""(() => {
      const host = document.getElementById('chat-offer-host');
      const node = [...host.querySelectorAll('.offer-expired')]
        .find(n => n.textContent.includes('Разгрузили сами'));
      if (!node) return { ok: false };
      const r = node.getBoundingClientRect();
      const hit = document.elementFromPoint((r.left + r.right) / 2,
        (r.top + r.bottom) / 2);
      return {
        ok: node.checkVisibility({ visibilityProperty: true })
          && r.width > 0 && r.height > 0
          && !!hit && (hit === node || node.contains(hit)),
        rect: { left: r.left, right: r.right, top: r.top, bottom: r.bottom },
      };
    })()""")
    assert expired_visible["ok"], expired_visible
    _shot(page, "round2-desktop-expired")
    _resize(page, 390, 844)
    page.wait_js("!!document.querySelector('.chat-shell')")
    _shot(page, "round2-mobile-expired")
    _resize(page, 1440, 900)

    errs = [e for e in page.errors_since()
            if not e.startswith("log error: network ")]
    assert errs == [], errs
