"""#488 — two clean Chromium profiles against the prepared test world.

Normal link flow only: app URL -> «Войти» -> test IdP picker -> callback ->
creator -> world. Distinct heroes share one world; refresh, re-prepare and
re-login preserve hero ids / inventory / positions; Anna/Exila/crate stay
singletons; the entry activities panel and welcome skip/reopen work; entry
never creates offers. Screenshots (desktop+mobile) go to /tmp/opencode/
lifesim-488/.
"""

from __future__ import annotations

import sqlite3

from tests.m488 import _browser as B

PRESCRIPT = "window.open = function () { return null; };\n"


def _count(db_path, table):
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def _snapshot(page):
    me = B.fetch_json(page, "/auth/me")["body"]
    roster = B.fetch_json(page, f"/characters/by-user/{me['id']}")["body"]
    assert len(roster) == 1, roster
    cid = roster[0]["id"]
    detail = B.fetch_json(page, f"/characters/{cid}")["body"]
    inv = B.fetch_json(page, f"/characters/{cid}/inventory")["body"]
    items = inv.get("items") if isinstance(inv, dict) else inv
    return {
        "user_id": me["id"],
        "username": me["username"],
        "hero_id": cid,
        "hero_name": roster[0]["name"],
        "location_id": detail.get("location_id"),
        "items": items,
    }


WARM_ENTRY_BG = "rgb(245, 235, 217)"


def _login_and_create(page, app_url, identity, name, *, screenshots=False):
    B.navigate(page, app_url + "/", "!!document.querySelector('.landing-shell')")
    if screenshots:
        B.shot(page, "488-01-entry-desktop.png")
        B.resize_to(page, *B.MOBILE)
        # #488 r2: the landing CTA must sit inside the first mobile viewport.
        cta = page.js("""(() => {
          const r = document.querySelector('.landing-cta').getBoundingClientRect();
          return {top: r.top, bottom: r.bottom, vh: innerHeight, vw: innerWidth};
        })()""")
        assert cta["top"] >= 0 and cta["bottom"] <= cta["vh"], cta
        B.shot(page, "round2-01-mobile-cta.png")
        B.shot(page, "488-01-entry-mobile.png")
        B.resize_to(page, *B.DESKTOP)
    B.oidc_login(page, app_url, identity)
    page.wait_js("!!document.querySelector('.creator-shell')", timeout=20)
    # #488 r2: creator presets populate (not stuck on «Загрузка пресетов…»).
    page.wait_js(
        "document.querySelector('.creator-shell').innerText.includes('Пресеты загружены.')",
        timeout=10,
    )
    assert not page.js(
        "document.body.innerText.includes('Загрузка пресетов')")
    assert page.js("""(() => {
      return [...document.querySelectorAll('.creator-shell button')]
        .filter(b => ['Душа компании', 'Творец', 'Предприниматель',
                      'Любитель уюта', 'Исследователь', 'Романтик']
          .includes(b.innerText.trim())).length;
    })()""") >= 1
    # #488 r2: creator joins the --m3-entry-* shell (warm landing palette).
    creator_bg = page.js("getComputedStyle(document.body).backgroundColor")
    assert creator_bg == WARM_ENTRY_BG, creator_bg
    if screenshots:
        B.shot(page, "round2-02-creator-shell.png")
        B.shot(page, "488-02-creator-desktop.png")
        B.resize_to(page, *B.MOBILE)
        B.shot(page, "round2-02-creator-shell-mobile.png")
        B.shot(page, "488-02-creator-mobile.png")
        B.resize_to(page, *B.DESKTOP)
    B.type_into(page, 'input[placeholder="Имя Фамилия"]', name)
    B.click_button(page, "Появиться на острове")
    page.wait_js("!!document.querySelector('.world-shell')", timeout=25)
    page.wait_js("!!document.querySelector('.m3-entry-activities')", timeout=15)


