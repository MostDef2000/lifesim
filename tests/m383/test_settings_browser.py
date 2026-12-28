"""#383 — Settings (#/settings) acceptance in REAL Chromium.

Executed end-to-end against the production ``backend/app/web/app.js`` +
``style.css`` (bytes read from the working tree, served over a local HTTP
origin). The page boots through the real ``route()`` → ``viewSettings()`` →
``renderSettings()`` path; ONLY the backend API is stubbed (a fetch shim
installed before app.js — there is no server in this sandbox).

Covered — accepted #383 handoff:

1. At 1440×900 and 390×844 ``#/settings`` renders, produces ZERO console
   errors (uncaught exceptions, console.error, error-level log entries) and
   no horizontal overflow (``documentElement.scrollWidth == clientWidth``).
2. REAL keyboard input (CDP ``Input.dispatchKeyEvent``) changes a preference
   — preset radio (ArrowDown), reduced-motion toggle (Space), UI-scale
   slider (ArrowRight) — and the «Сохранение» section immediately shows the
   truthful state: writable storage → «Настройки сохраняются автоматически
   в этом браузере»; a denied ``localStorage.setItem`` write → «Применено
   только в этой сессии — браузер не дал сохранить настройки», asserted
   WITHOUT the focused control being replaced or blurred (identity + mark +
   ``isConnected`` + still ``document.activeElement``).
3. Preferences survive a reload while storage is writable (``vl1.settings.v1``).
4. «← Вернуться на карту» navigates ONLY: hash becomes ``ctxBackHash()``,
   no movement command (``POST /actions``) is issued, the current LOD
   (``S.mapLod``) and the selected POI (``gameUiContext.selectedPoiId``)
   are not mutated by the control.
5. No user-facing AUTONOMOUS/GUIDED/DIRECT selector in the DOM.
6. ≥44px target on the return link; a visible focus ring after keyboard
   focus/activation.

Chromium: ``shutil.which`` first, then the sandbox binary at
``.opencode/browser/chromium``; if neither exists the test FAILS (it never
skips when the binary is present). Follows the tests/m367 real-Chromium
pattern (``--remote-debugging-port=0`` + ``DevToolsActivePort``, real CDP
Tab for ``:focus-visible``).
"""
import io
import json
import shutil
import subprocess
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

import pytest
from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "backend" / "app" / "web"
CHROMIUM_FALLBACK = Path(
    "/home/mostdef/vibe/projects/ai-playground/.opencode/browser/chromium"
)

WRITABLE_LINE = "Настройки сохраняются автоматически в этом браузере"
SESSION_LINE = "Применено только в этой сессии — браузер не дал сохранить настройки"
PRESET_ORDER = ["high", "balanced", "low-mobile"]

# Only the API is stubbed; app.js, style.css and static assets are the REAL
# working-tree bytes served over http://127.0.0.1 (a trustworthy origin, so
# localStorage is available).
STUB_JS = """
window.__net = [];
const mkJson = (body, status) => new Response(JSON.stringify(body), {
  status: status || 200, headers: {"content-type": "application/json"}});
const CHAR = {id: 7, name: "Тестер", control_mode: "AUTONOMOUS",
  location_id: 7, money: 100, job: null, needs: {}, is_owner: false};
const LOCS = [{id: 7, name: "Причал", type: "pier", x: 120, y: 80}];
window.fetch = (input, init) => {
  const url = typeof input === "string" ? input : (input && input.url) || "";
  const path = url.split("?")[0];
  const method = ((init && init.method)
    || (input && input.method) || "GET").toUpperCase();
  window.__net.push(method + " " + path);
  if (path === "/auth/me") {
    return Promise.resolve(mkJson({id: 1, username: "tester", role: "player"}));
  }
  if (path.indexOf("/characters/by-user/") === 0) {
    return Promise.resolve(mkJson([CHAR]));
  }
  if (path === "/characters/7") return Promise.resolve(mkJson(CHAR));
  if (path === "/locations") return Promise.resolve(mkJson(LOCS));
  if (path === "/world") return Promise.resolve(mkJson({game_timestamp: 600}));
  if (path === "/weather") return Promise.resolve(mkJson(null));
  if (path === "/events") return Promise.resolve(mkJson([]));
  return Promise.resolve(mkJson({detail: "not stubbed"}, 404));
};
"""

