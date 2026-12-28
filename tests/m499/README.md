# R1 (#499): game-screen behavior before the client split

Run from the `lifesim` repository root. Node is required for the VM scenarios.
Use the sandbox Chromium library/font paths as well as `PATH`: the older #367
browser test only looks for a browser executable on `PATH`.

```bash
browser=/home/mostdef/vibe/projects/ai-playground/.opencode/browser
export PATH="$browser:$PATH"
export LD_LIBRARY_PATH="$browser/lib:$browser/lib/nss"
export FONTCONFIG_PATH="$browser/fonts"

.venv/bin/python -m pytest tests/m499 tests/m175 tests/m176 tests/m306 \
  tests/m367 tests/m368 tests/m369 tests/m370 tests/m307 -q
.venv/bin/ruff check tests/m499 tests/m175/test_system_states_pins.py \
  tests/m176/test_appearance_screen_pins.py tests/m367/test_inventory_shell.py
git diff --stat HEAD -- backend  # Expected: no output.
```

Recorded on the R1 base with the test changes: **120 passed, 0 skipped**,
Ruff passed, and the backend diff was empty.

## What runs

- **Node VM (`test_screen_behavior.py`):** #307 boots the complete `app.js`
  with simulated DOM, fetch, timers and WebSocket. The #370 map, inventory and
  shell/preview scenarios reuse its canonical locations, character and tasks.
  The R1 variants use separate player and moderator auth replies, a jacket and
  bread, empty inventory, no character, a literal markup-looking item name,
  held reads, 503s and explicit retry clicks. The isolated unavailable-panel
  scenario sets `S.character` to null and enters the view directly; the
  separate no-character boot scenario exercises the router redirect.
- **Chromium (`test_chromium.py`):** #441 serves a fixture HTML document and
  the on-disk production `app.js` and `style.css` over loopback. The page stubs
  API replies at `fetch` and gets a controlled WebSocket hello. Chromium loads
  the scripts, follows real links, types into the prompt and decodes a tiny
  PNG returned by the preview fixture. Runs at 1440×900 and 390×844. This
  does not serve production `index.html` or test backend authorization;
  role assertions check the client's displayed navigation only. #370's
  existing browser commerce tests separately drive the real local API.

```gherkin
Feature: Shared shell and explicit screen actions
  Scenario: A screen read fails while the shared shell stays mounted
    Given the Inventory or Appearance read is held and the loading shell is visible
    When the request fails
    Then the screen offers Retry without automatically sending a second request
    When the player clicks Retry and the request succeeds
    Then the ready screen replaces the failure

  Scenario: A read completes after the player changes screens
    Given a screen read is held
    When the player goes to the map and the old read is delivered
    Then the map stays mounted and the old screen does not repaint

  Scenario: A preview fails after a repeated click
    Given the player has typed a draft and returned to Appearance
    When the player clicks Preview twice before the response
    Then only one POST is sent
    When the preview fails and the player explicitly tries again
    Then the draft is kept and one new preview POST is sent without buying or equipping
```

## Old checks → behavioral coverage

| Old check | Disposition / new oracle | Breakage caught or reason to keep |
|---|---|---|
| m175 whole-file `loadRetryNode` and loading declaration counts | **Replace inventory/appearance portion** with `test_inventory_loading_empty_error_and_explicit_retry` and `test_appearance_loading_empty_error_and_explicit_retry`. Keep the census of 13 outside those views and the External/Admin pins. | Either pilot screen loses loading/retry, retries on its own or fails to recover. The new tests do not cover the other retry sites, including a failed World load. |
| m176 Appearance route/renderer counts and `topbar("#/appearance")` twice | **Replace** with Chromium navigation plus `test_appearance_loading_empty_error_and_explicit_retry`: route, one HUD, one dock, active destination, clock text and no mounted legacy topbar. | Miswired `#/appearance`, missing or duplicated chrome, or a legacy bar left onscreen. The unrelated legacy tab order remains pinned. |
| m176 Appearance read order/count and retry call-site pin | **Replace** with the exact two GETs on entry (character before inventory) in Chromium and retry/read counts in the VM. | Rendering without authoritative reads, reversed/duplicate reads or dead retry. Keep zone, honest-state, auth-reset, chip, wear, CSS, endpoint-wide and cross-link pins where R1 does not exercise all branches. |
| m306 helper excerpt and CSS contrast/token pins | **Keep.** `test_user_supplied_markup_is_rendered_as_text` checks real inventory rendering, not the full helper interface. | Optional headings, status semantics, retry-less errors, text sinks across all helpers, CSS token scope and contrast ratios lack equivalent R1 assertions. |
| m367 `gameSectionNav` call sites and `.world-pill` / `.inv-shell` constructor counts | **Replace** with Chromium DOM counts and dock clicks on the real map and inventory routes. | Missing/duplicate docks or inventory panels, wrong active destination, or navigation that fails to load the destination. Keep the CSS layout assertions. |
| m367 Node and Chromium excerpt bounds | **Keep** the existing harnesses. R1 covers shell/states/rights/stale navigation but not every old assertion. | Live context refresh, unknown location/weather, measured dock bounds and target size, content overlap, keyboard Tab and focus outline are still verified there. |
| m368 inventory JS excerpt | **Keep.** R1 reuses #370's local selection/wear baseline, not the full cards matrix. | Unknown-type details, the zero-price sell draft, sell guard after repaint and stale sell/wear follow-up behavior have no complete R1 equivalent. |
| m369 appearance JS excerpt | **Keep.** R1 overlaps states, role visibility, draft, preview and retry. | The original still checks Admin specifically, the map back link, hero context, a pre-worn wardrobe item and zero reads for unavailable Appearance. |
| m370 | **Reuse unchanged**, no comment-bound JS extraction found. | Keep actual commerce, offline/reconnect retry, arrival, frame races and the rest of the pilot matrix. `MAP_INTENT`, `INVENTORY_LOCAL` and `SHELL_AND_PREVIEW` are shared scenario data, not replacements for m370's broader assertions. |

