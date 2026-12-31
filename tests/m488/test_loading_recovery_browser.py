"""#488 — entry loading states + create recovery in real Chromium.

Served by the prepared test world; only the browser's fetch boundary is
wrapped for the specific delay/failure under test (the real server, real
SQLite and the real OIDC links stay in play).
"""

from __future__ import annotations

import sqlite3

from tests.m488 import _browser as B

BASE_RULES = """
window.open = function () { return null; };
window.__netLog = [];
window.__testMode = window.__testMode || {};
const __origFetch = window.fetch.bind(window);
window.fetch = async function (input, init) {
  const url = typeof input === "string" ? input : input.url;
  const u = new URL(url, location.href);
  const method = ((init && init.method) || (input && input.method) || "GET").toUpperCase();
  const path = u.pathname;
  if (u.origin === location.origin) window.__netLog.push(method + " " + path);
  __RULES__
  return __origFetch(input, init);
};
"""


def _prescript(rules):
    return BASE_RULES.replace("__RULES__", rules)


def _click_login_link(page, identity="alice"):
    page.wait_js("!!document.querySelector('.landing-cta')", timeout=15)
    page.js("document.querySelector('.landing-cta').click()")
    page.wait_js(
        f"!!document.querySelector('a.idp-identity[href*=\"identity={identity}\"]')",
        timeout=15,
    )
    page.js(
        f"document.querySelector('a.idp-identity[href*=\"identity={identity}\"]').click()"
    )


def _hero_count(db_path):
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM characters WHERE user_id IS NOT NULL"
        ).fetchone()[0]
    finally:
        conn.close()


def test_hanging_roster_shows_loading_slow_failed_then_retry(
        serve_env, tmp_path):
    env = serve_env
    rules = """
    if (path.startsWith('/characters/by-user/') && !window.__rosterReleased) {
      return new Promise(function () {});  // hanging roster read
    }
    """
    with B.launch_profile(tmp_path, "hang", prescript=_prescript(rules)) as page:
        B.navigate(page, env.app_url + "/", "!!document.querySelector('.landing-shell')")
        _click_login_link(page, "alice")
        page.wait_js("!!document.querySelector('.m3-entry-loading')", timeout=20)
        # #488 r2: loading uses the warm --m3-entry-* shell (like entry 01)
        # and carries a visible progress indicator.
        assert page.js(
            "getComputedStyle(document.querySelector('.m3-entry-shell'))"
            ".backgroundColor") == "rgb(245, 235, 217)"
        assert page.js("!!document.querySelector('.m3-entry-spinner')")
        # Slow feedback appears after ~3s (bounded entry state, not a dead page).
        page.wait_js("!!document.querySelector('.m3-entry-slow')", timeout=8)
        assert "Долго ждём" in page.js(
            "document.querySelector('.m3-entry-slow').innerText")
        B.shot(page, "round2-52-loading.png")
        B.shot(page, "488-52-loading-desktop.png")
        B.resize_to(page, *B.MOBILE)
        B.shot(page, "round2-52-loading-mobile.png")
        B.shot(page, "488-52-loading-mobile.png")
        B.resize_to(page, *B.DESKTOP)
        # Bounded at ~15s: failed + explicit retry, never a silent dead screen.
        page.wait_js("!!document.querySelector('.m3-entry-failed')", timeout=25)
        assert page.js(
            "!!document.querySelector('.m3-entry-failed .m3-entry-retry')")
        assert "Повторить" in page.js(
            "document.querySelector('.m3-entry-retry').innerText")
        # Release the roster and retry: the real empty roster opens the creator.
        page.js("window.__rosterReleased = true")
        B.click_button(page, "Повторить")
        page.wait_js("!!document.querySelector('.creator-shell')", timeout=15)
        assert page.js("location.hash") == "#/create"


def test_empty_catalog_rejected_and_slow_world_then_retry(serve_env, tmp_path):
    env = serve_env
    rules = """
    if (path === '/world' && !window.__testMode.worldDelayDone) {
      window.__testMode.worldDelayDone = true;
      await new Promise(function (resolve) { setTimeout(resolve, 4000); });
    }
    if (path === '/locations' && !window.__testMode.catalogDone) {
      window.__testMode.catalogDone = true;  // empty catalog once
      return new Response('[]', {status: 200,
        headers: {'content-type': 'application/json'}});
    }
    """
    with B.launch_profile(tmp_path, "catalog", prescript=_prescript(rules)) as page:
        B.navigate(page, env.app_url + "/", "!!document.querySelector('.landing-shell')")
        page.js("document.querySelector('.landing-cta').click()")
        page.wait_js(
            "!!document.querySelector('a.idp-identity[href*=\"identity=alice\"]')",
            timeout=15,
        )
        page.js(
            "document.querySelector('a.idp-identity[href*=\"identity=alice\"]').click()")
        page.wait_js("!!document.querySelector('.creator-shell')", timeout=25)
        B.type_into(page, 'input[placeholder="Имя Фамилия"]', "Каталог Тест")
        B.click_button(page, "Появиться на острове")
        # World read is delayed 4s: snow hint appears after ~3s.
        page.wait_js("!!document.querySelector('.m3-entry-slow')", timeout=15)
        assert "Долго ждём ответа мира" in page.js(
            "document.querySelector('.m3-entry-slow').innerText")
        assert page.js(
            "!!document.querySelector('.m3-entry-slow .m3-entry-spinner')")
        # Empty catalog is rejected BEFORE mounting a map: failed + retry.
        page.wait_js(
            "!!document.querySelector('#app button') && "
            "[...document.querySelectorAll('#app button')]"
            ".some(b => b.innerText.trim() === 'Повторить')",
            timeout=15,
        )
        assert not page.js("!!document.querySelector('.world-shell')")
        assert not page.js("!!document.querySelector('#living-map-host')")
        B.click_button(page, "Повторить")
        page.wait_js("!!document.querySelector('.world-shell')", timeout=25)
        page.wait_js("!!document.querySelector('#living-map-host')", timeout=15)
        # Entry panel is mounted on the ready world.
        page.wait_js("!!document.querySelector('.m3-entry-activities')", timeout=10)


