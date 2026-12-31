"""Issue #144 — AUTONOMOUS UI gates on direct-control surfaces (UI-only fix).

Server behavior is correct per §61 (409 refusals) — this lane is frontend:
- Change 1: moveTo() gates the map-anchor MOVE post client-side. In
  AUTONOMOUS the server refuses /actions with 409 §61, so clicking an anchor
  must show the localized hint and NOT POST; the Lane A tap-label behavior
  (onpointerdown -> markTouchedAnchor) is independent and must not regress.
- Change 2: ws.onmessage re-renders the world view on a FRESH CONTROL_CHANGED
  (mode flipped from another tab/session). CRITICAL GUARD: ws.onmessage fires
  on ALL views, so the re-render only runs when location.hash === "#/world"
  (never hijack #/profile or #/chat); viewWorld() only reads state, so no
  event/POST feedback loop is possible.
- Change 3: every direct-control catch (doAction, moveTo, viewExternal
  TRAVEL_EXTERNAL) maps THAT specific §61 refusal detail ("character is
  AUTONOMOUS") to the same localized hint via the isAutonomousRefusal helper;
  all other errors stay raw. Peer-review condition: the moveTo and
  viewExternal catches were raw-detail leaks in the first implementation and
  are pinned here too.

Byte-pin style (m21/m121/m124/m128/m131/m139/m146 lineage): previously pinned
blocks stay byte-exact; this lane only appends. el() (on* -> addEventListener
wiring) stays untouched.
"""
import os
import subprocess

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
APP_JS = os.path.join(ROOT, "backend/app/web/app.js")
# R4 (#502): the live-event transport lives in the session module.
SESSION_JS = os.path.join(ROOT, "backend/app/web/session-controller.js")

# Single source of truth for the localized refusal message (m121 pins the
# literal; this lane reuses it via one const so all three surfaces match).
AUTONOMOUS_HINT_BLOCK = (
    "/* #144/§61: AUTONOMOUS characters refuse direct actions server-side (409),\n"
    "   so every direct-control surface says the same localized thing instead of\n"
    '   leaking the raw English server detail. */\n'
    'const AUTONOMOUS_HINT = '
    '"Персонаж действует сам — переключите режим в Профиле";'
)

# specs/026-living-personality/spec.md §7: joined players keep command authority
# with the presence flag on; flag-off keeps the legacy MOVE refusal.
MOVE_GATE_BLOCK = (
    "  // #452: with the presence authority enabled the joined player keeps\n"
    "  // command authority even for an AUTONOMOUS character (the backend exempts\n"
    "  // flag-on), so the legacy gate below applies only while the flag is off.\n"
    "  if (!presenceFlagOn())\n"
    "  // #144/§61: in AUTONOMOUS the server refuses MOVE with 409 — gate it\n"
    "  // client-side instead of posting a doomed /actions request.\n"
    '  if (S.character.control_mode === "AUTONOMOUS") {\n'
    "    toast(AUTONOMOUS_HINT);\n"
    "    return;\n"
    "  }"
)

# #177 amended this block (liveness gate: backlog replay from cursor 0 on
# every (re)connect must not reload the world view); #262 widened it into the
# combined gate (OR-branch for own-character completion events) — the literal
# below is the current truthful bytes; the count/ordering assertions are
# unchanged.
CONTROL_CHANGED_BLOCK = (
    "          if (fresh.some((e) =>\n"
    '              (e.event_type === "CONTROL_CHANGED"\n'
    "                && e.id > S.bootCursor\n"
    '                && S.world && typeof e.game_timestamp === "number"\n'
    "                && e.game_timestamp >= S.world.game_timestamp - 15)\n"
    "              || (S.character && e.actor_id === S.character.id\n"
    "                && e.id > S.bootCursor\n"
    '                && ["TASK_COMPLETED", "ITEM_CONSUMED", "CHARACTER_MOVED"]\n'
    "                  .includes(e.event_type)))\n"
    '            && location.hash === "#/world"\n'
    "            && !liveOwnArrival) {\n"
    "            viewWorld();\n"
    "          }"
)

