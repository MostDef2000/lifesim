"""#170 — Goal / Desire screen (#/desire), UI layer of design spec #64.

The issue body is the spec of record (gh issue view 170; design of record:
gh issue view 64 §3–§8, visual language: VISUAL-BIBLE §43.8/§44/§47).

Source guards over backend/app/web/app.js + backend/app/web/style.css and
a VM journey through the goal confirmation and refresh controls:

- Route + navigation: "#/desire" registered in the router registry exactly
  once, topbar tab «Цель» exactly once, direct hash navigation works.
- No-goal state (#64 §3): the free-text TEXTAREA is the primary control
  (VISUAL-BIBLE §47), the fixed question wording from §43.8, and six
  suggestion chips that only FILL the field and never submit (§64 §3 —
  chips are examples, not limits).
- Interpretation (#64 §4-5): the deterministic catalog result is shown
  immediately («Как система поняла» — no fake spinner: interpretation is
  instant with the LLM-off catalog, desire.py §docstring), with confirm /
  edit / drop affordances; nothing mutates hidden from the player.
  Review F2: interpretation now goes through the read-only
  POST /characters/{cid}/desire/interpret preview — the desire is created
  ONLY by the confirm button (the only create site); the premature-create
  S.desireJustSet mechanism is gone (pinned == 0).
- Active goal (#64 §6-7): current desire, qualitative progress note (the
  read model has no numeric progress — never faked), opportunity cards
  with reason/source/link-out, map focus through the existing mapLink.
- Lifecycle (#64 §8): set / replace / cancel through the existing
  one-active-desire endpoints. PAUSE IS DELIBERATELY ABSENT: no backend
  support (status machine has active|replaced|abandoned only), and adding
  one would exceed the bounded frontend scope of #170 — the absence is
  pinned here so it cannot silently regress into a fake control.
- Wiring: deep link from the Дела screen focuses the free-text field
  (S.desireFocus flag consumed by renderDesire); profile block keeps
  working and links over.
- Honest gaps (also pinned): no pause control, no history read, no
  numeric progress — nothing invented client-side.
"""

import os

from tests.m307.journey_harness import _journey_responses, _resp, facts, run_scenarios, unhandled

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
APP_JS = os.path.join(ROOT, "backend/app/web/app.js")
APP_CSS = os.path.join(ROOT, "backend/app/web/style.css")


def _read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _fn_body(text, marker):
    """Brace-balanced body of the function introduced by marker (m313 house
    helper — lets byte-pins scope to one construction site)."""
    i = text.index("{", text.index(marker))
    depth = 0
    for j in range(i, len(text)):
        if text[j] == "{":
            depth += 1
        elif text[j] == "}":
            depth -= 1
            if depth == 0:
                return text[i + 1 : j]
    raise AssertionError(f"unbalanced function body at {marker!r}")


def test_desire_screen_route_and_tab_pins():
    js = _read(APP_JS)
    # Route + tab + view, each exactly once — same shape as the m158
    # master-journey pins; direct hash navigation must resolve #/desire.
    assert js.count('"#/desire": viewDesire') == 1
    assert js.count('["#/desire", "Цель"]') == 1
    assert js.count("async function viewDesire()") == 1
    assert js.count("function renderDesire(") == 1
    assert js.count('location.hash = "#/desire";') == 1
    # Loader + compose() share the same active-tab bar: 2 call sites
    # (compose is the single re-render factor for no-goal/preview/active/
    # edit/replace compositions).
    assert js.count('topbar("#/desire")') == 2


def test_desire_no_goal_free_text_primary_pins():
    js = _read(APP_JS)
    # Free text is THE primary control: a textarea (multi-line), not the
    # profile block's single-line input — §64 §3 + VISUAL-BIBLE §47.
    assert js.count('id: "desire-input", rows: "3"') == 1
    assert js.count('"desire-input"') == 1
    assert js.count('"desire-editor"') == 1
    assert js.count('"desire-submit"') == 1
    # The fixed §43.8 question wording, exactly once.
    assert js.count('"Чего ты хочешь для своего персонажа?"') == 1
    # Suggestion chips are module data (#64 §3 examples), each once.
    assert js.count("const DESIRE_SUGGESTIONS = [") == 1
    for chip in ("Хочу завести отношения",
                 "Хочу открыть своё дело",
                 "Хочу стать мэром",
                 "Хочу больше путешествовать",
                 "Хочу построить большой дом",
                 "Хочу познакомиться с новыми людьми"):
        assert js.count(f'"{chip}"') == 1, f"chip {chip}"
    # Chips only FILL the field and focus it (chat-sugg shortcut pattern);
    # the single handler body proves nothing is submitted on click.
    assert js.count("field.value = s; field.focus();") == 1
    assert js.count('id: "desire-chips"') == 1
    # Review F4: chips are real buttons (keyboard-operable for free), and
    # the scoped CSS resets the button look back to the .sugg style.
    # #313: the chat suggestion chip joined the native-button pattern, so
    # the button pin is scoped to the desire chip row (2 sugg-button sites
    # file-wide now) and the clickable-span count is 0 file-wide.
    assert _fn_body(js, "function desireChipRow(").count('class: "sugg", type: "button"') == 1
    assert js.count('el("span", { class: "sugg"') == 0


