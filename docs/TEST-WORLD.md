# Demo test world (#488)

A managed, scratch-only demo world for two-profile browser sessions and manual
demos of the entry flow (landing → OIDC → creator → world).

Everything lives under `/tmp/opencode/lifesim-488/test-world/` (ephemeral
scratch, never committed, never the live DB):

- `db/lifesim-test.db` — the managed SQLite test world (WAL files beside it);
- `snapshots/` — snapshot dir passed to the app settings;
- `prepare.lock` — serializes concurrent preparation;
- `serve.json` — written by `--serve` with the bound loopback URLs.

## Launch

```bash
cd lifesim
LIFESIM_DEMO_TEST=1 uv run python scripts/prepare_test_world.py
LIFESIM_DEMO_TEST=1 uv run python scripts/prepare_test_world.py --serve
```

`--serve` prints one machine-readable line and the URLs, then blocks:

```
LIFESIM_488_READY {"app_url": "http://127.0.0.1:PORT", "idp_url": "http://127.0.0.1:PORT2", ...}
App: http://127.0.0.1:PORT
IdP: http://127.0.0.1:PORT2
```

Open the **App** URL, press **«Войти»**, and pick `alice` or `bob` on the
loopback test IdP page (normal OIDC links only — no cookie injection, no
bypass of the app's OIDC/session validation, no admin shortcut).

The test IdP (`scripts/test_idp.py`) is a minimal loopback OIDC provider
compatible with `backend/app/api/oidc.py`: discovery with exact issuer match,
authorization-code + PKCE S256, token form POST, RS256 `id_token` signed with
a per-run RSA key generated in memory (never committed), JWKS, `groups` =
`lifesim`, `email`, `sub` stable per identity (`test-idp-alice`,
`test-idp-bob`). Two identities map to two JIT users on the same world.

## Refusals (before any write)

- `LIFESIM_DEMO_TEST=1` is required in the environment.
- Loopback only (`127.0.0.1`); no public bind option.
- Production config refused (`config/production.yaml`, `require_secret=true`,
  `data/lifesim.db` db path, `cookie_secure=true`).
- Live world id refused (`reineke_001`); only the dedicated test world id
  `reineke_demo_test` is allowed.
- DB path must stay inside the scratch dir (`--db` / `--scratch-dir`
  overrides are accepted only within `/tmp/opencode/lifesim-488/`).
- A pre-existing non-empty DB must carry the test-world identity
  (`worlds.id = reineke_demo_test`, `seed = 1337`); otherwise it is a foreign
  DB and preparation refuses. Zero mutations happen on any refusal.

## First creation vs repeat

First creation (fresh scratch DB):

1. `bootstrap(engine, settings, seed=1337)` once (schema + world + clock);
2. `seed_world` once (base locations, houses, links, organizations, jobs);
3. clock set to the documented morning constant `MORNING_GAME_TS = 480`
   (day 0, 08:00 — Exila `pier_greeting` window, Anna help offer available
   before the 18:00 cutoff);
4. ensures in the same writer transaction: `ensure_offer_facts` (Anna +
   offer crate at the pier), `ensure_entry_segment` (garden → trail →
   station between settlement and pier, bidirectional links, settlement-pier
   shortcut retained), `ensure_exila` (singleton at its schedule state);
5. **no pre-created player heroes** — heroes are created through the normal
   UI/OIDC flow only.

Repeat (existing DB): identity is validated and only missing structural
facts are ensured. The clock, heroes, inventory, positions and NPC state are
NEVER reset. Concurrent preparation is serialized by `prepare.lock`.

The JSON summary on stdout has: `world_id`, `seed`, `game_ts`, `heroes`,
`locations` (`total` + settlement/pier/garden/trail/station ids), `anna`
(presence/identity/location + `help_cutoff_minute` = 1080), `exila_state`,
`crate_count`, `route_reachability` (all five points + per-leg links +
shortcut + BFS reachability), `readiness` and `problems`; `mode` is
`created` or `verified`. Any incoherent fact makes `readiness=false` and the
process exits nonzero.

## Entry segment and NPC availability

`ensure_entry_segment` resolves locations by `(world_id, stable type)`:
`garden` («Огород»), `trail` («Тропа»), `station` («Станция»). An ambiguous
collision (more than one location of the same stable type, or a foreign name
on the segment type) raises a visible error instead of silently picking one.
Coordinates lie on the settlement → pier axis; links are bidirectional
`settlement ↔ garden ↔ trail ↔ station ↔ pier`, the direct settlement ↔ pier
shortcut is retained, and no BFS/house logic changes (the player walks via
explicit waypoint selections).

Anna is the existing DIRECT offer NPC created by `ensure_offer_facts` at the
pier — NOT a new NPC. Her offer availability is derived from the existing
18:00 help cutoff (`HELP_OFFER_CUTOFF_MINUTE = 1080`, `help_cutoff_minute` in
the summary); entering the world never creates offers (dialogue start is the
only materialization point). Exila is the existing singleton/schedule.

## Scenario extension contract (unload / late / rain tasks)

The test world starts from a clean, deterministic baseline; scenario tasks
extend it by adding **scenario data**, never by changing the baseline rules:

- **unload** (Anna help / crate): accept the help offer through the normal
  dialogue flow at the pier; the crate fixture is already ensured
  (`crate_count == 1`). Do not create additional crates by hand — assert the
  fixture identity instead.
- **late** (after the 18:00 cutoff): advance `world_clock.game_timestamp`
  past minute `1080` of the day (e.g. set it to `1080` or use the admin
  clock controls) — the next-event projection on `/world` switches to the
  next boundary and the evening offer path becomes the valid one. Never
  backdate or reset the clock for a repeat preparation.
- **rain** (weather): weather rows are created lazily by the weather phase /
  `/weather` read for the current game day; a scenario may pre-seed the
  day's `weather_state` row (or adjust the day) for its assertions. The
  baseline preparation leaves weather untouched.

All scenario mutations must stay inside the scratch DB, must not rotate the
world identity (id `reineke_demo_test`, seed `1337`), and must not create
player heroes ahead of the OIDC/UI flow.