# #304: the doAction catch keeps its §61/#74 mappings byte-identical; the
# generic fallback branch now writes the honest degradation caption to the
# .task-submit-line (actionSubmitErrorText) instead of the raw-message
# toast, and the latch release precedes the branches.
ACTION_CATCH_BLOCK = (
    "  } catch (e) {\n"
    "    finishActionSubmission(token);\n"
    "    // #144/§61: map the AUTONOMOUS refusal to the localized hint; every\n"
    "    // other server error keeps its raw message (out of scope here).\n"
    "    // #74: ONE SLEEP-specific mapping (moveTo's needs_move precedent) —\n"
    "    // the validator rejects SLEEP at energy>=100 with the raw detail\n"
    "    // \"Energy already full\"; speak the honest note instead. Every other\n"
    "    // error keeps its existing behavior.\n"
    "    if (isAutonomousRefusal(e)) {\n"
    "      toast(AUTONOMOUS_HINT, true);\n"
    "    } else if (e.status === 422\n"
    "      && String(e.detail).includes(\"Energy already full\")) {\n"
    "      toast(\"Энергия уже полная — сон сейчас не нужен\", true);\n"
    "    } else {\n"
    "      // #304: the honest degradation captions for the generic submission\n"
    "      // failures — the feedback line owns them (the raw server detail\n"
    "      // never reaches player-visible copy).\n"
    "      taskSubmitFeedback = actionSubmitErrorText(e);\n"
    "      refreshTaskPresentationHosts();\n"
    "    }\n"
    "  }"
)

# #304: the moveTo catch keeps its §61/needs_move mappings byte-identical;
# the generic fallback branch now writes the feedback-line caption (the
# raw-message toast form is gone).
MOVE_CATCH_BLOCK = (
    "  } catch (e) {\n"
    "    finishActionSubmission(token);\n"
    "    if (isAutonomousRefusal(e)) {\n"
    "      // #144/§61: stale S.character (GUIDED shown, server AUTONOMOUS) — the\n"
    "      // client gate passed but the server refused; speak the hint, not §61.\n"
    "      toast(AUTONOMOUS_HINT, true);\n"
    "    } else if (e.status === 422 && String(e.detail).includes(\"needs_move\")) {\n"
    "      toast(\"Сначала дойдите до промежуточной точки\", true);\n"
    "    } else {\n"
    "      // #304: the honest degradation captions on the feedback line.\n"
    "      taskSubmitFeedback = actionSubmitErrorText(e);\n"
    "      refreshTaskPresentationHosts();\n"
    "    }\n"
    "  }"
)

