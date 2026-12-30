"""#482 PR-7a — paper diary + letters (real Chromium, production assets).

Covers the browser-facing acceptance contract:
- HUD book anchor in mmoTopPill (aria-label «Дневник», ≥44px) navigates to
  #/diary; PILL_TABS/world-pill stay at 9 (no 10th pill); entries + IDs
  survive reload;
- four diary tabs work (Записи / Письма / Снимки / Цели);
- inbox opens read-only with server unread badge, explicit mark-read marks
  ONLY displayed unread ids, badge changes only after server confirm and
  errors retain unread + allow retry;
- compose → sent appears → auto-reply provenance badge «Автоответ · MVP»;
- album tab (Снимки) sends NO POST /visual/observations on open, renders
  ready/pending/failed/unavailable/stale states;
- goals tab reads active desire read-only and shows honest empty state with
  a #/desire link;
- session switch (user/character identity change) drops a stale in-flight
  private diary response;
- narrow viewport + keyboard operation + clean console; screenshots of all
  four tabs at desktop and mobile widths are saved to /tmp/opencode/lifesim-pr7a.
"""

import base64
import json
import subprocess
import threading
from http import HTTPStatus
from mimetypes import guess_type
from pathlib import Path
from queue import Queue
from urllib.parse import urlsplit

import pytest
from websockets.datastructures import Headers
from websockets.http11 import Response
from websockets.sync.client import connect
from websockets.sync.server import serve

from tests.m307.journey_harness import WORLD, _base
from tests.m383.test_settings_browser import (
    _CDP,
    _chromium_binary,
    _product_errors,
    _wait_for_port,
)

WEB = Path(__file__).resolve().parents[2] / "backend/app/web"
SHOTS = Path("/tmp/opencode/lifesim-pr7a")

