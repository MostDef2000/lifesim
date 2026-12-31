"""#175 — Loading / Errors / Offline states (design #80, panel 12) + #/external route fix.

The issue body is the spec of record (gh issue view 175; design of record:
gh issue view 80, panel 12). Bounded frontend scope A–F, FINAL.

Byte-pins over backend/app/web/app.js + backend/app/web/style.css, in the
m157/m158/m170 house style (exact literal counts — update deliberately,
never weaken):

- A. #/external route: registered in the router registry exactly once —
  cold-load/re-route no longer falls back to viewWorld (hash rewrite +
  render race, feed stopped for the whole visit). Its catch joins the #93
  loadRetryNode pattern (site #7) instead of the dead «Загрузка…» with a
  toast-only catch.
- B. Connection banner: the liveness oracle is CONSECUTIVE pollEvents
  failures (>= 2 → S.connLost + persistent top banner); any full refresh
  success clears the streak and, if the banner was up, drops it and toasts
  «Связь восстановлена» once. The banner node is created lazily by
  ensureConnBanner() and appended to document.body exactly once (index.html
  must not grow a second static node — #toast stays the only one). WS close
  is routine on navigation (stopFeed detaches + closes) and must NEVER drive
  the banner — negative-pinned by slicing the ws.onclose body and asserting
  the banner state is absent from it.
- C. viewAdmin: toast-only catch replaced by loadRetryNode (site #8) —
  no dead «Загрузка…» after a failed /admin/overview fetch.
- D. Input preservation: S.chatDraft — the chat composer seeds its value
  from S.chatDraft, keeps it in sync on every keystroke, and clears it only
  on the true success path (the mid-flight NPC-switch guard must NOT clear
  it — a stale closure would clobber the freshly rendered composer's
  draft). Scene-act draft is additionally captured oninput (the post-submit
  pattern alone loses text to a re-inspect while typing). Travel keeps its
  by-construction survival (no draft state — out of scope).
- E. Portrait 404: non-503 failures show the honest non-error note
  «Портрет ещё не готов»; 503 sets its S.visualDisabled negative cache AND
  a visible «Портрет-сервис недоступен» status (the #59 follow-up #2 quirk
  — status used to stay empty); the m132-pinned keep-button comment stays
  byte-exact. The fix has two halves: the FIRST 503 (catch branch) sets the
  negative cache + the visible status; LATER mounts (cached path — the
  visualDisabled guard's else) skip the fetch entirely and must show the
  SAME status via the else branch instead of leaving it empty.
- F. CSS: append-only .conn-banner at the file tail (warm-warn family on
  the dark panel bg, fixed top-center, .hidden toggle like .toast);
  --w-line token count stays == 4 (no new token mirror).
"""

import os
import re

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
APP_JS = os.path.join(ROOT, "backend/app/web/app.js")
APP_CSS = os.path.join(ROOT, "backend/app/web/style.css")
# R4 (#502): the live-event transport moved to the session module.
SESSION_JS = os.path.join(ROOT, "backend/app/web/session-controller.js")

BANNER_TEXT = "Нет связи с островом — переподключение…"
RECOVERY_TEXT = "Связь восстановлена"
PORTRAIT_404_TEXT = "Портрет ещё не готов"
PORTRAIT_503_TEXT = "Портрет-сервис недоступен"


def _read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


# ---------- A + C: route fix + retry affordance on both load screens ----------

def test_external_route_registered():
    js = _read(APP_JS)
    # The route exists exactly once: cold-load and re-route of #/external
    # resolve the real view instead of silently falling back to viewWorld.
    assert js.count('"#/external": viewExternal') == 1
    assert js.count("async function viewExternal()") == 1
    # The view still pins its own hash on entry (unchanged behaviour).
    assert js.count('location.hash = "#/external";') == 1