def test_desire_interpretation_and_lifecycle_pins():
    js = _read(APP_JS)
    # Interpretation result, shown immediately (instant deterministic
    # catalog) — the structured "как система поняла" panel.
    assert js.count('"Как система поняла"') == 1
    assert js.count('"desire-confirm"') == 1
    assert js.count('"desire-active"') == 1
    assert js.count('"desire-opps"') == 1
    # Confirm / edit / drop affordances (#64 §5), each exactly once.
    assert js.count('"Подтвердить"') == 1
    assert js.count('"Изменить формулировку"') == 1
    screen = _fn_body(js, "function renderDesire(")
    for label in ('"Сформулировать цель"', '"Ноль целей — нормально"',
                  '"Интерпретация · не факт. "', '"Цель станет активной после подтверждения."'):
        assert screen.count(label) == 1, label
    for forbidden in ('"Цель / желание"', '"Сформулировать желание"',
                      '"AUTONOMOUS"', '"GUIDED"', '"DIRECT"',
                      '"Цель уже активна"', '"Цель анализируется"'):
        assert forbidden not in screen
    # Review F2: confirm gates the mutation — the ONLY create site is the
    # confirm button's POST with the previewed draft; interpret is a
    # read-only call; «Отказаться» drops the DRAFT without any API call.
    assert js.count("/desire/interpret") == 1
    assert js.count('{ method: "POST", body: { text: preview.text } }') == 1
    assert js.count('"Отказаться"') == 1
    # Honesty disclosures: replacing an active desire keeps it active until
    # confirmed (editor + confirm panel), a fresh desire activates on
    # confirmation only.
    assert js.count("Текущая цель остаётся активной, "
                    "пока вы не подтвердите новую.") == 2
    # The premature-create mechanism is REMOVED (pin == 0 so it cannot
    # silently return): no S.desireJustSet, no «уже активно» wording.
    assert js.count("S.desireJustSet") == 0
    assert js.count('"Желание уже активно"') == 0
    # #93 wording: the interpret failure names the recoverable step.
    assert screen.count('"Не удалось разобрать цель. " + RETRY_HINT') == 1
    assert 'field.value.trim() !== text || !submitBtn.isConnected) return;' in screen
    assert 'if (epoch !== navEpoch || !confirmBtn.isConnected) return;' in screen
    assert 'r.catalog_key === null && r.clarification' in screen
    # Guarded refresh after lifecycle actions (no yank-back navigation).
    assert js.count('if (location.hash !== "#/desire") return;') == 1
    assert js.count('location.hash === "#/desire"') == 1
    # Active-goal lifecycle (#64 §8): replace + abandon.
    assert js.count('"Заменить цель"') == 1
    assert js.count('"Отказаться от цели"') == 1
    # Honest-degradation negatives: NO pause control (no backend support —
    # gap documented, never faked) and NO fake analyzing/spinner state (the
    # interpretation is instant and rendered at once).
    assert js.count('"Приостановить"') == 0
    assert js.count('"На паузе"') == 0
    assert js.count('"Анализирую"') == 0
    assert js.count('"Желание анализируется"') == 0
    # XSS hygiene holds file-wide while the new block was added.
    assert js.count("innerHTML") == 0
    # Qualitative progress is stated as such — no invented progress bar.
    assert js.count('"Прогресс качественный') == 1