EXTERNAL_CATCH_BLOCK = (
    "            } catch (e) {\n"
    "              // #144/§61: same stale-state class as moveTo — localize.\n"
    "              err.textContent = isAutonomousRefusal(e)\n"
    "                ? AUTONOMOUS_HINT : String(e.detail);\n"
    "              if (isAutonomousRefusal(e))\n"
    "                toast(AUTONOMOUS_HINT, true);\n"
    "              if (String(e.detail).includes(\"port\"))\n"
    "                toast(\"Сначала дойдите до порта\", true);\n"
    "            }"
)


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def test_autonomous_ui_gate_pins():
    """Issue #144: moveTo gate + CONTROL_CHANGED refresh + §61 toast mapping."""
    js = _read(APP_JS)

    # ---------- shared localized message (sub-items 1+3) ----------
    # One const definition; the raw literal survives exactly once (inside the
    # const — tests/m121:47 keeps pinning the literal itself); usages: world
    # note (m121), moveTo gate, doAction catch, moveTo catch, viewExternal ×2,
    # scene-act catch toast (#93), scene-act catch persistent line (#303
    # review F2: the stored detail localizes §61 refusals too).
    assert js.count(AUTONOMOUS_HINT_BLOCK) == 1
    assert js.count("Персонаж действует сам — переключите режим в Профиле") == 1
    # 1 decl + 8 usages (#93 scene-act; #303: +1 persistent line)
    assert js.count("AUTONOMOUS_HINT") == 9
    assert js.count("toast(AUTONOMOUS_HINT);") == 1
    assert js.count("toast(AUTONOMOUS_HINT, true);") == 3

    # ---------- §61 refusal matcher (single source for all catches) ----------
    assert js.count('String(e.message ?? e.detail ?? "").includes('
                    '"character is AUTONOMOUS")') == 1
    assert js.count("isAutonomousRefusal") == 7  # 1 decl + 6 catch usages
    # (doAction ×1, moveTo ×1, viewExternal ×2, #93 scene-act ×1, #303 +1:
    # scene-act catch persistent-line hint)
    # The inline check is gone (single source through the helper).
    assert 'String(e.message).includes("character is AUTONOMOUS")' not in js

    # ---------- Change 1: moveTo gate ----------
    assert js.count(MOVE_GATE_BLOCK) == 1
    assert js.count('if (S.character.control_mode === "AUTONOMOUS") {') == 1
    # The gate sits inside moveTo, BEFORE the MOVE post (no doomed request).
    move_fn = js.index("async function moveTo(loc) {")
    move_post = js.index('action_type: "MOVE"')
    gate = js.index(MOVE_GATE_BLOCK)
    assert move_fn < gate < move_post
    # Same-location early return stays first (own-anchor tap stays silent).
    assert js.index('if (loc.id === S.character.location_id) return;') < gate

    # ---------- Change 2: CONTROL_CHANGED refresh (guard lives in ws.onmessage) ----------
    # R4 (#502): the WS transport + its batch commit live in
    # session-controller.js; the app-level live gate block stays in app.js
    # (inside onCommittedEvents) with identical bytes. Moved literals assert
    # the module; the gate stays asserted in app.js; the single-file order
    # connectWs < fresh_dedup < refresh becomes the module order
    # connectWs -> commit helper -> onCommittedEvents callback (the callback
    # holds the gated refresh in app.js).
    mod = _read(SESSION_JS)
    assert js.count(CONTROL_CHANGED_BLOCK) == 1
    assert js.count('e.event_type === "CONTROL_CHANGED"') == 1
    assert js.count('location.hash === "#/world"') == 1
    assert js.count("function onCommittedEvents(fresh, source) {") == 1
    connect_ws = mod.index("function connectWs() {")
    fresh_dedup = mod.index(
        "const fresh = worldFeedCommitBatch(data.events, seen)", connect_ws)
    commit = mod.index('onCommittedEvents(fresh, "ws");', fresh_dedup)
    assert connect_ws < fresh_dedup < commit
    # The REST fallback path (pollEventsFeed) is untouched by this lane.
    assert mod.count("async function pollEventsFeed() {") == 1

    # ---------- Change 3: §61 detail -> localized toast in ALL direct-control catches ----------
    assert js.count(ACTION_CATCH_BLOCK) == 1
    do_action = js.index("async function doAction(")
    assert do_action < js.index("if (isAutonomousRefusal(e)) {") < move_fn
    # moveTo catch: §61 mapping (peer-review condition) BEFORE the pre-existing
    # needs_move branch; raw passthrough stays for every other error.
    assert js.count(MOVE_CATCH_BLOCK) == 1
    move_catch = js.index(MOVE_CATCH_BLOCK)
    assert move_fn < move_post < move_catch
    # viewExternal TRAVEL_EXTERNAL catch: same mapping (peer-review condition).
    assert js.count(EXTERNAL_CATCH_BLOCK) == 1
    travel_post = js.index('action_type: "TRAVEL_EXTERNAL"')
    assert js.index(EXTERNAL_CATCH_BLOCK) > travel_post
    # Raw passthrough stays for every other error (moveTo's pre-existing else
    # branch + the doAction else branch). #304: the raw message no longer
    # reaches a toast — the generic fallback writes the honest degradation
    # caption to the .task-submit-line (doAction + moveTo); the preserved
    # specific toasts are pinned by the byte blocks above.
    assert js.count("} else { toast(e.message, true); }") == 0
    assert js.count("taskSubmitFeedback = actionSubmitErrorText(e);") == 2

    # ---------- Lane A regression guards (m146) ----------
    # onpointerdown label reveal is independent of the moveTo gate.
    assert js.count("onpointerdown: markTouchedAnchor") == 1
    assert js.count('classList.remove("touched")') == 1
    assert js.count('classList.add("touched")') == 1

    # ---------- el() byte-pins untouched (m22/m121/m146) ----------
    dom = _read(os.path.join(ROOT, "backend/app/web/dom.js"))
    assert "for (const item of child) appendKids(node, item);" in dom
    assert 'else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);' in dom

    # ---------- invariants still hold (m121/m146 counts) ----------
    mod = _read(SESSION_JS)
    assert js.count('location.hash = "#/profile";') == 3
    assert mod.count("new WebSocket") == 1
    assert mod.count("${proto}://${location.host}/ws") == 1
    # #304: refreshTaskPresentationHosts adds a third getElementById("scene-view")
    # lookup (the scene-result host patch) — the scene-view element census
    # moves 3 → 4 and the getElementById census 2 → 3; the intent (one
    # scene-view element, looked up per render + per adapter refresh) holds.
    assert js.count("scene-view") == 4
    assert js.count('document.getElementById("scene-view")') == 3
    assert js.count('"Открыть Scene"') == 1
    assert mod.count("pollEventsFeed") == 2
    assert js.count("innerHTML") == 0

    # ---------- syntax gate (m121/m146 subprocess pattern) ----------
    assert subprocess.run(
        ["node", "--check", "backend/app/web/session-controller.js"],
        capture_output=True, text=True, check=False).returncode == 0
    result = subprocess.run(
        ["node", "--check", "backend/app/web/app.js"],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