def test_create_recovery_before_and_after_commit_plus_busy_name_and_double_click(
        serve_env, tmp_path):
    env = serve_env
    rules = """
    if (method === 'POST' && path === '/characters') {
      if (window.__testMode.mode === 'abort_before'
          && !window.__testMode.abortedBefore) {
        window.__testMode.abortedBefore = true;
        throw new TypeError('network down before delivery');
      }
      if (window.__testMode.mode === 'abort_after') {
        const res = await __origFetch(input, init);  // commit really happens
        window.__testMode.abortedAfter = true;
        throw new TypeError('network down after commit');
      }
    }
    """
    with B.launch_profile(tmp_path, "recover", prescript=_prescript(rules)) as page:
        B.navigate(page, env.app_url + "/", "!!document.querySelector('.landing-shell')")
        _click_login_link(page, "alice")
        page.wait_js("!!document.querySelector('.creator-shell')", timeout=25)
        B.type_into(page, 'input[placeholder="Имя Фамилия"]', "Возврат Герой")

        # 1) abort-before-delivery + empty roster -> explicit retry, draft kept.
        page.js("window.__testMode.mode = 'abort_before'")
        B.click_button(page, "Появиться на острове")
        page.wait_js(
            "document.querySelector('.creator-confirm')?.innerText"
            ".includes('Герой не создан')",
            timeout=10,
        )
        assert "Черновик сохранён" in page.js(
            "document.querySelector('.creator-confirm').innerText")
        assert page.js(
            "document.querySelector('input[placeholder=\"Имя Фамилия\"]').value"
        ) == "Возврат Герой"
        assert page.js(
            "[...document.querySelectorAll('.creator-confirm button')]"
            ".find(b => b.innerText.trim() === 'Появиться на острове').disabled"
        ) is False
        assert _hero_count(env.db_path) == 0
        assert page.js("location.hash") == "#/create"

        # 2) abort-after-commit -> reconcile finds the hero (GET-only) -> world.
        page.js("window.__testMode.mode = 'abort_after'")
        B.click_button(page, "Появиться на острове")
        page.wait_js("!!document.querySelector('.world-shell')", timeout=20)
        page.wait_js("!!document.querySelector('.m3-entry-activities')", timeout=15)
        assert _hero_count(env.db_path) == 1
        # Never auto-repeated the POST: one delivered + one aborted attempt.
        posts = page.js(
            "window.__netLog.filter(entry => entry === 'POST /characters').length"
        )
        # The page navigated only in place (finishCreated -> gotoWorld).
        assert posts == 2, posts

    # 3) Second identity: busy name refusal keeps the draft, then double-click
    # submits exactly one POST.
    with B.launch_profile(tmp_path, "busy", prescript=_prescript("")) as page:
        B.navigate(page, env.app_url + "/", "!!document.querySelector('.landing-shell')")
        _click_login_link(page, "bob")
        page.wait_js("!!document.querySelector('.creator-shell')", timeout=25)
        B.type_into(page, 'input[placeholder="Имя Фамилия"]', "Возврат Герой")
        B.click_button(page, "Появиться на острове")
        page.wait_js(
            "document.querySelector('.creator-confirm')?.innerText"
            ".includes('Это имя уже занято')",
            timeout=10,
        )
        assert "Проверяем, создан ли герой" not in page.js(
            "document.querySelector('.creator-confirm').innerText")
        assert page.js(
            "document.querySelector('input[placeholder=\"Имя Фамилия\"]').value"
        ) == "Возврат Герой"
        assert page.js(
            "[...document.querySelectorAll('.creator-confirm button')]"
            ".find(b => b.innerText.trim() === 'Появиться на острове').disabled"
        ) is False
        # Correct the name and double-click the confirm button.
        B.type_into(page, 'input[placeholder="Имя Фамилия"]', "Боб Мореход")
        page.js("""(() => {
          const btn = [...document.querySelectorAll('.creator-confirm button')]
            .find(b => b.innerText.trim() === 'Появиться на острове');
          btn.click(); btn.click();
        })()""")
        page.wait_js("!!document.querySelector('.world-shell')", timeout=25)
        assert _hero_count(env.db_path) == 2
        posts = page.js(
            "window.__netLog.filter(entry => entry === 'POST /characters').length"
        )
        assert posts == 2, posts  # one busy-name refusal + one created hero