def test_desire_deep_link_and_wiring_pins():
    js = _read(APP_JS)
    # Deep link: the Дела empty state links to #/desire and flags the focus;
    # renderDesire consumes the flag exactly once and focuses the textarea.
    assert js.count('onclick: () => { S.desireFocus = true; } }') == 1
    assert js.count("const wantFocus = S.desireFocus === true;") == 1
    assert js.count("S.desireFocus = false;") == 1
    # Review F1: focusField() is invoked exactly once — inside compose(),
    # which is the single re-render factor for all screen compositions.
    assert js.count("focusField();") == 1
    # Link-over entries: Дела empty state, Дела standing link, profile hook.
    # +1 (#65): the appearance prompt zone adds a link-over entry.
    # +2 (#73): the shop screen joins the wiring — a standing «Цель →» head
    # link and the insufficient-funds «Поставить цель →» inline bridge.
    # +2 (#74): the Home screen joins — a standing «Цель →» link and the
    # no-home «Сформулировать цель →» bridge.
    # +1 (#75): the Career screen joins — a standing «Цель →» bridge.
    assert js.count('href: "#/desire"') == 9
    # The standing Дела link is only for a successfully read, existing desire.
    assert js.count("tasks-desire-link") == 1
    # Opportunity cards reuse the existing map focus mechanism — no new
    # "Показать на карте" literal (m157 pins it == 1 inside mapLink()).
    # #76: +1 — the Events screen's place affordance reuses mapLink too
    # (def + desireOppCard call + events row call = 3).
    assert js.count("mapLink(locId)") == 3


def test_desire_endpoint_use_pins():
    js = _read(APP_JS)
    # #170 is frontend-only: the screen reuses the #90 endpoints as-is.
    # Bare-desire template literal: profile POST+DELETE + #/desire
    # confirm-POST + DELETE (all four with options object).
    assert js.count("`/characters/${S.character.id}/desire`,") == 4
    # Opportunities read model: desireStateFetch (def + 2 call sites) —
    # a single authoritative read keeps the literal at 2.
    assert js.count("/desire/opportunities") == 2
    assert js.count("function desireStateFetch()") == 1
    assert js.count("desireStateFetch()") == 3
    # Keep one shared refresh and the warm shell token hookup.
    assert js.count("async function refreshDesire()") == 1
    assert js.count('class: "grid desire-shell"') == 1

    old_goal = {"source_text": "Старая цель", "status": "active"}
    result = run_scenarios([{
        "name": "GOAL_CONFIRMATION",
        "initialHash": "#/desire",
        "responses": {
            **_journey_responses(),
            "/characters/1/desire/opportunities": _resp(
                200, {"desire": old_goal, "opportunities": []}),
            "/characters/1/desire/interpret": _resp(
                200, {"catalog_key": "test", "interpretation": {"title_ru": "Дело"}}),
        },
        "driver": """
            await __settle();
            const goal = '/characters/1/desire';
            const read = goal + '/opportunities';
            const draft = 'Новая цель';
            const response = (status, body) => ({ status, body });
            let start = __net.log.length;
            function snapshot() {
              const text = id => document.getElementById(id)?.textContent ?? null;
              const result = {
                calls: __net.log.slice(start).map(e => [e.opts.method || 'GET', e.url]),
                field: document.getElementById('desire-input')?.value ?? null,
                active: text('desire-active'),
                preview: text('desire-confirm'),
                accepted: text('desire-accepted'),
                page: document.querySelector('.desire-shell').textContent,
              };
              start = __net.log.length;
              return result;
            }
            async function click(label) {
              if (!__clickButton(label)) throw Error('Missing button: ' + label);
              await __settle();
            }
            async function interpret() {
              document.getElementById('desire-submit').click();
              await __settle();
            }
            async function preview() {
              await click('Заменить цель');
              if (!__type('desire-input', draft)) throw Error('Missing goal editor');
              await interpret();
            }
            await preview();
            const interpreted = snapshot();
            await click('Отказаться');
            const dropped = snapshot();
            await preview();
            snapshot();
            __setResponse(goal, response(200, {
              desire: null, catalog_key: null, clarification: 'Уточните новую цель',
            }));
            await click('Подтвердить');
            const refused = snapshot();
            if (refused.field === null) {
              return { interpreted, dropped, refused };
            }
            await interpret();
            snapshot();
            const desire = { source_text: draft, status: 'active' };
            __setResponse(goal, response(200, { desire }));
            __setResponse(read, response(503, { detail: 'unavailable' }));
            await click('Подтвердить');
            const accepted = snapshot();
            __setResponse(read, response(200, { desire, opportunities: [] }));
            await click('Перечитать');
            const refreshed = snapshot();
            __setResponse(read, response(200, { desire: null, opportunities: [] }));
            await click('Отказаться от цели');
            const abandoned = snapshot();
            globalThis.__result = { interpreted, dropped, refused, accepted, refreshed, abandoned };
        """,
    }])
    r = facts(result, "GOAL_CONFIRMATION")
    goal = "/characters/1/desire"
    read = ["GET", f"{goal}/opportunities"]
    assert r["interpreted"]["calls"] == [["POST", f"{goal}/interpret"]]
    assert r["dropped"]["calls"] == []
    assert "Старая цель" in r["dropped"]["active"]
    assert r["refused"]["calls"] == [["POST", goal]]
    assert "Интерпретация · не факт" in r["interpreted"]["preview"]
    assert r["refused"]["field"] == "Новая цель"
    assert "Уточните новую цель" in r["refused"]["page"]
    assert "Старая цель" in r["refused"]["active"]
    assert r["refused"]["preview"] is None and r["refused"]["accepted"] is None
    assert r["accepted"]["calls"] == [["POST", goal], read]
    assert "Цель принята" in r["accepted"]["accepted"]
    assert "Новая цель" in r["accepted"]["accepted"]
    assert r["accepted"]["active"] is None
    assert r["refreshed"]["calls"] == [read]
    assert "Новая цель" in r["refreshed"]["active"]
    assert r["refreshed"]["accepted"] is None
    assert r["abandoned"]["calls"] == [["DELETE", goal], read]
    assert r["abandoned"]["active"] is None
    assert r["abandoned"]["page"].count("Ноль целей — нормально") == 1
    assert unhandled(result, "GOAL_CONFIRMATION") == []