PAGE_HTML = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ВЛ1: Рейнеке — #383 settings probe</title>
<link rel="stylesheet" href="/static/style.css"></head>
<body>
<div id="app"><noscript>Нужен JavaScript.</noscript></div>
<div id="toast" class="toast hidden"></div>
<script>__STUB__</script>
<script type="module" src="/static/app.js"></script>
</body></html>
"""

PAGE_HTML = PAGE_HTML.replace("__STUB__", STUB_JS)


# ---------- environment helpers ----------

def _chromium_binary():
    """Real browser only — never a silent skip: a missing binary FAILS."""
    found = (shutil.which("chromium") or shutil.which("chromium-browser")
             or shutil.which("google-chrome") or shutil.which("chrome"))
    if found:
        return found
    if CHROMIUM_FALLBACK.exists():
        return str(CHROMIUM_FALLBACK)
    raise AssertionError(
        "Chromium unavailable: shutil.which found nothing and "
        f"{CHROMIUM_FALLBACK} does not exist"
    )


def _devtools_ready(port_file):
    """Port comes only from Chromium's DevToolsActivePort (never a guess)."""
    try:
        lines = port_file.read_text().splitlines()
    except OSError:
        return None
    if not lines or not lines[0].strip().isdigit():
        return None
    port = int(lines[0].strip())
    try:
        with urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1) as resp:
            if json.load(resp).get("webSocketDebuggerUrl"):
                return port
    except (OSError, ValueError):
        pass
    return None


def _wait_for_port(port_file, process, stderr_path):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(
                "Chromium exited before DevTools was ready; stderr:\n"
                + _tail(stderr_path)
            )
        ready = _devtools_ready(port_file)
        if ready is not None:
            return ready
        time.sleep(0.1)
    raise AssertionError(
        "Chromium DevTools port unavailable; stderr:\n" + _tail(stderr_path)
    )


def _tail(path, limit=2000):
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-limit:]
    except OSError as exc:
        return f"<no stderr file: {exc}>"


class _CDP:
    """One CDP Tab: replies matched by id, every other frame kept as an event
    (console errors must not be swallowed by the reply loop)."""

    def __init__(self, sock):
        self._sock = sock
        self._id = 0
        self.events = []

    def call(self, method, params=None):
        self._id += 1
        want = self._id
        self._sock.send(json.dumps({"id": want, "method": method,
                                    "params": params or {}}))
        while True:
            reply = json.loads(self._sock.recv(timeout=15))
            if reply.get("id") == want:
                assert "error" not in reply, reply
                return reply.get("result", {})
            self.events.append(reply)

    def js(self, expression, *, await_promise=False):
        result = self.call("Runtime.evaluate",
                           {"expression": expression, "returnByValue": True,
                            "awaitPromise": await_promise})
        details = result.get("exceptionDetails")
        if details:
            raise AssertionError(f"JS threw: {json.dumps(details)[:500]}")
        return result.get("result", {}).get("value")

    def wait_js(self, expression, timeout=20, *, await_promise=False):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.js(expression, await_promise=await_promise):
                return True
            time.sleep(0.05)
        raise AssertionError(f"timed out waiting for: {expression}")

    def press(self, key, code, vk, text=None):
        params = {"key": key, "code": code, "windowsVirtualKeyCode": vk,
                  "nativeVirtualKeyCode": vk}
        if text is not None:
            params["text"] = text
        self.call("Input.dispatchKeyEvent", dict(params, type="rawKeyDown"))
        self.call("Input.dispatchKeyEvent", dict(params, type="keyUp"))

    def errors_since(self, mark=0):
        out = []
        for ev in self.events[mark:]:
            method = ev.get("method")
            params = ev.get("params") or {}
            if method == "Runtime.exceptionThrown":
                out.append("exception: "
                           + json.dumps(params, ensure_ascii=False)[:400])
            elif (method == "Runtime.consoleAPICalled"
                  and params.get("type") == "error"):
                out.append("console.error: "
                           + json.dumps(params.get("args"),
                                        ensure_ascii=False)[:400])
            elif (method == "Log.entryAdded"
                  and (params.get("entry") or {}).get("level") == "error"):
                entry = params["entry"]
                out.append(f"log error: {entry.get('source')} "
                           f"{entry.get('text')} {entry.get('url') or ''}")
        return out