The retained excerpt suites still depend on source boundaries. The late
preview scenario guards what the *mounted* screen shows, not invisible writes
to a detached DOM node. The VM's immediate retry census is not a long-duration
timer test; #370 covers the reconnect case for move commands.

Outside this work order, m158 and m162 still count all 15 retry sites in
`app.js`, and m121 still pins the dock constructor and route registry in that
file. Those checks can still block moving the implementations in the refactor.
If the split changes the client entry from a classic script, the #307 and
#441 loaders will need to follow the new entry point.

## RED evidence

The production tree was not edited. The scratch copy was made from
`git archive 18f7472c8f248a5d12b46fbed3f9e2d25e577ece` with the current
`tests/m499` overlaid. The same two tests run against the base, each mutation
independently, and the restored copy.

From the scratch root, with `LIFESIM` set to the absolute path of the original
repository, run:

```bash
PYTHONPATH="$PWD/backend" "$LIFESIM/.venv/bin/python" -c \
  'import pytest; from tests.m307 import journey_harness; journey_harness.SCRATCH = "/tmp/opencode/lifesim-r1/red-vm"; raise SystemExit(pytest.main())' \
  -q 'tests/m499/test_screen_behavior.py::test_late_response_cannot_repaint_after_leaving[inventory]' \
  tests/m499/test_screen_behavior.py::test_appearance_draft_survives_and_preview_is_guarded_and_isolated
```

Only the scratch output directory is overridden, to avoid clashing with the
normal suite's VM inputs. The unmutated base and the restored control each
reported `2 passed` (exit 0).

1. In `backend/app/web/app.js`, in `viewInventory` only, delete the first two
   `if (!current()) return;` statements (after the inventory read and before
   `renderInventory(items, listed)`); leave the catch guard intact. A held
   inventory read can now repaint the map route.

   ```text
   >       assert r["late"]["hasWorld"] is True
   E       assert False is True
   FAILED tests/m499/test_screen_behavior.py::test_late_response_cannot_repaint_after_leaving[inventory]
   1 failed, 1 passed in 0.51s
   ```

2. Restore `app.js`, then remove `if (previewBusy) return;  // no double-submit while in flight`
   from `renderAppearance`'s `runPreview`; leave the disabled button
   behavior intact. The VM dispatches both clicks to the handler to test
   the in-flight guard rather than relying on native disabled click suppression.

   ```text
   >       assert r["double"]["postCount"] == 1, "double preview click must be a no-op"
   E       AssertionError: double preview click must be a no-op
   E       assert 2 == 1
   FAILED tests/m499/test_screen_behavior.py::test_appearance_draft_survives_and_preview_is_guarded_and_isolated
   1 failed, 1 passed in 0.51s
   ```

Both mutants exited 1. Full logs: `/tmp/opencode/lifesim-r1/red-stale.txt`
and `/tmp/opencode/lifesim-r1/red-repeat.txt`.

## Rollback

Tests only: revert the test diff. On a clean branch with these changes still
uncommitted, restore only the modified tracked tests:

```bash
git checkout HEAD -- tests/m175/test_system_states_pins.py \
  tests/m176/test_appearance_screen_pins.py tests/m367/test_inventory_shell.py
```

Then remove only the new `tests/m499` files. No backend rollback, data cleanup
or deployment is needed.