def test_load_retry_sites_outside_inventory_and_appearance():
    js = _read(APP_JS)
    # #499 drives both pilot screens through loading, failure and retry.
    # Keep the existing census for every other screen (15 original sites minus 2).
    js = re.sub(
        r"^async function view(?:Inventory|Appearance)\(\) \{\n.*?^\}\n",
        "",
        js,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert js.count("loadRetryNode(loading, () => view") == 13
    assert js.count("loadRetryNode(loading, () => viewExternal());") == 1
    assert js.count("loadRetryNode(loading, () => viewAdmin());") == 1
    assert js.count('const loading = el("div", { class: "muted" }, "Загрузка…");') == 13


# ---------- B: connection banner (poll failures are the liveness oracle) ----------

def test_connection_banner_state_pins():
    js = _read(APP_JS)
    mod = _read(SESSION_JS)
    # State rides on S: init field stays in app.js; the transition sites moved
    # to session-controller.js with the transport (#502). Identical counts.
    # S init: one line, after visualDisabled (m132 substring intact).
    assert js.count("connLost: false, pollFails: 0,") == 1
    assert mod.count("S.connLost = true;") == 1   # armed on the 2nd consecutive failure
    # #311: +1 — the feed controller's destructive teardown resets the
    # liveness state too (a torn-down session starts clean: no banner, no
    # failure streak carried into the next session).
    # cleared on the first full-refresh success + teardown
    assert mod.count("S.connLost = false;") == 2
    assert mod.count("S.pollFails += 1;") == 1    # failure streak in the poll catch
    # #311: +1 — same teardown liveness reset as S.connLost above.
    assert mod.count("S.pollFails = 0;") == 2     # streak reset on success + teardown
    # The banner arms on the SECOND consecutive failure (one blip stays quiet).
    assert mod.count("S.pollFails >= 2") == 1
    # The old silent-catch byte literal is gone on purpose (m162 pins the
    # new shape); the finally chain still releases the in-flight guard.
    # #502 D4: the poll finally releases only while its registered flight is
    # still current (teardown forces the same release).
    assert mod.count(
        "} catch (e) { /* silent */ } finally { S.pollBusy = false; }") == 0
    assert mod.count(
        "  } finally {\n"
        "    if (worldFeedPollFlight === flight) {\n"
        "      worldFeedPollFlight = null;\n"
        "      worldFeedReleasePollBusy();\n"
        "    }\n"
        "  }") == 1


def test_connection_banner_node_pins():
    js = _read(APP_JS)
    # One lazy renderer + one hider, both keyed on the single node id.
    assert js.count("function ensureConnBanner()") == 1
    assert js.count("function hideConnBanner()") == 1
    assert js.count("document.getElementById(\"conn-banner\")") == 2
    # role="status" so screen readers announce the state change; created via
    # el() (textContent-only — no innerHTML anywhere, see hygiene test).
    assert js.count("id: \"conn-banner\", class: \"conn-banner\", role: \"status\"") == 1
    # The fixed wording, exactly once.
    assert js.count(BANNER_TEXT) == 1
    # Recovery feedback is a one-shot toast (house toast mechanics), not a
    # second persistent surface.
    assert js.count(RECOVERY_TEXT) == 1
    # #311: +1 — the feed controller's teardown hides the banner as part of
    # its liveness reset (a torn-down session must not leave the banner up).
    assert js.count("hideConnBanner();") == 2
    assert js.count("ensureConnBanner();") == 1


def test_ws_close_never_drives_the_banner():
    """Negative pin (B): WS close is routine — every navigation detaches and
    closes the old socket, so reconnect churn must not flicker a «Нет связи»
    banner. The liveness oracle is pollEvents failures ONLY: the onclose
    body must not touch the banner state at all (checked by block slice, so
    a future edit inside onclose cannot silently couple it)."""
    js = _read(SESSION_JS)  # R4 (#502): connectWs/onclose moved to the module
    assert js.count("ws.onclose = () => {") == 1
    start = js.index("ws.onclose = () => {")
    end = js.index("\n  };", start)
    onclose_body = js[start:end]
    assert "connLost" not in onclose_body
    assert "ConnBanner" not in onclose_body
    assert "pollFails" not in onclose_body


# ---------- D: typed input survives re-renders ----------

def test_chat_draft_survival_pins():
    js = _read(APP_JS)
    # The draft state exists exactly once in the S initializer.
    # #177 appended bootCursor as the LAST property after chatDraft — the
    # init tail moved; literal updated to the new truthful bytes.
    assert js.count("chatDraft: \"\",\n  bootCursor: Infinity };") == 1
    # Seeded on every composer render (NPC switch / re-render keeps text).
    assert js.count("input.value = S.chatDraft || \"\";") == 1
    # Kept in sync on every keystroke (el()-created node, addEventListener —
    # the m156-pinned el("input", …) literal itself stays untouched).
    assert js.count(
        "input.addEventListener(\"input\", () => { S.chatDraft = input.value; });") == 1
    # Cleared ONLY on the true success path — the mid-flight NPC-switch
    # guard intentionally does NOT clear it (a stale closure would clobber
    # the freshly re-rendered composer's draft).
    # #302: resetGameUiContext() adds a session-teardown clear — drafts must not
    # leak across logout/relogin; the send-success clear (#175) remains the only in-session site.
    assert js.count("S.chatDraft = \"\";") == 2
    # m156 gold literals untouched (mirrored guard; m156 pins them too):
    # exactly two post-POST clears.
    # #305: the failed-send catch no longer rewrites the composer — the
    # draft never left the input, and text typed during the flight must
    # survive (m305 test_17); the restore line was a pre-#305 mechanism for
    # a flow that cleared the input before the ack.
    assert js.count("input.value = \"\";") == 2
    assert js.count("input.value = draft;") == 0
    # #256: a suggestion-chip click also syncs the draft — the chip fills the
    # input programmatically (no input event fires), so without this the chip
    # text would be lost on the next composer re-render.
    assert js.count("S.chatDraft = s;") == 1


def test_scene_act_draft_oninput_pins():
    js = _read(APP_JS)
    # The draft is captured on every keystroke, not only on submit — a
    # re-inspect while typing no longer destroys the text.
    assert js.count("oninput: (ev) => { S.sceneActDraft = ev.target.value; }") == 1
    # The seeded value read stays single-site.
    assert js.count("value: S.sceneActDraft || \"\"") == 1
    # The #175 edit left the post-submit pattern intact (m158 pins these).
    assert js.count("S.sceneActDraft = text;") == 2   # 200 ok:false AND catch
    # #304: +1 — resetGameUiContext also clears the draft on session teardown
    # (a new session never inherits the previous identity's typed text).
    assert js.count("S.sceneActDraft = null;") == 2


# ---------- E: portrait 404 honest note ----------

def test_portrait_404_honest_note_pins():
    js = _read(APP_JS)
    # Non-503 failures (404 no-canonical-yet, transient network) now say so
    # instead of failing silently; the keep-button comment stays byte-exact
    # (m132 NO_PORTRAIT_COMMENT) and the 503 → S.visualDisabled negative
    # cache is unchanged.
    assert js.count(PORTRAIT_404_TEXT) == 1
    assert js.count(f"else status.textContent = \"{PORTRAIT_404_TEXT}\";") == 1
    # 503: the negative cache AND a visible status (the #59 follow-up #2
    # quirk — the old one-liner set only the cache and left status empty).
    # `if (e && e.status === 503) {` is unique in app.js (verified: the
    # portrait catch is the only 503 handler), so the head pin needs no
    # extension.
    # Contract correction (#59 follow-up #2, cached path): the honest 503
    # text now appears twice — the catch's 503 branch AND the new cached-path
    # else (the cached-path message is the same honest text by design).
    assert js.count(PORTRAIT_503_TEXT) == 2
    assert js.count("if (e && e.status === 503) {") == 1
    # Same correction for the full statement: the catch 503 write + the
    # cached-else write (the else reuses the identical honest line).
    assert js.count(f'status.textContent = "{PORTRAIT_503_TEXT}";') == 2
    # Order: the 503 block, then the honest note, then the pinned comment.
    assert js.index("if (e && e.status === 503) {") \
        < js.index(f'status.textContent = "{PORTRAIT_503_TEXT}";') \
        < js.index(f"else status.textContent = \"{PORTRAIT_404_TEXT}\";") \
        < js.index("/* no portrait yet — keep button */")


def test_portrait_503_cached_path_pins():
    """#59 follow-up #2, second half (cached path): after the first 503 sets
    the S.visualDisabled negative cache, every later portraitBlock() mount
    skips the try/catch entirely — the else on the visualDisabled guard must
    write the same honest status instead of leaving the fresh status element
    empty. Pinned by index ordering (robust to whitespace): guard head <
    cached-else 503 write < generate-portrait button append."""
    js = _read(APP_JS)
    stmt = f'status.textContent = "{PORTRAIT_503_TEXT}";'
    # Two writes of the honest 503 status: the catch branch + the cached else.
    assert js.count(stmt) == 2
    # `if (!S.visualDisabled) {` is unique in app.js (m132/m175 pin == 1);
    # the generate-portrait button append is the FIRST `box.append(el("button",
    # {` after the guard (the other occurrence is far later in the file).
    guard = js.index("if (!S.visualDisabled) {")
    second_503 = js.index(stmt, js.index(stmt) + 1)
    button = js.index('box.append(el("button", {', guard)
    assert guard < second_503 < button
    # Else-adjacency guard: the cached write must be the FIRST statement of
    # the visualDisabled guard's else body — the nearest `} else {` before it
    # must sit directly above it (only comment/blank lines between), so a
    # future edit cannot move the write after the whole if/else (which would
    # run it unconditionally and clobber the success path's status).
    else_head = js.rindex("} else {", guard, second_503)
    body = js[else_head + len("} else {"):second_503]
    assert all(
        not line.strip() or line.strip().startswith("//")
        for line in body.splitlines()
    )


# ---------- F: CSS + file-wide hygiene ----------

def test_css_conn_banner_appended_at_tail():
    css = _read(APP_CSS)
    # Append-only tail convention: the banner block is the last rule.
    assert css.count(".conn-banner {") == 1
    assert css.count(".conn-banner.hidden { display: none; }") == 1
    assert css.rstrip().endswith(".conn-banner.hidden { display: none; }")
    # Warm-warn family on the dark panel bg (same tokens as .toast.err).
    body = css[css.index(".conn-banner {"):css.index("}", css.index(".conn-banner {"))]
    assert "var(--warn)" in body
    assert "var(--panel)" in body
    assert "position: fixed" in body
    # No new token mirror: the --w-line count stays == 4 (m170/m173 pin).
    assert css.count("--w-line:") == 4


def test_hygiene_and_neighbour_pins_untouched():
    js = _read(APP_JS)
    # XSS hygiene, file-wide (pinned by every m-suite): textContent-only.
    assert js.count("innerHTML") == 0
    # m132 S-init substring intact — the #175 flags ride AFTER visualDisabled.
    assert "authProbed: false, visualDisabled: false," in js
    # m132 visual-disabled cache unchanged (single set site, single clear).
    assert js.count("if (!S.visualDisabled) {") == 1
    assert js.count("S.visualDisabled = true") == 1
    assert js.count("S.visualDisabled = false") == 1
    # m162 WS/navigation hard pins survive the #175 edits. (#72: the Place
    # screen's «К карте» is a gotoWorld() call site — same single-dispatch
    # contract; `location.hash = "#/world";` stays at 4.) #309: the
    # login-success gotoWorld site is gone with local auth (count was 5).
    assert js.count('location.hash = "#/world";') == 4
    assert js.count("gotoWorld();") == 4
    # #258: the hello-deadline retire adds a third S.ws = null; site
    # (stopFeed detach, deadline-retire, guarded onclose) and a second
    # identity-guarded site (same #161 pattern as the onclose cleanup).
    mod = _read(SESSION_JS)
    assert mod.count("S.ws = null;") <= 3
    assert mod.count("if (S.ws === ws) S.ws = null;") == 2
    # m156/m162 negative guards: no new occurrences of the pinned singletons.
    assert js.count('location.hash === "#/world"') == 1
    assert js.count(
        "toast(isAutonomousRefusal(e) ? AUTONOMOUS_HINT : e.message, true);") == 1
    # #304: the generic submission failures surface on the .task-submit-line
    # via actionSubmitErrorText — the raw-message toast fallback form is gone
    # from doAction/moveTo (the preserved specific toasts keep their branches).
    assert js.count("} else { toast(e.message, true); }") == 0
    assert js.count("taskSubmitFeedback = actionSubmitErrorText(e);") == 2
    # Shared retry helper unchanged: one const, one def, hint reused 4×
    # (#72: +1 — the Place screen's events-failure line reuses the hint).
    assert js.count("const RETRY_HINT =") == 1
    assert js.count("function loadRetryNode(") == 1
    assert js.count("RETRY_HINT") == 5
