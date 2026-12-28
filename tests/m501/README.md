# R3 / #501 — Inventory and Appearance shell acceptance

The app's existing warm game-shell (#306) and MMO HUD/dock (#289, #367,
#369) are the design system here. No new UI variants or dependencies were
introduced. Tests serve the real app and CSS in Chromium; only the network
responses are fixtures. The isolated section-guard test in m306 additionally
exposes the actual view functions so it can observe their fallback before the
public router redirects an account without a character to the creator.

## Deletion census

Counts are at `ec87cdbf9ef85828607cc040eaf91e94d01a01b6`. JS counts are
exact, identifier-bounded hits in shipped web JS, including definitions.
HTML means shipped pages (not `docs/` mockups). Tests count exact text hits
including the old fixture and comments. Dynamic counts indicate prefix
expansion sites in JS, not evidence that a variant was actually rendered.

| Retired builder or selector | JS hits | HTML hits | Dynamic sites | CSS rules | Test hits | Verdict |
|---|---:|---:|---:|---:|---:|---|
| `gameHeader` | 1 | 0 | 0 | — | 3 | Delete definition; real headers had their own builders |
| `contextPanel` | 1 | 0 | 0 | — | 2 | Delete definition; keep live `.game-panel` |
| `actionButton` | 2 | 0 | 0 | — | 3 | Delete definition and sole call from dead `gameError` |
| `actionStatus` | 1 | 0 | 0 | — | 3 | Delete definition; real feedback uses status/text/toast |
| `gameEmpty` | 1 | 0 | 0 | — | 2 | Delete definition; keep live empty-state classes |
| `gameError` | 1 | 0 | 0 | — | 2 | Delete definition; keep real `loadRetryNode` path |
| `.game-header` | 1 | 0 | 0 | 1 | 1 | Delete; only emitted by `gameHeader` |
| `.game-header-title` | 1 | 0 | 0 | 1 | 1 | Delete; keep scoped heading typography |
| `.game-panel-title` | 1 | 0 | 0 | 1 | 1 | Delete; only emitted by `contextPanel` |
| `.game-action` (base, `:hover`, `:focus-visible`, `:disabled`) | 1 | 0 | 0 | 4 | 7¹ | Delete; only emitted by `actionButton` |
| `.game-action-primary` (base and `:hover`) | 0 | 0 | 1 | 2 | 4 | Delete; inferred prefix expansion only |
| `.game-action-danger` (base and `:hover`) | 0 | 0 | 1 | 2 | 3 | Delete; inferred prefix expansion only |
| `.game-status` | 1 | 0 | 0 | 1 | 3 | Delete; only emitted by `actionStatus` |
| `.game-status-ok` | 0 | 0 | 1 | 1 | 1 | Delete; inferred prefix expansion only |
| `.game-status-err` | 0 | 0 | 1 | 1 | 1 | Delete; inferred prefix expansion only |
| `.game-state .game-action` | 0 | 0 | 0 | 1 | 0 | Delete; only hypothetical retry descendant of `gameError` |

¹ `.game-action`'s seven test hits include all exact base-class mentions;
the compound CSS rule is counted separately. `gameLoading`, `.game-header-meta`,
`.game-panel`, state classes, palette tokens and legacy `topbar`/`ctxTopbar`
for other routes are **not** retired. The two Appearance `topbar()` constructions
produced two discarded nine-button strips; Inventory produced none.

Reproduce the counts from the lifesim root:

```bash
base=ec87cdbf9ef85828607cc040eaf91e94d01a01b6
for name in gameHeader contextPanel actionButton actionStatus gameEmpty gameError \
  game-header game-header-title game-panel-title game-action game-action-primary \
  game-action-danger game-status game-status-ok game-status-err; do
  pat="(?<![\\w-])$name(?![\\w-])"
  printf '\n%s\n' "$name"
  for path in 'backend/app/web/*.js' 'backend/app/web/*.html' tests; do
    git grep -oP "$pat" "$base" -- "$path" | wc -l
  done
  git grep -nP "$pat" "$base" -- backend/app/web/style.css
done
git grep -nE '" game-(action|status)-"' "$base" -- backend/app/web/app.js
git grep -nF '.game-state .game-action' "$base" -- backend/app/web/style.css
```