def _login_existing(page, app_url, identity):
    B.navigate(page, app_url + "/", "!!document.querySelector('.landing-shell')")
    B.oidc_login(page, app_url, identity)
    page.wait_js("!!document.querySelector('.world-shell')", timeout=25)


def test_two_profiles_entry_panel_and_persistence(shared_serve_env, tmp_path):
    env = shared_serve_env
    assert env.summary["readiness"] is True
    assert env.summary["heroes"] == 0

    with B.launch_profile(tmp_path, "alice", width=1440, height=900,
                          prescript=PRESCRIPT) as alice:
        _login_and_create(alice, env.app_url, "alice", "Алиса Герой",
                          screenshots=True)
        # Entry activities panel: next event + station action + Exila line.
        next_text = alice.js(
            "document.querySelector('#entry-next-event')?.innerText || ''")
        assert "Дальше" in next_text, next_text
        assert alice.js(
            "!!document.querySelector('.m3-entry-activities .m3-entry-station')")
        assert alice.js(
            "!!document.querySelector('.m3-entry-activities .m3-entry-exila')")
        # Welcome card: skip dismisses; reopen brings it back.
        alice.wait_js("!!document.querySelector('.welcome-card')", timeout=10)
        assert alice.js(
            "!!document.querySelector('.welcome-card .welcome-skip')")
        # #488 r2: dialog buttons keep the 44px touch minimum.
        heights = alice.js("""(() => [...document.querySelectorAll(
          '.welcome-card .welcome-actions button, .welcome-card .welcome-done,'
          + ' .welcome-card .welcome-skip')]
          .map(b => b.getBoundingClientRect().height))()""")
        assert heights and all(h >= 44 for h in heights), heights
        B.click_button(alice, "Пропустить", "document.querySelector('.welcome-card')")
        alice.wait_js("!document.querySelector('.welcome-card')", timeout=10)
        B.click_button(alice, "Познакомиться с Эксилой",
                       "document.querySelector('.m3-entry-activities')")
        alice.wait_js("!!document.querySelector('.welcome-card')", timeout=10)
        # #488 r2: entry panel exposes the explicit station navigation action;
        # clicking it routes to the station place screen.
        assert alice.js(
            "document.querySelector('.m3-entry-station').innerText.trim()") == "К станции"
        B.click_button(alice, "К станции", "document.querySelector('.m3-entry-activities')")
        station_id = env.summary["locations"]["station"]
        alice.wait_js(
            f"location.hash === '#/location/{station_id}' &&"
            " !!document.querySelector('.place-shell')", timeout=15)
        assert "Станция" in alice.js(
            "document.querySelector('.place-context').innerText")
        B.click_button(alice, "← Остров", "document.querySelector('.place-topbar')")
        alice.wait_js("!!document.querySelector('.world-shell')", timeout=15)
        alice.wait_js("!!document.querySelector('.m3-entry-activities')", timeout=15)
        # Entry panel screenshot (desktop + mobile).
        B.shot(alice, "488-panel-desktop.png")
        B.resize_to(alice, *B.MOBILE)
        B.shot(alice, "488-panel-mobile.png")
        # #488 r2: the mobile return-summary clears the bottom nav pill and
        # its «К миру» link keeps the 44px touch minimum.
        clearance = alice.js("""(() => {
          const aside = document.createElement('aside');
          aside.id = 'return-summary-m488';
          aside.className = 'return-summary';
          aside.innerHTML = '<nav class="return-links"><a href="#/world">К миру</a></nav>';
          document.body.appendChild(aside);
          const card = aside.getBoundingClientRect();
          const pill = document.querySelector('.world-pill').getBoundingClientRect();
          const link = aside.querySelector('a').getBoundingClientRect();
          return {cardBottom: card.bottom, pillTop: pill.top,
                  linkHeight: link.height, vh: innerHeight};
        })()""")
        assert clearance["cardBottom"] <= clearance["pillTop"], clearance
        assert clearance["linkHeight"] >= 44, clearance
        B.shot(alice, "round2-panel-mobile-return.png")
        alice.js("document.getElementById('return-summary-m488').remove()")
        B.resize_to(alice, *B.DESKTOP)
        alice_facts = _snapshot(alice)
        assert alice_facts["username"] == "alice"

        with B.launch_profile(tmp_path, "bob", width=1440, height=900,
                              prescript=PRESCRIPT) as bob:
            _login_and_create(bob, env.app_url, "bob", "Боб Мореход")
            bob_facts = _snapshot(bob)
            assert bob_facts["username"] == "bob"
            assert bob_facts["hero_name"] == "Боб Мореход"
            assert alice_facts["hero_name"] == "Алиса Герой"
            # One world, two distinct heroes.
            world = B.fetch_json(bob, "/world")["body"]
            assert world["id"] == env.summary["world_id"]
            assert alice_facts["hero_id"] != bob_facts["hero_id"]

            # Entry never creates offers (GET-only reads; dialogue is the
            # only materialization point).
            offers = B.fetch_json(
                bob, f"/characters/{bob_facts['hero_id']}/offers")["body"]
            assert offers.get("offers") == [], offers
            assert _count(env.db_path, "npc_offers") == 0

            # Refresh preserves the hero, position and inventory.
            bob.call("Page.reload")
            bob.wait_js("!!document.querySelector('.world-shell')", timeout=25)
            bob.wait_js("!!document.querySelector('.m3-entry-activities')", timeout=15)
            refreshed = _snapshot(bob)
            assert refreshed["hero_id"] == bob_facts["hero_id"]
            assert refreshed["location_id"] == bob_facts["location_id"]
            assert refreshed["items"] == bob_facts["items"]

            # Re-login as the same identity keeps the same hero.
            bob.js(
                "fetch('/auth/logout', {method:'POST',"
                " headers:{'content-type':'application/json'}, body:'{}'})"
            )
            # Wait for the session cookie to be cleared by the logout call.
            bob.wait_js(
                "(async () => (await fetch('/auth/me')).status === 401)()",
                timeout=10, await_promise=True,
            )
            bob.call("Page.navigate", {"url": "about:blank"})
            _login_existing(bob, env.app_url, "bob")
            relogged = _snapshot(bob)
            assert relogged["hero_id"] == bob_facts["hero_id"]
            assert relogged["location_id"] == bob_facts["location_id"]
            assert relogged["items"] == bob_facts["items"]

            # Re-prepare: validate + ensure-only, never reset heroes/clock.
            clock_before = B.fetch_json(bob, "/world")["body"]["game_timestamp"]
            summary = env.prepare_repeat()
            assert summary["mode"] == "verified"
            assert summary["readiness"] is True
            assert summary["heroes"] == 2
            assert summary["game_ts"] == clock_before
            assert summary["anna"]["present"] is True
            assert summary["crate_count"] == 1
            assert summary["exila_state"] in (
                "pier_greeting", "roaming", "resting_home", "boat_away")
            after = _snapshot(bob)
            assert after["hero_id"] == bob_facts["hero_id"]
            assert after["location_id"] == bob_facts["location_id"]
            assert after["items"] == bob_facts["items"]

    # Singletons after the whole flow (Anna / Exila / offer crate).
    conn = sqlite3.connect(str(env.db_path))
    try:
        anna = conn.execute(
            "SELECT COUNT(*) FROM characters WHERE id LIKE 'npc_anna_%'"
        ).fetchone()[0]
        exila = conn.execute(
            "SELECT COUNT(*) FROM world_creatures WHERE kind='exila'"
        ).fetchone()[0]
        crates = conn.execute(
            "SELECT COUNT(*) FROM world_objects WHERE object_type='crate'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert anna == 1
    assert exila == 1
    assert crates == 1