PAGE_HTML = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:,">
<link rel="stylesheet" href="/static/style.css">
</head><body><div id="app"></div><div id="toast" class="toast hidden"></div>
<script>
window.__api = __API_DATA__;
window.__calls = [];
window.__held = {};
const fetchAsset = window.fetch.bind(window);
window.fetch = async (input, init) => {
  const url = new URL(typeof input === "string" ? input : input.url, location.href);
  if (url.origin !== location.origin || url.pathname.startsWith("/static/")) {
    return fetchAsset(input, init);
  }
  const method = (init?.method || input.method || "GET").toUpperCase();
  const key = `${method} ${url.pathname}${url.search}`;
  window.__calls.push([method, url.pathname + url.search,
                       init?.body ? JSON.parse(init.body) : null]);
  const reply = window.__api[key] || null;
  if (!reply) {
    console.error("Missing API fixture:", key);
    return new Response('{"detail":"not stubbed"}', {status: 404});
  }
  if (reply.hold) await new Promise(resolve => { window.__held[key] = resolve; });
  return new Response(JSON.stringify(reply.body), {
    status: reply.status, headers: {"content-type": "application/json"},
  });
};
</script>
<script type="module" src="/static/app.js"></script>
</body></html>
"""

ENTRY_SUFFIX = b"\nexport { S, route, resetGameUiContext };\n"
DIARY_KEY = "GET /characters/1/diary?limit=30"
ENTRIES_BODY = {"items": [
    {"id": 102, "kind": "creature_interacted", "game_timestamp": 1500,
     "title": "Знакомство с Эксилой",
     "body": "Иван Петров погладил Эксилу."},
    {"id": 101, "kind": "task_completed", "game_timestamp": 1400,
     "title": "Дело выполнено", "body": "Дело «еда» выполнено."},
], "next_cursor": None}
INBOX_BODY = {"unread_marked": 0, "unread_count": 2, "messages": [
    {"id": 201, "from": "2", "body": "Письмо первое",
     "created_at": 1450, "read_at": None, "is_auto_reply": False},
    {"id": 202, "from": "101", "body": "Письмо второе",
     "created_at": 1460, "read_at": None, "is_auto_reply": True},
]}
SNAPSHOTS_BODY = {"items": [
    {"id": 301, "target": {"kind": "location", "id": "1"}, "status": "ready",
     "asset": {"url": "/static/static/map/world-island.jpg",
               "mime": "image/jpeg", "width": 1, "height": 1},
     "is_current": True, "stale_reason": None, "captured_game_ts": 1500},
    {"id": 302, "target": {"kind": "character", "id": "2"},
     "status": "pending", "asset": None, "is_current": True,
     "stale_reason": None, "captured_game_ts": 1490},
    {"id": 303, "target": {"kind": "world_object", "id": "5"},
     "status": "failed", "asset": None, "is_current": False,
     "stale_reason": "observer_moved", "captured_game_ts": 1480},
    {"id": 304, "target": {"kind": "region", "id": "1"},
     "status": "unavailable", "asset": None, "is_current": True,
     "stale_reason": None, "captured_game_ts": 1470},
    {"id": 305, "target": {"kind": "location", "id": "1"}, "status": "ready",
     "asset": {"url": "data:image/png;base64,AAAA",
               "mime": "image/png", "width": 1, "height": 1},
     "is_current": True, "stale_reason": None, "captured_game_ts": 1460},
], "next_cursor": None}
DESIRE = {
    "id": 1, "source_text": "Найти друзей", "catalog_key": "relationships",
    "status": "active", "interpretation": {"title_ru": "Отношения"},
    "created_at": 1200, "updated_at": 1200, "replaced_by": None,
}


def _reply(body, status=200, *, hold=False):
    return {"body": body, "status": status, "hold": hold}


def _api_data(*, hold_diary=False, diary_body=None, desire=DESIRE):
    data = {f"GET {path}": reply for path, reply in _base().items()}
    data.update({
        "GET /world": _reply({
            **WORLD, "presence_authority_enabled": False, "creatures": []}),
        "GET /weather": _reply({"enabled": False}),
        "GET /messages": _reply(INBOX_BODY),
        "GET /messages/sent": _reply([]),
        DIARY_KEY: _reply(diary_body or ENTRIES_BODY, hold=hold_diary),
        "GET /characters/2/diary?limit=30": _reply({
            "items": [], "next_cursor": None}),
        "GET /characters/1/observations?limit=30": _reply(SNAPSHOTS_BODY),
        "GET /characters/1/desire": _reply({"desire": desire}),
        "GET /characters/1/relationships": _reply([
            {"other_id": "2", "other_name": "Фар", "affection": 10.0,
             "trust": 0.0, "familiarity": 1.0, "romantic_interest": 0.0,
             "respect": 0.0, "updated_at": 1},
        ]),
        "GET /characters/1/tasks": _reply(
            {"planned": [], "active": [], "recent_terminal": []}),
        "GET /characters/1/return-summary": _reply({
            "state": "first", "boundary": "acknowledged_snapshot",
            "through": 0, "next": 0, "has_more": False,
            "game_timestamp": 1500, "hero": {"alive": True, "location": None},
            "tasks": {"active": [], "planned": [], "completed": []},
            "events": [],
        }, hold=True),
    })
    return data


@pytest.fixture
def open_page(tmp_path):
    chrome = _chromium_binary()
    sockets = Queue()
    html = ""
    counter = {"n": 0}

    def http(connection, request):
        path = urlsplit(request.path).path
        if path == "/ws":
            return None
        if path == "/":
            body, media = html.encode("utf-8"), "text/html; charset=utf-8"
        else:
            asset = (WEB / path.removeprefix("/static/")).resolve()
            if (
                not path.startswith("/static/") or not asset.is_relative_to(WEB)
                or not asset.is_file()
            ):
                return connection.respond(HTTPStatus.NOT_FOUND, "Not found")
            body, media = asset.read_bytes(), guess_type(asset.name)[0]
            if path == "/static/app.js":
                body += ENTRY_SUFFIX
        headers = Headers({
            "Content-Type": media or "application/octet-stream",
            "Content-Length": str(len(body)), "Connection": "close"})
        return Response(200, "OK", headers, body)

    def feed(socket):
        socket.send('{"type":"hello","cursor":0}')
        sockets.put(socket)
        for _ in socket:
            pass

    with serve(feed, "127.0.0.1", 0, process_request=http) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        profile = tmp_path / "chrome"
        stderr_path = tmp_path / "chrome.stderr.log"
        try:
            with stderr_path.open("wb") as stderr:
                process = subprocess.Popen(
                    [chrome, "--headless=new", "--no-sandbox",
                     "--disable-dev-shm-usage", "--disable-gpu",
                     "--disable-background-networking", "--no-first-run",
                     "--no-default-browser-check", "--remote-debugging-port=0",
                     f"--user-data-dir={profile}", "about:blank"],
                    stdout=subprocess.DEVNULL, stderr=stderr,
                )
            try:
                port = _wait_for_port(
                    profile / "DevToolsActivePort", process, stderr_path)
                import urllib.request

                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/json/list", timeout=5) as reply:
                    target = next(t for t in json.load(reply)
                                  if t["type"] == "page")
                with connect(target["webSocketDebuggerUrl"],
                             open_timeout=5) as socket:
                    page = _CDP(socket)
                    for domain in ("Runtime", "Log"):
                        page.call(f"{domain}.enable")

                    def navigate(width, height, *, route="diary",
                                 overrides=None):
                        nonlocal html
                        data = {**_api_data(), **(overrides or {})}
                        html = PAGE_HTML.replace(
                            "__API_DATA__", json.dumps(data))
                        page.call("Emulation.setDeviceMetricsOverride", {
                            "width": width, "height": height,
                            "deviceScaleFactor": 1, "mobile": False,
                        })
                        page.call("Emulation.setEmulatedMedia", {
                            "features": [{
                                "name": "prefers-reduced-motion",
                                "value": "reduce"}],
                        })
                        origin = (
                            f"http://127.0.0.1:{server.socket.getsockname()[1]}")
                        counter["n"] += 1
                        page.call("Page.navigate", {
                            "url": f"{origin}/?view3d=0&t={counter['n']}#/{route}"})
                        ready = (".world-shell" if route == "world"
                                 else "#diary-shell")
                        page.wait_js(
                            "document.readyState === 'complete' && "
                            f"!!document.querySelector({ready!r})",
                            timeout=8,
                        )
                        return page, sockets

                    yield navigate
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        finally:
            server.shutdown()
            thread.join(timeout=5)


def _calls(page, path=""):
    return [row for row in page.js("window.__calls")
            if row[1].startswith(path)]


def _set_reply(page, key, reply):
    page.js(f"void (window.__api[{json.dumps(key)}] = {json.dumps(reply)})")


def _click_text(page, scope, text):
    ok = page.js(f"""(() => {{
      const root = document.querySelector({json.dumps(scope)});
      if (!root) return false;
      const node = [...root.querySelectorAll('button, a')]
        .find(n => n.textContent.trim() === {json.dumps(text)});
      if (!node) return false;
      node.click();
      return true;
    }})()""")
    assert ok, (scope, text)


def _open_tab(page, label):
    assert page.js(f"""(() => {{
      const btn = [...document.querySelectorAll('.diary-tab')]
        .find(b => b.textContent.trim().startsWith({json.dumps(label)}));
      if (!btn) return false;
      btn.click();
      return true;
    }})()""")
    page.wait_js(
        "document.querySelector('.diary-panel h2')?.textContent === "
        + json.dumps(label))


def _shot(page, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    data = page.call("Page.captureScreenshot", {"format": "png"})
    (SHOTS / name).write_bytes(base64.b64decode(data["data"]))


# ---------- 1: book anchor, no 10th pill, reload persistence ----------

def test_book_anchor_opens_diary_and_reload_preserves_entries(open_page):
    page, _ = open_page(1440, 900, route="world")
    # PILL_TABS stays 9 (no 10th world-pill pill)
    assert page.js("document.querySelectorAll('.world-pill a').length") == 9
    facts = page.js("""(() => {
      const a = document.querySelector('.m3-toppill .diary-book');
      if (!a) return null;
      const r = a.getBoundingClientRect();
      return {href: a.getAttribute('href'), label: a.getAttribute('aria-label'),
              w: r.width, h: r.height, text: a.textContent.trim()};
    })()""")
    assert facts is not None, "HUD book anchor missing from mmoTopPill"
    assert facts["href"] == "#/diary"
    assert facts["label"] == "Дневник"
    assert facts["w"] >= 44 and facts["h"] >= 44, facts
    assert page.js("(document.querySelector('.diary-book').click(), true)")
    page.wait_js("location.hash === '#/diary' && !!document.querySelector('#diary-shell')")
    page.wait_js("document.querySelectorAll('.diary-entry').length === 2")
    ids = page.js("[...document.querySelectorAll('.diary-entry')]"
                  ".map(e => e.dataset.entryId)")
    assert ids == ["102", "101"]
    assert page.js("document.querySelectorAll('.diary-tab').length") == 4
    assert page.js("document.querySelectorAll('.world-pill a').length") == 0
    # reload keeps server entries + IDs
    page.call("Page.reload", {"ignoreCache": True})
    page.wait_js("document.readyState === 'complete' && "
                 "!!document.querySelector('#diary-shell')")
    page.wait_js("document.querySelectorAll('.diary-entry').length === 2")
    assert page.js("[...document.querySelectorAll('.diary-entry')]"
                   ".map(e => e.dataset.entryId)") == ids
    assert page.js("location.hash") == "#/diary"
    assert _product_errors(page.errors_since(0)) == []


# ---------- 2: letters inbox / badge / explicit mark-read / compose ----------

def test_letters_badge_mark_read_error_retry_and_compose(open_page):
    page, _ = open_page(1440, 900, route="diary")
    page.wait_js("document.querySelectorAll('.diary-entry').length === 2")
    # badge from server unread_count even before opening the letters tab
    page.wait_js("document.querySelector('.diary-unread-badge')?.textContent === '2'")
    _open_tab(page, "Письма")
    page.wait_js("document.querySelectorAll('.diary-letter').length === 2")
    # opening inbox never marks read
    assert any("mark_read" in path for _, path, _ in _calls(page, "/messages")) is False
    assert page.js("document.querySelectorAll('.diary-letter.unread').length") == 2
    assert "Непрочитанных: 2" in page.js(
        "document.querySelector('.diary-unread-line').textContent")

    # mark-read failure: badge and unread rows retained, retry button works
    _set_reply(page, "POST /messages/mark-read",
               _reply({"detail": "temporary"}, 503))
    _click_text(page, ".diary-panel", "Отметить прочитанными")
    page.wait_js("document.querySelector('.diary-status')?.textContent"
                 ".includes('Не удалось отметить')")
    assert page.js("document.querySelector('.diary-unread-badge').textContent") == "2"
    assert page.js("document.querySelectorAll('.diary-letter.unread').length") == 2
    assert not page.js("document.querySelector('.diary-mark-btn').disabled")

    # success: marks ONLY displayed unread ids; badge updates after confirm
    _set_reply(page, "POST /messages/mark-read",
               _reply({"marked": 2, "unread_count": 0}))
    _click_text(page, ".diary-panel", "Отметить прочитанными")
    page.wait_js("document.querySelector('.diary-unread-badge')?.textContent === '0'")
    assert page.js("document.querySelectorAll('.diary-letter.unread').length") == 0
    mark_calls = [row for row in _calls(page, "/messages/mark-read")]
    assert len(mark_calls) == 2
    assert mark_calls[-1][2] == {"ids": [201, 202]}
    assert not any(call[0] == "GET" and "mark_read" in call[1]
                   for call in _calls(page, "/messages"))

    # compose: sent appears, auto-reply appears with provenance badge
    sent_body = "Привет, Фар!"
    _set_reply(page, "POST /messages",
               _reply({"message_id": 501, "status": "sent"}))
    _set_reply(page, "GET /messages", _reply({
        "unread_marked": 0, "unread_count": 1,
        "messages": [{
            "id": 502, "from": "2", "body": "Фар ответил: Привет, P!",
            "created_at": 1600, "read_at": None, "is_auto_reply": True,
        }],
    }))
    _set_reply(page, "GET /messages/sent", _reply([{
        "id": 501, "to": "2", "body": sent_body, "created_at": 1600}]))
    assert page.js(f"""(() => {{
      const s = document.querySelector('#diary-compose-to');
      s.value = '2';
      const t = document.querySelector('#diary-compose-body');
      t.value = {json.dumps(sent_body)};
      return s.value === '2' && t.value.length > 0;
    }})()""")
    _click_text(page, ".diary-compose", "Отправить")
    page.wait_js("document.querySelector('.diary-sent')?.textContent"
                 f".includes({json.dumps(sent_body)})")
    page.wait_js("document.querySelector('.diary-letter')?.textContent"
                 ".includes('Фар ответил')")
    post = [row for row in _calls(page, "/messages")
            if row[0] == "POST" and row[1] == "/messages"]
    assert post[-1][2] == {"to_character_id": "2", "body": sent_body}
    badges = page.js("""[...document.querySelectorAll('.diary-letter')]
      .map(row => ({
        text: row.querySelector('.diary-letter-body')?.textContent,
        badge: row.querySelector('.diary-auto-badge')?.textContent || null,
      }))""")
    reply_row = next(row for row in badges if "Фар ответил" in (row["text"] or ""))
    assert reply_row["badge"] == "Автоответ · MVP"
    assert page.js("document.querySelector('.diary-unread-badge').textContent") == "1"
    assert _product_errors(page.errors_since(0)) == []


# ---------- 3: snapshots (GET only) and goals tabs ----------

def test_snapshots_no_generation_and_goals_read_only(open_page):
    page, _ = open_page(1440, 900, route="diary")
    _open_tab(page, "Снимки")
    page.wait_js("document.querySelectorAll('.diary-snap').length === 5")
    assert page.js("document.querySelector('.diary-more').hidden") is True
    assert page.js("getComputedStyle(document.querySelector('.diary-more')).display") == "none"
    assert any(call[0] == "GET" and call[1].startswith(
        "/characters/1/observations") for call in _calls(page))
    assert not any(call[0] == "POST" and call[1].startswith("/visual/observations")
                   for call in _calls(page)), "tab open must never generate"
    page.wait_js("[...document.querySelectorAll('.diary-snap')]"
                 ".find(n => n.dataset.observationId === '305')"
                 "?.textContent.includes('Не удалось')")
    text = page.js("document.querySelector('.diary-snaps').textContent")
    for needle in ("Готовится…", "Не удалось создать снимок.",
                   "Снимок недоступен.", "Устарел"):
        assert needle in text, needle
    page.wait_js("[...document.querySelectorAll('.diary-snap')]"
                 ".find(n => n.dataset.observationId === '301')"
                 ".querySelector('img')?.naturalWidth > 0")

    _open_tab(page, "Цели")
    page.wait_js("!!document.querySelector('.diary-goal')")
    goal_text = page.js("document.querySelector('.diary-goal').textContent")
    assert "Найти друзей" in goal_text and "Отношения" in goal_text
    assert page.js(
        "document.querySelector('.diary-goal a').getAttribute('href')") == "#/desire"
    # honest empty state on the same read-only endpoint
    _set_reply(page, "GET /characters/1/desire", _reply({"desire": None}))
    _open_tab(page, "Записи")
    _open_tab(page, "Цели")
    page.wait_js("document.querySelector('.diary-goal')?.textContent"
                 ".includes('Активной цели нет')")
    assert page.js(
        "document.querySelector('.diary-goal a').getAttribute('href')") == "#/desire"
    # no writes anywhere on snapshots/goals tabs
    writes = [row for row in page.js("window.__calls")
              if row[0] not in ("GET", "HEAD")]
    assert [row[:2] for row in writes] == []


# ---------- 3b: hidden badge until server count; empty-page auto-fetch ----------

def test_unread_badge_hidden_until_server_count_arrives(open_page):
    page, _ = open_page(1440, 900, route="diary", overrides={
        "GET /messages": _reply(INBOX_BODY, hold=True),
    })
    page.wait_js("document.querySelectorAll('.diary-entry').length === 2")
    state = page.js("""(() => {
      const b = document.querySelector('.diary-unread-badge');
      return {hidden: b.hidden, text: b.textContent,
              display: getComputedStyle(b).display};
    })()""")
    assert state == {"hidden": True, "text": "", "display": "none"}, state
    page.js("window.__held['GET /messages']()")
    page.wait_js("document.querySelector('.diary-unread-badge')?.textContent === '2'")
    assert page.js("document.querySelector('.diary-unread-badge').hidden") is False
    assert _product_errors(page.errors_since(0)) == []


def test_entries_empty_page_autofetches_bounded_and_true_empty_text(open_page):
    entry = {"id": 777, "kind": "task_completed", "game_timestamp": 1500,
             "title": "Дело выполнено", "body": "Дело «еда» выполнено."}
    page, _ = open_page(1440, 900, route="diary", overrides={
        DIARY_KEY: _reply({"items": [], "next_cursor": 42}),
        "GET /characters/1/diary?limit=30&cursor=42":
            _reply({"items": [], "next_cursor": 43}),
        "GET /characters/1/diary?limit=30&cursor=43":
            _reply({"items": [entry], "next_cursor": None}),
    })
    page.wait_js("document.querySelectorAll('.diary-entry').length === 1")
    assert page.js("document.querySelector('[data-entry-id]').dataset.entryId") == "777"
    assert "Записей пока нет" not in page.js(
        "document.querySelector('.diary-status').textContent")
    diary_calls = [c[1] for c in _calls(page, "/characters/1/diary")]
    assert diary_calls == [
        "/characters/1/diary?limit=30",
        "/characters/1/diary?limit=30&cursor=42",
        "/characters/1/diary?limit=30&cursor=43",
    ], diary_calls
    # truly empty (no cursor) shows the honest empty text
    page, _ = open_page(1440, 900, route="diary", overrides={
        DIARY_KEY: _reply({"items": [], "next_cursor": None}),
    })
    page.wait_js("document.querySelector('.diary-status')?.textContent"
                 "=== 'Записей пока нет.'")
    assert _product_errors(page.errors_since(0)) == []


# ---------- 3c: mobile diary chrome + single-row tabs + bottom clearance ----------

def test_mobile_diary_chrome_tabs_and_bottom_clearance(open_page):
    page, _ = open_page(390, 844, route="diary")
    page.wait_js("document.querySelectorAll('.diary-entry').length === 2")
    assert page.js("document.body.classList.contains('world3d-diary-active')")
    assert page.js("getComputedStyle(document.querySelector('.m3-hero')).display") == "none"
    assert page.js(
        "getComputedStyle(document.querySelector('.m3-compass')).display") == "none"
    geom = page.js("""(() => {
      const shell = document.querySelector('.diary-shell');
      const tabs = [...document.querySelectorAll('.diary-tab')]
        .map(b => b.getBoundingClientRect());
      const shellRect = shell.getBoundingClientRect();
      return {
        pad: parseFloat(getComputedStyle(shell).paddingBottom),
        tops: [...new Set(tabs.map(t => Math.round(t.top)))],
        heights: tabs.map(t => t.height),
        left: tabs[0].left, right: tabs[tabs.length - 1].right,
        shellLeft: shellRect.left, shellRight: shellRect.right,
      };
    })()""")
    assert geom["pad"] >= 120, geom
    assert len(geom["tops"]) == 1 and all(h >= 44 for h in geom["heights"]), geom
    assert geom["left"] >= geom["shellLeft"] and geom["right"] <= geom["shellRight"], geom
    # letters mark-read button can be scrolled clear of the fixed bottom nav
    _open_tab(page, "Письма")
    page.wait_js("!!document.querySelector('.diary-mark-btn')")
    mark = page.js("""(() => {
      const btn = document.querySelector('.diary-mark-btn');
      btn.scrollIntoView({ block: 'center' });
      const r = btn.getBoundingClientRect();
      const hit = document.elementFromPoint((r.left + r.right) / 2,
        (r.top + r.bottom) / 2);
      return {visible: r.top >= 0 && r.bottom <= innerHeight,
              hit: !!hit && (hit === btn || btn.contains(hit))};
    })()""")
    assert mark["visible"] and mark["hit"], mark
    _open_tab(page, "Снимки")
    page.wait_js("document.querySelectorAll('.diary-snap').length === 5")
    page.wait_js("[...document.querySelectorAll('.diary-snap')]"
                 ".find(n => n.dataset.observationId === '305')"
                 "?.textContent.includes('Не удалось')")
    second = page.js("""(() => {
      const snap = document.querySelector('.diary-snap:nth-child(5)');
      snap.scrollIntoView({ block: 'center' });
      const r = snap.getBoundingClientRect();
      const hit = document.elementFromPoint((r.left + r.right) / 2,
        (r.top + r.bottom) / 2);
      return {visible: r.top >= 0 && r.bottom <= innerHeight,
              hit: !!hit && (hit === snap || snap.contains(hit))};
    })()""")
    assert second["visible"] and second["hit"], second
    # leaving the diary clears the body chrome class
    page.js("location.hash = '#/people'")
    page.wait_js("!!document.querySelector('.people-shell')")
    assert not page.js("document.body.classList.contains('world3d-diary-active')")
    assert _product_errors(page.errors_since(0)) == []


# ---------- 4: session switch drops stale private diary response ----------

def test_session_switch_drops_stale_diary_response(open_page):
    secret = {"items": [{
        "id": 999, "kind": "task_completed", "game_timestamp": 1500,
        "title": "СЕКРЕТ СТАРОГО СЕАНСА", "body": "private old identity",
    }], "next_cursor": None}
    page, _ = open_page(1440, 900, route="diary", overrides={
        DIARY_KEY: _reply(secret, hold=True),
    })
    # request is in flight (loading)
    page.wait_js("!!window.__held['GET /characters/1/diary?limit=30']")
    page.wait_js("document.querySelector('.diary-status')?.textContent"
                 ".includes('Загрузка записей')")
    # session switch: new user object + new character identity, route again
    assert page.js("""(async () => {
      const m = await import('/static/app.js');
      m.S.user = { id: 2, username: 'other', role: 'player' };
      m.S.character = { ...m.S.character, id: '2', name: 'Other' };
      m.route();
      return true;
    })()""", await_promise=True) is True
    page.wait_js("document.querySelector('.diary-status')?.textContent"
                 ".includes('Записей пока нет')")
    # release stale old response; it must be dropped
    page.js("window.__held['GET /characters/1/diary?limit=30']()")
    page.wait_js("document.querySelector('.diary-status')?.textContent"
                 ".includes('Записей пока нет')")
    assert not page.js("document.body.textContent.includes('СЕКРЕТ СТАРОГО СЕАНСА')")
    assert not page.js("document.querySelector('[data-entry-id=\"999\"]')")
    assert _product_errors(page.errors_since(0)) == []


# ---------- 5: narrow viewport, keyboard, clean console, screenshots ----------

@pytest.mark.parametrize("width,height,name", [
    (1440, 900, "desktop"), (390, 844, "mobile"),
])
def test_diary_tabs_responsive_keyboard_console_and_screenshots(
        open_page, width, height, name):
    page, _ = open_page(width, height, route="diary")
    page.wait_js("document.querySelectorAll('.diary-entry').length === 2")
    assert page.js("""Math.max(document.documentElement.scrollWidth,
        document.body.scrollWidth) - document.documentElement.clientWidth""") <= 0
    for tab in ("Записи", "Письма", "Снимки", "Цели"):
        _open_tab(page, tab)
        page.wait_js("document.querySelector('.diary-panel')?.textContent.length > 5")
        _shot(page, f"round2-diary-{name}-{tab.lower()}.png")
        assert page.js("""Math.max(document.documentElement.scrollWidth,
            document.body.scrollWidth) - document.documentElement.clientWidth""") <= 0
    # keyboard: Tab between tabs, Space activates the focused tab
    page.js("document.querySelector('.diary-tab').focus()")
    assert page.js("document.activeElement.textContent.trim().startsWith('Записи')")
    page.press("Tab", "Tab", 9)
    assert page.js("document.activeElement.textContent.trim().startsWith('Письма')")
    page.press(" ", "Space", 32)
    page.wait_js("document.querySelector('.diary-panel h2')?.textContent === 'Письма'")
    assert page.js("document.querySelector('.diary-tab.active')"
                   ".textContent.trim().startsWith('Письма')")
    # visible focus indicator on controls
    focus = page.js("""(() => {
      const el = document.querySelector('.diary-tab.active');
      const css = getComputedStyle(el);
      return {outline: css.outlineStyle, width: css.outlineWidth};
    })()""")
    assert focus["outline"] != "none" or page.js(
        "getComputedStyle(document.querySelector('.diary-tab')).outlineStyle") != "none"
    # verify tab targets are ≥44px
    small = page.js("""[...document.querySelectorAll(
        '.diary-shell button, .diary-shell a')].map(n => {
          const r = n.getBoundingClientRect();
          return {t: n.textContent.trim(), w: r.width, h: r.height};
        }).filter(x => x.w < 44 || x.h < 44)""")
    assert small == [], small
    assert _product_errors(page.errors_since(0)) == []


# ---------- round 3 proof gaps: mobile album clearance + goals tan area ----------

def test_mobile_album_last_card_clear_of_bottom_nav_when_scrolled(open_page):
    page, _ = open_page(390, 844, route="diary")
    _open_tab(page, "Снимки")
    page.wait_js("document.querySelectorAll('.diary-snap').length === 5")
    page.wait_js("[...document.querySelectorAll('.diary-snap')]"
                 ".find(n => n.dataset.observationId === '305')"
                 "?.textContent.includes('Не удалось')")
    facts = page.js("""(() => {
      const doc = document.scrollingElement || document.documentElement;
      const shell = document.querySelector('.diary-shell');
      // Scroll the diary page container to the bottom (album row 2 visible).
      doc.scrollTop = doc.scrollHeight;
      if (shell && shell.scrollHeight > shell.clientHeight) {
        shell.scrollTop = shell.scrollHeight;
      }
      window.scrollTo(0, doc.scrollHeight);
      const cards = [...document.querySelectorAll('.diary-snap')];
      const last = cards[cards.length - 1].getBoundingClientRect();
      const nav = document.querySelector('.topbar.m3-hud .tabs')
        .getBoundingClientRect();
      return {
        scrollTop: doc.scrollTop, scrollHeight: doc.scrollHeight,
        clientHeight: doc.clientHeight,
        shellTop: shell.scrollTop, shellScrollHeight: shell.scrollHeight,
        shellClientHeight: shell.clientHeight,
        shellPadBottom: parseFloat(getComputedStyle(shell).paddingBottom),
        lastBottom: last.bottom, lastTop: last.top,
        navTop: nav.top, navBottom: nav.bottom,
        gap: nav.top - last.bottom, vh: innerHeight,
      };
    })()""")
    assert facts["lastTop"] >= 0 and facts["lastBottom"] <= facts["vh"], facts
    assert facts["lastBottom"] <= facts["navTop"], (
        "last album card must clear the fixed bottom nav at full scroll", facts)
    assert facts["gap"] >= 0, facts
    _shot(page, "round3-mobile-album-scrolled.png")


def test_mobile_goals_area_below_panel_is_shell_background_not_stray(open_page):
    # Round-3 DOM probe finding: the ~120px tan area below the short Goals
    # panel is the .diary-shell container itself — its scoped mobile
    # padding-bottom:120px (bottom-nav clearance) painted with the shell's
    # warm paper background (rgb(243, 236, 223)). It is intentional shell
    # background/padding, holds no interactive content, and is kept.
    page, _ = open_page(390, 844, route="diary")
    _open_tab(page, "Цели")
    page.wait_js("document.querySelector('.diary-goal')?.textContent"
                 ".includes('Найти друзей')")
    probe = page.js("""(() => {
      const shell = document.querySelector('.diary-shell');
      const panel = document.querySelector('.diary-panel');
      const sr = shell.getBoundingClientRect();
      const pr = panel.getBoundingClientRect();
      const x = Math.round(sr.left + sr.width / 2);
      const y = Math.round(Math.min(sr.bottom - 8, pr.bottom + 60));
      const hit = document.elementFromPoint(x, y);
      const panelBelow = document.elementsFromPoint(x, y)
        .map(n => n.className && String(n.className));
      return {
        shellRect: {left: sr.left, right: sr.right, top: sr.top, bottom: sr.bottom},
        panelBottom: pr.bottom,
        point: [x, y],
        hitTag: hit ? hit.tagName : null,
        hitClass: hit ? String(hit.className) : null,
        hitId: hit ? hit.id : null,
        isShell: hit === shell,
        interactiveAtPoint: !!(hit && hit.closest
          && (hit.closest('button, a, input, select, textarea'))),
        panelBelow,
        shellBg: getComputedStyle(shell).backgroundColor,
        shellPadBottom: parseFloat(getComputedStyle(shell).paddingBottom),
      };
    })()""")
    assert probe["isShell"], probe
    assert probe["hitId"] == "diary-shell", probe
    assert probe["interactiveAtPoint"] is False, probe
    assert probe["shellPadBottom"] >= 120, probe
    assert probe["shellBg"] == "rgb(243, 236, 223)", probe
    assert probe["panelBottom"] < probe["point"][1] < probe["shellRect"]["bottom"], probe
