# R2 (#500): client module boundary

The current graph is `index.html → app.js → dom.js`. The intended direction for
later splits is entry → session, entry → views → scene, and entry/views/scene
→ shared DOM helpers. `dom.js` imports nothing, reads no game state, and does
not touch browser globals until called. The popup entry stays classic.

The Node VM linker permits only `./dom.js` from the entry and no imports from
the helper. It instruments the in-memory entry for the VM scenarios; Node
tests also import the real helper directly. Browser scenarios serve the exact
production HTML, modules and assets over loopback, stub API replies at fetch,
and keep the WebSocket local. Separately, the production FastAPI route is
checked for status, media type and byte equality. The m383 and m481 CDP
fixtures opt in to served-entry exports; m499 receives the original bytes.

```gherkin
Feature: Load the client as an ES module
  Scenario Outline: An authenticated player opens a game screen directly
    Given the player owns a character
    When the player loads <address> and then reloads the rendered screen
    Then each document boots once with no JavaScript or module errors
    And API request counts match R1 with only dom.js added to static requests

    Examples:
      | address      |
      | /            |
      | /#/inventory |
      | /#/appearance |

  Scenario: A session cannot open a character screen
    Given a visitor is signed out or has no character
    When the visitor opens a character screen directly
    Then the login or character creator renders instead

  Scenario: User text looks like markup
    Given a string contains a markup-looking image tag
    When a DOM helper appends that string
    Then it inserts a text node, not an image element
```

`r1_boot.json` records request multisets from Chromium against an archive of
`73a63e879a4a2538f0839d30d0d6e605c1f5885d:backend/app/web`, using
`browser_boot()` with the same API and WebSocket fixtures. The authenticated
cold and reload records agreed. The no-character case preserves the creator
redirect's already-existing repeated reads; the boot sentinel counts the
entry's hash listener, not these intentional route dispatches.

From the lifesim root:

```bash
browser=/home/mostdef/vibe/projects/ai-playground/.opencode/browser
export PATH="$browser:$PATH"
export LD_LIBRARY_PATH="$browser/lib:$browser/lib/nss"
export FONTCONFIG_PATH="$browser/fonts"

node --experimental-vm-modules --test tests/m500/*.test.mjs
.venv/bin/python -m pytest tests/m500 tests/m499 tests/m307 tests/m441 tests/m481 \
  tests/m383 tests/m439 tests/m440 tests/m453 tests/m304 tests/m305 -q
.venv/bin/python -m pytest tests/m269 tests/m301 tests/m302 tests/m303 tests/m310 \
  tests/m311 tests/m312 tests/m336 tests/m342 tests/m306 tests/m367 tests/m368 tests/m369 \
  tests/m22 tests/m121 tests/m146 tests/m147 tests/m149 tests/m9 -q
bash scripts/check.sh
```
