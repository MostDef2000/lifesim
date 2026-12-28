# tests/m481 — PR-4C (#479) unified 3D navigation

The directory name collides with the existing common-time suite (#481):
`test_common_time.py` and `test_common_time_browser.py` are **untouched** and
keep running alongside the PR-4C files added here:

- `test_world3d_4c.py` — SwiftShader-Chromium browser suite (m479 harness)
  for camera persistence across world → place → conversation, the complete
  gesture set, accessible keyboard selection, card placement (desktop sides +
  mobile docked sheet), disposal on leaving the world section, the 3D
  near-band thoughts anchor, and source pins.
- `world3d_4c.test.mjs` — Node tests for the pure modules extracted by 4C:
  `world3d/camera.js` (state machine, origin save/restore/drop, focusOn cap),
  `world3d/overlay.js` (entity ordering, card side/dock placement),
  `world3d/input.js` (input priority `modal > card > scene`, wheel lens stub).

## Mode split: DOM map (default) vs 3D (?view3d=1)

The 3D stage is **opt-in** (`?view3d=1`). Without the query parameter the
DOM Living Map is the default and is unchanged:

- `tests/m452/test_living_map_wave4.py` and `tests/m453/test_place_map_return.py`
  are DOM-mode pins and remain byte-for-byte untouched. Their behavioural
  contracts hold because no DOM-mode code path was modified.
- The 3D-mode equivalents live in `test_world3d_4c.py`:
  - player marker → hero projection presence (`getViewContext().heroElevation`
    + `world3d-character` label; no `#player-marker` anchoring);
  - thoughts bubble anchored to the hero projection at the near band
    (`.world3d-thoughts` inside `.world3d-host`, fixed HUD on other bands);
  - zoom origin = selected POI ground projection (1px tolerance via
    `projectGround`, wheel zoom-to-cursor);
  - poll/rerender preserves camera + selection (persistent runtime);
  - Place round trip preserves camera (`saveCameraOrigin` / restore only on
    the validated «← Остров» / Escape return; a plain route drops the origin);
  - keyboard selection writes nothing until the explicit «Пойти сюда»
    confirmation (the single existing `moveTo` path; `action_type: "MOVE"`
    literal count in `app.js` stays 1).

With `?view3d=1` the runtime is ONE persistent instance across `#/world`,
`#/location/{id}` and `#/chat` (conversation overlay docks beside the scene,
camera unchanged). Leaving the world section (`#/events`, `#/settings`, …)
disposes it; re-entering mounts a clean instance.

## Gestures (mouse + touch)

Mouse/keyboard: LMB drag pan, LMB click select, RMB drag rotate/tilt, RMB
click / Esc cancel, wheel zoom-to-cursor, arrows pan / +- zoom on focused
canvas, Tab+Enter/Space selection, `?` help dialog (centered modal sheet,
z-index above HUD chrome; closes on Esc/outside click).

Touch: one-finger drag pans, tap selects, two-finger pinch zooms toward the
gesture midpoint (wheel-equivalent), two-finger twist rotates yaw; a click
after a pinch is suppressed. `HELP_ROWS` lists both mouse and touch rows.
Multi-pointer lifecycle (round 3): lifting one finger of a pinch hands the
gesture to the remaining finger as a pan (tap selection disabled); a third
finger ending mid-pinch keeps the pinch alive; the pointers map is empty
after all fingers lift (`getInteractionFrame().pointers`).

## Place view contract (PR-4C review)

- Entry saves the world camera origin (target **and** distance) and dollies
  to the place anchor with the near-band cap: `distance = min(current, 40)`,
  yaw/pitch preserved. The validated «← Остров» return restores the origin
  target + distance; a plain route drops the origin (distance stays 40).
- Diagnostics sit compact in the place stage's top-right corner (mobile
  `bottom: auto`, `max-height: 180px`, compact action buttons); the `?` help
  button moves to the stage top-left so it never lands on diag rows.
- The hero marker in the stage is a compact dark-ink label (`< 44px`).
- Round 3 decision: fixed `.m3-hero` and `.world3d-compass` chrome is
  **hidden** in Place and Conversation views (their info is duplicated in
  `place-context` / chat panels, and fixed positioning inside `ctx-topbar`
  cannot anchor to the stage). World view is unchanged.
- `body.world3d-place-active` / `body.world3d-chat-active` are toggled in
  `applyWorld3dChrome` to scope those rules.

## Conversation chrome (3D dock)

- The dock starts below the top bar (`top: 148px` desktop) and the
  `ctx-topbar` sits above it (`z-index: 5 > 3`); the back link is a 44px
  dark-enamel pill with cream ink, and «Разделы» stays visible and
  hit-testable.
- Round 3 stacking: `.world3d-host` no longer creates a z-index:0 stacking
  context inside the conversation shell, so the help dialog (z-index 40) and
  cards (z-index 7) render above the dock/topbar; `.world3d-diag` is hidden
  in conversation (`body.world3d-chat-active`).
- Mobile sheet: `max-height: 62vh`, chat hero capped to 110px
  (`object-fit: cover`), chat log scrolls inside, composer row is sticky at
  the bottom so input + send are visible without scrolling.

## Lens conflict prep (#491)

No lens internals exist in 4C. `runtime.getInteractionFrame()` (also on the
host debug object `__world3d`) exposes the input priority and the wheel stub:

```json
{ "priority": "scene", "order": ["modal", "card", "scene"],
  "modal": false, "card": false, "scene": true,
  "wheel": { "lensOpen": false, "lensHook": "stub" } }
```

Wheel zoom at the near distance limit is a no-op (`zoom.atLimit === true`);
the lens hook is not wired.