def _product_errors(errors):
    """Drop ONLY fixture-environment network noise, never product errors.

    The static fixture has no favicon and no backend WebSocket, so Chromium
    logs a 404 for each. Those are properties of the harness, not of #383.
    Every exception, console.error and other log error still fails the gate.
    """
    return [
        e for e in errors
        if "favicon.ico" not in e
        and not ("WebSocket connection to" in e and "404" in e)
    ]


def _make_handler(web_root, fs_root, *, entry_suffix=b""):
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(fs_root), **kwargs)

        def translate_path(self, path):
            clean = path.split("?", 1)[0].split("#", 1)[0]
            if clean.startswith("/static/"):
                # production mounts the web dir at /static/ (index.html links
                # /static/app.js) — serve the REAL working-tree bytes
                return str(web_root / clean[len("/static/"):].lstrip("/"))
            return str(fs_root / clean.lstrip("/"))

        def send_head(self):
            if entry_suffix and self.path == "/static/app.js":
                body = (web_root / "app.js").read_bytes() + entry_suffix
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return io.BytesIO(body)
            return super().send_head()

        def log_message(self, *args):
            pass

    return Handler


# ---------- page-level JS probes (behaviour, not implementation detail) ----------

STORAGE_TEXT_JS = """
(() => {
  const secs = [...document.querySelectorAll('.settings-shell section')];
  const sec = secs.find((s) => {
    const h = s.querySelector('h2');
    return h && h.textContent === 'Сохранение';
  });
  return sec ? sec.textContent : '';
})()
"""

FOCUS_PRESET_SECTION_JS = """
(() => {
  const radio = document.querySelector('input[name="settings-preset"]');
  const sec = radio && radio.closest('section');
  if (!sec) return false;
  sec.focus();
  return document.activeElement === sec;
})()
"""

FOCUS_MOTION_SECTION_JS = """
(() => {
  const box = document.querySelector('.settings-toggle input');
  const sec = box && box.closest('section');
  if (!sec) return false;
  sec.focus();
  return document.activeElement === sec;
})()
"""

FOCUS_SCALE_SECTION_JS = """
(() => {
  const range = document.getElementById('settings-ui-scale');
  const sec = range && range.closest('section');
  if (!sec) return false;
  sec.focus();
  return document.activeElement === sec;
})()
"""

FOCUS_LAST_GUIDE_JS = """
(() => {
  const btn = [...document.querySelectorAll('.settings-guide-row button')].pop();
  if (!btn) return false;
  btn.focus();
  return document.activeElement === btn;
})()
"""

# Deny every localStorage write from now on: the property resolved as
# window.localStorage.setItem starts throwing SecurityError (prototype
# override first, instance override as the fallback), verified live.
DENY_STORAGE_JS = """
(() => {
  const deny = function () {
    throw new DOMException('denied', 'SecurityError');
  };
  const probe = () => {
    try { window.localStorage.setItem('__m383_probe', '1'); return null; }
    catch (e) { return e && e.name; }
  };
  try {
    Object.defineProperty(window.Storage.prototype, 'setItem',
      {value: deny, configurable: true, writable: true});
  } catch (e) { /* fall through to the instance override */ }
  if (probe() !== 'SecurityError') {
    try {
      Object.defineProperty(window.localStorage, 'setItem',
        {value: deny, configurable: true, writable: true});
    } catch (e) { /* nothing else to try */ }
  }
  return probe();
})()
"""

