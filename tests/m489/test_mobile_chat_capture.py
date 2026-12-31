"""R4 (#502) round2 — mobile chat capture proof (DOM geometry, real Chromium).

Review question: the round1 mobile captures showed the chat composer hidden and
no bottom nav, and the return-summary card over inventory/map content. This
browser test proves/disproves a real overlap defect over the REAL production
static bytes (m500 chromium fixture + m499 API fixtures):

- the return-summary card is a dismissible fixed overlay (z-index 8, below
  the nav pill at 9): its «×» (44px) and «К миру» controls are in the viewport
  and reachable;
- on the world screen the card clears the two-row mobile nav pill (#488 r2:
  summary bottom <= pill top) and the 9-link pill is present;
- on chat the card paints over the composer until dismissed (by design:
  overlay z8 > chat-shell z3) — after dismissal the composer input + send
  button are top-most (elementFromPoint), inside the viewport, and the chat
  bar bottom <= viewport;
- chat has no bottom nav pill by pre-existing #313 design (contextual topbar
  with the back affordance + «Разделы» nav disclosure); the pill is the
  world/inventory surface (both present, 9 links);
- a post-dismissal screenshot is captured (PNG magic + size proof).

No production change is implied: style.css and the chat/nav/summary builders
are untouched by R4 (git diff: only app.js transport/session + module).
"""
import base64
import json
from pathlib import Path

from tests.m499.test_chromium import _browser_api
from tests.m500.test_modules import chromium

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "backend/app/web"
REPLIES = _browser_api()


def _install_stub(page):
    src = (
        f"const fixtureReplies = {json.dumps(REPLIES)};\n"
        "const realFetch = window.fetch.bind(window);\n"
        "window.fetch = async (input, init) => {\n"
        "  const url = new URL(typeof input === 'string' ? input : input.url, location.href);\n"
        "  if (url.pathname.startsWith('/static/')) return realFetch(input, init);\n"
        "  const method = ((init && init.method) || (input && input.method)"
        " || 'GET').toUpperCase();\n"
        "  const key = method + ' ' + url.pathname + url.search;\n"
        "  const reply = fixtureReplies[key];\n"
        "  if (!reply) return new Response('{}', {status: 404,"
        " headers: {'Content-Type': 'application/json'}});\n"
        "  return new Response(JSON.stringify(reply.body),"
        " {status: reply.status, headers: {'Content-Type': 'application/json'}});\n"
        "};\n"
    )
    page.call("Page.addScriptToEvaluateOnNewDocument", {"source": src})


MEASURE = r"""(() => {
  const rect = (sel) => {
    const n = document.querySelector(sel);
    if (!n) return null;
    const r = n.getBoundingClientRect();
    const cs = getComputedStyle(n);
    return {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width),
            h: Math.round(r.height), top: Math.round(r.top), bottom: Math.round(r.bottom),
            right: Math.round(r.right), display: cs.display, visibility: cs.visibility,
            position: cs.position, zIndex: cs.zIndex, hidden: n.hidden};
  };
  const visible = (sel) => {
    const r = rect(sel);
    return !!r && r.display !== 'none' && r.visibility !== 'hidden' && r.w > 0 && r.h > 0;
  };
  const vw = innerWidth, vh = innerHeight;
  const input = rect('#chat-msg-input');
  const send = rect('#chat-send');
  const center = r => r ? [r.x + r.w / 2, r.y + r.h / 2] : null;
  const hitAt = point => point ? document.elementFromPoint(...point) : null;
  const hit = (n) => {
    if (!n) return null;
    return {tag: n.tagName, id: n.id, cls: (n.className || '').toString().slice(0, 60)};
  };
  const inputCenter = center(input);
  const inputHit = hitAt(inputCenter);
  const summary = document.querySelector('#return-summary');
  const bounds = summary?.getBoundingClientRect();
  return {
    vw, vh, hash: location.hash,
    summary: rect('#return-summary'),
    summaryCoversInput: !!inputCenter && input.w > 0 && input.h > 0
      && !!summary?.checkVisibility({opacityProperty: true, visibilityProperty: true})
      && inputCenter[0] >= bounds.left && inputCenter[0] < bounds.right
      && inputCenter[1] >= bounds.top && inputCenter[1] < bounds.bottom,
    summaryHitsInput: !!inputHit && !!summary?.contains(inputHit),
    worldPill: rect('.world-pill'),
    worldPillVisible: visible('.world-pill'),
    worldPillLinks: document.querySelectorAll('.world-pill a').length,
    chatShell: rect('.chat-shell'),
    chatBar: rect('.chat-bar'),
    input, send,
    inputVisible: visible('#chat-msg-input'),
    sendVisible: visible('#chat-send'),
    inputInViewport: !!input && input.h > 0 && input.top >= 0 && input.bottom <= vh
      && input.x >= 0 && input.right <= vw,
    sendInViewport: !!send && send.h > 0 && send.top >= 0 && send.bottom <= vh
      && send.x >= 0 && send.right <= vw,
    hitInput: hit(inputHit),
    hitSend: hit(hitAt(center(send))),
    closeBtn: rect('.return-close'),
    kmiru: (() => {
      const a = [...document.querySelectorAll('#return-summary a')]
        .find(x => x.textContent === 'К миру');
      if (!a) return null;
      const r = a.getBoundingClientRect();
      return {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width),
              h: Math.round(r.height), bottom: Math.round(r.bottom),
              href: a.getAttribute('href')};
    })(),
  };
})()"""