def test_desire_css_pins():
    css = _read(APP_CSS)
    # New rules are appended after the pinned media blocks (m157 pins those
    # byte-exact) — each desire rule exists exactly once.
    for rule in (".desire-question {", "#desire-input {", ".desire-chips {",
                 ".desire-actions {", ".desire-quote {", ".desire-opp-title {"):
        assert css.count(rule) == 1, rule
    # Review F3: the warm token mirror block — tokens defined once, and the
    # quote accent now reads var(--w-accent) (edited in place; a scoped
    # override would duplicate the ".desire-quote {" opener).
    assert css.count(".desire-shell {") == 1
    assert css.count(".desire-shell .panel {") == 1
    assert css.count("border-left: 3px solid var(--w-accent);") == 1
    # Review F4: the scoped chip reset turns real buttons back into the
    # .sugg look. Issue #59 PR #1: the chip text now reads the shell's dim
    # token explicitly (the warm palette made the inherited color
    # unreadable on the cream background).
    assert css.count(".desire-chips .sugg { margin: 0; background: "
                     "transparent; font: inherit; color: var(--w-dim); }") == 1
    # Issue #59 PR #1: the warm-palette rework — the shell carries
    # provisional warm cream/beige tokens (VISUAL-BIBLE §48) instead of
    # mirroring world-shell's dark values. Region-scoped to the
    # .desire-shell rule: the old dark values still live in the other
    # shells (world/shop/chat/profile/...), so file-wide counts would
    # over-count.
    shell = css[css.index(".desire-shell {"):
                css.index("}", css.index(".desire-shell {")) + 1]
    for token in ("--w-bg: #f3ecdf;",
                  "--w-panel: rgba(255, 250, 242, 0.78);",
                  "--w-panel-deep: rgba(236, 224, 204, 0.7);",
                  "--w-line: rgba(120, 96, 64, 0.22);",
                  "--w-text: #2a2118;",
                  "--w-dim: #6e5f4e;",
                  "--w-accent: #c98a2e;"):
        assert shell.count(token) == 1, token
    # The provisional-token comment names the §48 provenance exactly once.
    assert css.count("/* provisional warm tokens — VISUAL-BIBLE §48: "
                     "final color tokens not fixed */") == 1
    # The old dark mirror values are ABSENT from the desire block (they
    # remain in the other shells — pinned == 0 here so the mirror cannot
    # silently return).
    for old in ("--w-bg: #0a1016;",
                "--w-panel: rgba(23, 33, 42, 0.72);",
                "--w-panel-deep: rgba(12, 19, 25, 0.6);",
                "--w-line: rgba(148, 178, 205, 0.16);",
                "--w-text: #dde5ec;",
                "--w-dim: #8fa1b1;",
                "--w-accent: #e2b45a;"):
        assert shell.count(old) == 0, old
    # The warm rework also widens the free-text field and reserves room
    # for a two-line pre-line status.
    assert css.count("#desire-input { min-height: 120px; resize: vertical; }") == 1
    assert css.count(".desire-status { margin-top: 6px; white-space: pre-line; "
                     "min-height: 2.4em; }") == 1
    # Issue #59 PR #1 review: container paint — the shell remaps the
    # global muted token for its scope (h2/label/.sugg inks) and paints
    # the container flat so --w-bg/--w-text are live (no gradient stack —
    # that is world-shell's own look). Region-scoped: "color:
    # var(--w-text);" appears 37 times file-wide.
    for paint in ("--dim: var(--w-dim);",
                  "background: var(--w-bg);",
                  "color: var(--w-text);"):
        assert shell.count(paint) == 1, paint
    # The inherited global inks (a → cool blue, .desire-drop → yellow
    # --warn) are unreadable on cream — warm dark inks instead, and the
    # drop button goes ghost (chips precedent).
    assert css.count(".desire-shell a { color: #8a5a16; }") == 1
    assert css.count(".desire-shell .desire-drop { color: #93301f; "
                     "background: transparent; }") == 1
    assert css.count(".desire-shell .desire-drop:hover { border-color: "
                     "#93301f; }") == 1
    # The old accent-ink hover is GONE (pinned == 0 so the unreadable ink
    # cannot silently return); the warm dark ink replaces it.
    assert css.count(".desire-shell .sugg:hover { color: var(--w-accent); "
                     "border-color: var(--w-accent); }") == 0
    assert css.count(".desire-shell .sugg:hover { color: #8a5a16; "
                     "border-color: #8a5a16; }") == 1
    # The appearance link's accent ink is replaced the same way (pinning
    # the new literal implies the old var(--w-accent) one is gone).
    assert css.count(".desire-appear-link a { color: #8a5a16; "
                     "font-weight: 600; }") == 1
    # Issue #59 acceptance: the panel cards must read against the warm
    # ground, not blend into it — lighter fill + stronger warm edge
    # (provisional, §48). Region-scoped to the .desire-shell .panel rule:
    # the old var(--w-panel)/var(--w-line) body is shared verbatim by the
    # other shells (shop/chat/profile/people/creator), so file-wide
    # counts would over-count.
    panel = css[css.index(".desire-shell .panel {"):
                css.index("}", css.index(".desire-shell .panel {")) + 1]
    assert panel.count("background: rgba(255, 253, 248, 0.92);") == 1
    assert panel.count("border-color: rgba(120, 96, 64, 0.35);") == 1
    # The old token-based body is ABSENT from the desire panel (it stays
    # in the other shells — pinned == 0 here so it cannot silently
    # return).
    assert panel.count("background: var(--w-panel);") == 0
    assert panel.count("border-color: var(--w-line);") == 0