RETURN_LINK_JS = """
(() => {
  const a = document.querySelector('.settings-return-link');
  if (!a) return null;
  const rect = a.getBoundingClientRect();
  const style = getComputedStyle(a);
  return {href: a.getAttribute('href'), text: a.textContent.trim(),
          width: rect.width, height: rect.height,
          minHeight: style.minHeight};
})()
"""

RETURN_FOCUS_JS = """
(() => {
  const a = document.querySelector('.settings-return-link');
  if (!a) return null;
  const style = getComputedStyle(a);
  return {focused: document.activeElement === a,
          focusVisible: a.matches(':focus-visible'),
          outlineStyle: style.outlineStyle,
          outlineWidth: style.outlineWidth};
})()
"""


# ---------- the acceptance run ----------

@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_settings_screen_in_chromium(tmp_path, width, height):
    chrome = _chromium_binary()

    webroot = tmp_path / "web"
    webroot.mkdir()
    (webroot / "index.html").write_text(PAGE_HTML, encoding="utf-8")

    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        _make_handler(
            WEB, webroot,
            entry_suffix=b"\nexport { S, gameUiContext };\nexport { ctxBackHash };\n",
        ),
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_address[1]}"

    profile = tmp_path / "chrome"
    stderr_path = tmp_path / "chrome.stderr.log"
    with stderr_path.open("wb") as stderr_file:
        process = subprocess.Popen(
            [
                chrome, "--headless=new", "--no-sandbox",
                "--disable-dev-shm-usage", "--disable-gpu",
                "--disable-background-networking", "--no-first-run",
                "--no-default-browser-check", "--remote-debugging-port=0",
                f"--user-data-dir={profile}", "about:blank",
            ],
            stdout=subprocess.DEVNULL, stderr=stderr_file,
        )
    try:
        port = _wait_for_port(profile / "DevToolsActivePort", process,
                              stderr_path)
        with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as resp:
            targets = json.load(resp)
        target = next(t for t in targets if t["type"] == "page")
        with connect(target["webSocketDebuggerUrl"], open_timeout=5) as sock:
            sess = _CDP(sock)
            sess.call("Runtime.enable")
            sess.call("Log.enable")
            sess.call("Emulation.setDeviceMetricsOverride", {
                "width": width, "height": height, "deviceScaleFactor": 1,
                "mobile": False,
            })
            mark_boot = len(sess.events)

            # ---- 1: renders, clean console, no horizontal overflow ----
            sess.call("Page.navigate", {"url": f"{origin}/#/settings"})
            sess.wait_js(
                "!!document.querySelector('.settings-shell')"
                " && !!document.querySelector('.settings-return-link')"
                # hero + the five content sections
                " && document.querySelectorAll('.settings-shell section').length === 6"
            )
            boot_errors = _product_errors(sess.errors_since(mark_boot))
            assert boot_errors == [], (width, boot_errors)

            overflow = sess.js(
                "({sw: document.documentElement.scrollWidth,"
                " cw: document.documentElement.clientWidth,"
                " bw: document.body.scrollWidth})")
            assert overflow["sw"] == overflow["cw"], (width, overflow)
            assert overflow["bw"] <= overflow["cw"], (width, overflow)

            storage_text = sess.js(STORAGE_TEXT_JS)
            assert WRITABLE_LINE in storage_text, storage_text
            assert SESSION_LINE not in storage_text, storage_text

            # ---- 5: no user-facing mode selector anywhere in the DOM ----
            assert sess.js("document.querySelectorAll('select').length") == 0
            body_text = sess.js("document.body.innerText") or ""
            for token in ("AUTONOMOUS", "GUIDED", "DIRECT"):
                assert token not in body_text, (width, token)
            assert sess.js(
                "[...document.querySelectorAll('option, [value]')].every("
                "(o) => !/AUTONOMOUS|GUIDED|DIRECT/.test("
                "String((o.value !== undefined ? o.value : '') + ' '"
                " + o.textContent)))"
            ) is True

            # ---- 2a: keyboard change — preset radio (writable storage) ----
            assert sess.js(FOCUS_PRESET_SECTION_JS) is True
            sess.press("Tab", "Tab", 9)
            assert sess.js("document.activeElement && "
                           "document.activeElement.name") == "settings-preset"
            before = sess.js("document.activeElement.value")
            expected_preset = PRESET_ORDER[
                (PRESET_ORDER.index(before) + 1) % len(PRESET_ORDER)]
            sess.press("ArrowDown", "ArrowDown", 40)
            sess.wait_js(
                "!!document.querySelector(\"input[name='settings-preset']"
                f"[value='{expected_preset}']\").checked")
            storage_text = sess.js(STORAGE_TEXT_JS)
            assert WRITABLE_LINE in storage_text, storage_text
            stored = sess.js("JSON.parse(localStorage.getItem('vl1.settings.v1'))")
            assert stored["preset"] == expected_preset, stored

            # ---- 2b: keyboard change — reduced-motion toggle ----
            assert sess.js(FOCUS_MOTION_SECTION_JS) is True
            sess.press("Tab", "Tab", 9)
            assert sess.js("document.activeElement && "
                           "document.activeElement.type") == "checkbox"
            sess.press(" ", "Space", 32)
            sess.wait_js("document.querySelector('.settings-toggle input').checked"
                         " === true")
            storage_text = sess.js(STORAGE_TEXT_JS)
            assert WRITABLE_LINE in storage_text, storage_text
            stored = sess.js("JSON.parse(localStorage.getItem('vl1.settings.v1'))")
            assert stored["reducedMotion"] is True, stored

            # ---- 2c: keyboard change — UI-scale slider ----
            assert sess.js(FOCUS_SCALE_SECTION_JS) is True
            sess.press("Tab", "Tab", 9)
            assert sess.js("document.activeElement && "
                           "document.activeElement.id") == "settings-ui-scale"
            sess.press("ArrowRight", "ArrowRight", 39)
            sess.wait_js(
                "document.getElementById('settings-ui-scale').value === '110'")
            assert sess.js(
                "document.querySelector('.settings-field')"
                ".textContent").find("Масштаб интерфейса: 110%") >= 0
            assert sess.js("document.documentElement.style.zoom") == "1.1"
            storage_text = sess.js(STORAGE_TEXT_JS)
            assert WRITABLE_LINE in storage_text, storage_text
            stored = sess.js("JSON.parse(localStorage.getItem('vl1.settings.v1'))")
            assert stored["uiScale"] == 110, stored

            # ---- 3: preferences survive a reload (writable storage) ----
            mark_reload = len(sess.events)
            sess.call("Page.reload")
            sess.wait_js(
                "!!document.querySelector('.settings-shell')"
                " && !!document.querySelector('.settings-return-link')")
            reload_errors = _product_errors(sess.errors_since(mark_reload))
            assert reload_errors == [], (width, reload_errors)
            assert sess.js(
                "!!document.querySelector(\"input[name='settings-preset']"
                f"[value='{expected_preset}']\").checked") is True
            assert sess.js(
                "document.querySelector('.settings-toggle input').checked"
            ) is True
            assert sess.js(
                "document.getElementById('settings-ui-scale').value") == "110"
            assert sess.js("document.documentElement.style.zoom") == "1.1"
            storage_text = sess.js(STORAGE_TEXT_JS)
            assert WRITABLE_LINE in storage_text, storage_text
            stored = sess.js("JSON.parse(localStorage.getItem('vl1.settings.v1'))")
            assert stored == {"preset": expected_preset, "reducedMotion": True,
                              "uiScale": 110}, stored

            # back to the default zoom so the geometry probes below are unzoomed
            assert sess.js(FOCUS_SCALE_SECTION_JS) is True
            sess.press("Tab", "Tab", 9)
            sess.press("ArrowLeft", "ArrowLeft", 37)
            sess.wait_js(
                "document.getElementById('settings-ui-scale').value === '100'")
            assert sess.js("document.documentElement.style.zoom") == ""

            # ---- 2d: DENIED localStorage write — truthful disclosure ----
            assert sess.js(DENY_STORAGE_JS) == "SecurityError"
            assert sess.js(FOCUS_MOTION_SECTION_JS) is True
            sess.press("Tab", "Tab", 9)
            assert sess.js("document.activeElement && "
                           "document.activeElement.type") == "checkbox"
            # mark the focused control — a whole-screen re-render (the bug
            # class #383 guards against) would replace it and blur focus
            assert sess.js(
                "window.__m383Focus = document.activeElement;"
                "window.__m383Focus.dataset.m383 = '1';"
                "document.activeElement.checked") is True
            sess.press(" ", "Space", 32)
            sess.wait_js(
                f"({STORAGE_TEXT_JS}).indexOf("
                f"{json.dumps(SESSION_LINE)}) >= 0")
            assert WRITABLE_LINE not in sess.js(STORAGE_TEXT_JS)
            focus_state = sess.js(
                "({same: document.activeElement === window.__m383Focus,"
                " connected: !!(window.__m383Focus"
                " && window.__m383Focus.isConnected),"
                " marked: !!(window.__m383Focus"
                " && window.__m383Focus.dataset"
                " && window.__m383Focus.dataset.m383 === '1'),"
                " isCheckbox: document.activeElement"
                " === window.__m383Focus"
                " && document.activeElement.type === 'checkbox',"
                " checked: document.activeElement.checked})")
            assert focus_state["same"] is True, focus_state
            assert focus_state["connected"] is True, focus_state
            assert focus_state["marked"] is True, focus_state
            assert focus_state["isCheckbox"] is True, focus_state
            # the preference change itself applied while focus stayed put
            assert focus_state["checked"] is False, focus_state

            # ---- 4 + 6: the return link — navigates only, 44px, focus ring ----
            link = sess.js(RETURN_LINK_JS)
            assert link is not None, "return link missing"
            assert link["text"] == "← Вернуться на карту", link
            back_hash = sess.js(
                "(async () => (await import('/static/app.js')).ctxBackHash())()",
                await_promise=True,
            )
            assert back_hash == "#/world", back_hash
            assert link["href"] == back_hash, link
            assert link["height"] >= 44, (width, link)
            assert link["width"] >= 44, (width, link)

            # real keyboard focus on the link (Tab moves it from the guide)
            assert sess.js(FOCUS_LAST_GUIDE_JS) is True
            sess.press("Tab", "Tab", 9)
            focus_ring = sess.js(RETURN_FOCUS_JS)
            assert focus_ring["focused"] is True, focus_ring
            assert focus_ring["focusVisible"] is True, focus_ring
            assert focus_ring["outlineStyle"] != "none", focus_ring
            assert focus_ring["outlineWidth"] not in ("0px", ""), focus_ring

            # navigation-only proof: LOD + POI are pre-set to sentinels, no
            # movement command may be issued by the control itself
            assert sess.js(
                "(async () => { const { S, gameUiContext } = await import('/static/app.js');"
                " S.mapLod = 'region'; gameUiContext.selectedPoiId = 7;"
                " window.__net = []; return true; })()", await_promise=True,
            ) is True
            sess.press("Enter", "Enter", 13)
            sess.wait_js(f"location.hash === {json.dumps(back_hash)}")
            after = sess.js(
                "(async () => { const { S, gameUiContext } = await import('/static/app.js');"
                " return {hash: location.hash, lod: S.mapLod,"
                " poi: gameUiContext.selectedPoiId,"
                " net: window.__net.slice()}; })()", await_promise=True,
            )
            assert after["hash"] == back_hash, after
            assert after["lod"] == "region", after
            assert after["poi"] == 7, after
            movement = [r for r in after["net"]
                        if r.startswith("POST /actions") or "/move" in r]
            assert movement == [], (width, movement)

            # Drain pending CDP events, then require ZERO errors of every
            # category across the whole run — not only uncaught exceptions.
            sess.js("1")
            all_errors = _product_errors(sess.errors_since(0))
            assert all_errors == [], (width, all_errors)
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        server.shutdown()
        server.server_close()