## Old #306 assertions → live checks

| Old fixture | Live assertion |
|---|---|
| Header with optional meta, mock titled/untitled panel | Actual `header.game-panel`, `h1`, character meta, Georgia 400, card radius and section `h2` on both screens. Fictional optional variants are retired. |
| Plain/primary/danger button and a synthetic disabled action | Appearance's real preview button (`button`, `type`, accessible text, ≥24px WCAG AA target), native disabled state during a held request and no second POST. Dock targets keep their ≥44px assertion; the retired fictional action's 44px rule did not apply to the real CTA. |
| Synthetic ok/err/plain status | Preview generation status, real API error text, outfit/sale success toast and successful preview caption. Fictional status variants are retired. |
| Synthetic empty/loading/error, optional callback | No-character guard on both sections, real loading `role=status`, error notification, native retry button that re-reads and renders content. Fictional optional retry and custom loading-label branches are not simulated. |
| DOM stub rejects `innerHTML` | HTML-shaped strings passed as character name and preview error remain literal text, create no injected element, and execute no handler. |
| Primary/danger selector ratios | Live computed preview CTA contrast (6.0173:1), separately preserved critical/panel (6.2090:1) and panel/accent (6.0173:1) palette calculations. Token and root-scoping pins are unchanged. |

## Acceptance examples

```gherkin
Feature: Shared game-section shell
  Scenario: Cold entry at desktop or phone width
    Given a confirmed character and no cached weather
    When Inventory or Appearance mounts
    Then the visible semantic tree, mounted node count, request order and write census match base
    And one HUD and one matching active dock link are mounted
    And no legacy tabs are built

  Scenario: An outstanding section read completes after navigation
    Given the first section is still loading
    When the player switches to the other section before the old read finishes
    Then the old response cannot replace the mounted section or start further section requests

  Scenario: Loading fails while the clock and weather are still pending
    Given a character and an initial Appearance load error
    When the player retries and tabs into the dock before clock and weather arrive
    Then the canonical values and mirrors update without losing focus
    And Appearance requested weather just once
```

The captured ready-state baseline (`baseline.json`) has 116 mounted descendants
for Inventory and 159 for Appearance at both sizes. The visible-tree hash
includes tags, DOM order, text and semantic attributes, omits CSS-hidden
subtrees (scrollable content remains in scope), and normalizes the animated FPS
number. Both viewport records happened to match on the base, so the file stores
one record per route. For recapture, extract the base's `backend/app/web` using
`git archive "$base" backend/app/web` into scratch. Pass the extracted absolute
web directory to `browser_session(tmp_path, web=...)` and use `snapshot(page,
route)` for both `VIEWPORTS` and both entries in `READY`.

## Commands and rollback

```bash
browser="$(cd ../.opencode/browser && pwd)"
export PATH="$PWD/.venv/bin:$browser:$PATH"
export LD_LIBRARY_PATH="$browser/lib:$browser/lib/nss"
export FONTCONFIG_PATH="$browser/fonts"
node --input-type=module --check < backend/app/web/app.js
pytest tests/m501 tests/m499 tests/m306 tests/m367 tests/m368 tests/m369 tests/m176 tests/m157 tests/m173 -q
bash scripts/check.sh
```

Candidate trees and four screenshots are written to `/tmp/opencode/lifesim-r3/`,
never tracked. To roll back, revert the R3 change as a unit (shell/CSS, updated
excerpt boundaries, migrated m306 and added m501 tests). No schema, state or
config rollback is needed.