def test_root_wline_fallback_pin():
    """#172: .task-row/.opp/.inv-item consume var(--w-line) on screens that
    render outside .world-shell (tasks/inventory/chat). Without a :root
    fallback the border shorthand is invalid at computed-value time and the
    divider silently disappears (browser-verified "0px none"). Four
    definitions total (:root + .world-shell + .desire-shell + .shop-shell).

    #289: the world shell is warm (canon §14) and carries its OWN --w-line;
    the :root fallback stays the DARK-theme value for the screens outside
    .world-shell. The old "fallback must equal .world-shell's --w-line"
    equality is superseded by this intentional theme split — the pin now
    asserts both values independently (never drops the #172 existence
    invariant)."""
    css = _read(APP_CSS)
    # Four scopes: :root fallback (#172) + .world-shell + .desire-shell
    # (the latter deliberately self-contained — stays correct even if the
    # root fallback is ever removed) + .shop-shell (#173 — same warm values,
    # same self-contained pattern).
    assert css.count("--w-line:") == 4
    # #172 shorthand-validity invariant: the :root fallback EXISTS and stays
    # the DARK-theme value (serves tasks/inventory/chat outside .world-shell).
    root = css.split("}", 1)[0]
    assert "--w-line: rgba(148, 178, 205, 0.16);" in root
    # #289: .world-shell carries its OWN warm --w-line (canon §14) — the theme
    # split is intentional, so the world value is the warm ink, NOT the dark
    # root fallback.
    world = css[css.index(".world-shell {"):css.index(".world-shell {") + 400]
    assert "--w-line: rgba(48, 39, 31, 0.12);" in world