def _wait(page, ms=400):
    page.js(f"new Promise(r => setTimeout(r, {ms}))", await_promise=True)


def test_mobile_chat_composer_reachable_and_summary_is_dismissible(tmp_path):
    with chromium(WEB, tmp_path / "profile") as (page, origin):
        page.call("Emulation.setDeviceMetricsOverride", {
            "width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True})
        _install_stub(page)
        page.call("Page.navigate", {"url": origin + "/#/world"})
        page.wait_js(
            "document.readyState === 'complete' && !!document.querySelector('.world-shell')",
            timeout=20)
        page.wait_js("!!document.querySelector('#return-summary')?.checkVisibility()")

        # ---- world: the return-summary overlay clears the two-row nav pill ----
        world = page.js(MEASURE)
        assert world["summary"] is not None, "return-summary fixture should mount the card"
        assert world["worldPillVisible"] is True, world
        assert world["worldPillLinks"] == 9, world
        assert world["summary"]["bottom"] <= world["worldPill"]["top"], (
            "the #488 r2 clearance must hold: summary bottom <= nav pill top", world)
        # dismissible: «×» and «К миру» are in the viewport with the 44px touch min
        assert world["closeBtn"] is not None, world
        assert world["closeBtn"]["w"] >= 44 and world["closeBtn"]["h"] >= 44, world
        assert world["kmiru"] is not None and world["kmiru"]["h"] >= 44, world
        assert world["kmiru"]["href"] == "#/world"

        # ---- chat with the summary still present ----
        page.js("location.hash = '#/chat'")
        # Wait on geometry, not the hit result: a stacking regression must
        # fail the assertion even when the visible card overlaps the composer.
        page.wait_js(f"({MEASURE}).summaryCoversInput", timeout=12)
        chat_sum = page.js(MEASURE)
        assert chat_sum["summary"] is not None, "summary persists across screens until dismissed"
        # composer is laid out; the dismissible overlay is on top while open
        assert chat_sum["input"] is not None and chat_sum["send"] is not None, chat_sum
        assert chat_sum["input"]["h"] > 0 and chat_sum["send"]["h"] > 0, chat_sum
        assert chat_sum["summaryCoversInput"], chat_sum
        assert chat_sum["summaryHitsInput"], (
            "with the overlay open the card is top-most at the composer center", chat_sum)
        # the card's close control is reachable from the chat screen
        assert chat_sum["closeBtn"]["top"] >= 0, chat_sum
        assert chat_sum["closeBtn"]["bottom"] <= chat_sum["vh"], chat_sum
        # chat has NO bottom nav pill by pre-existing #313 design (contextual
        # topbar with back + «Разделы» instead) — not R4, not summary-induced.
        assert chat_sum["worldPill"] is None, chat_sum

        # ---- dismiss via the × close button ----
        closed = page.js(
            "(() => { const b = document.querySelector('#return-summary .return-close');"
            " if (!b) return false; b.click(); return true; })()")
        assert closed is True
        _wait(page, 400)
        chat = page.js(MEASURE)
        assert chat["summary"] is None, "× must dismiss the summary card"
        # composer is now fully visible and top-most (reachable to type/send)
        assert chat["inputVisible"] is True and chat["sendVisible"] is True, chat
        assert chat["inputInViewport"] is True and chat["sendInViewport"] is True, chat
        assert chat["hitInput"] == {"tag": "INPUT", "id": "chat-msg-input", "cls": ""}, chat
        assert chat["hitSend"] == {"tag": "BUTTON", "id": "chat-send", "cls": "primary"}, chat
        assert chat["chatBar"]["bottom"] <= chat["vh"], chat
        # height budget: composer + bar sit inside the chat shell above the edge
        assert chat["input"]["bottom"] <= chat["chatShell"]["bottom"] + 1, chat
        # navigation on chat = contextual topbar (back + «Разделы» nav links)
        nav = page.js("""(() => {
          const tabs = document.querySelectorAll('.ctx-topbar .tabs button');
          return {
            topbar: !!document.querySelector('.ctx-topbar'),
            back: !!document.querySelector('.ctx-topbar > a'),
            sections: !!document.querySelector('.ctx-topbar summary'),
            tabLinks: tabs.length,
            sectionsOpenable: (() => {
              const d = document.querySelector('.ctx-topbar details');
              if (!d) return false;
              d.open = true;
              return d.open === true;
            })(),
          };
        })()""")
        assert nav["topbar"] is True and nav["back"] is True, nav
        assert nav["sections"] is True and nav["sectionsOpenable"] is True, nav
        assert nav["tabLinks"] == 9, nav  # Мир..Образ nav entries inside «Разделы»
        # screenshot after dismissal: PNG proof
        png = base64.b64decode(
            page.call("Page.captureScreenshot", {"format": "png"})["data"])
        assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 5000
        (tmp_path / "mobile-chat-dismissed.png").write_bytes(png)

        # ---- inventory: pill present, summary stays dismissed, no overlay ----
        page.js("location.hash = '#/inventory'")
        page.wait_js("!!document.querySelector('.inventory-game-shell')", timeout=12)
        _wait(page, 600)
        inv = page.js(MEASURE)
        assert inv["summary"] is None, inv
        assert inv["worldPillVisible"] is True and inv["worldPillLinks"] == 9, inv
        assert inv["worldPill"]["top"] > 0 and inv["worldPill"]["bottom"] <= inv["vh"], inv
        assert page.errors_since() == [], page.errors_since()
