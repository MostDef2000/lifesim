# R4 (#502): session-controller acceptance matrix

`backend/app/web/session-controller.js` is the ONE session-owned owner of the
live-event transport (WS connect/hello/reconnect, 5s REST poll, cursor, boot
replay gate, dedupe, the registered poll flight and committed batches). The
entry (`app.js`) keeps thin adapters: the `worldFeedController` binding, the
callable `pollEvents()` adapter, the view listeners, and the app-level
callbacks (`refreshSnapshot`, `onCommittedEvents`, `onConnectionChange`,
`onReconnect`). The controller never submits commands.

```gherkin
Feature: One session owner for transport, subscriptions and privacy
  Scenario: 20 navigation cycles keep the resource envelope bounded
    Given a booted world session
    When the player cycles map -> place -> chat (local tab) -> inventory -> map 20 times
    Then exactly one poll interval exists, its id never changes,
    And at most one WebSocket was ever concurrently open,
    And the resource envelope after the last cycle equals the first cycle

  Scenario: Logout tears everything down
    Given a booted session with an active local-chat channel
    When the session is torn down
    Then zero intervals remain, the socket is closed and null, no new socket opens on timer advance,
    And the feed/cursor/replay gate are reset

  Scenario: An interrupted command after backend commit recovers with one record
    Given the action POST fails with 500 after the backend committed
    When the player retries the same action
    Then the client verifies the receipt by key (one GET) and reuses its result,
    And exactly one POST was sent, one durable receipt row exists and survives teardown

  Scenario: Intra-batch duplicate event IDs publish once (REST + WS)
    Given a WS batch and a REST batch each carry duplicate IDs
    Then each accepted ID is published exactly once and buffered once

  Scenario Outline: A late read response cannot mutate or deauth the new session
    Given a controller-owned <stage> GET is held
    When the session is replaced and the held response lands late with <status>
    Then the new session's identity/private state is not mutated (200)
    And the new session is not deauthenticated (401)

  Scenario: Hero switch clears private state
    Given hero 1 has chat/dialogue/local-chat drafts, a shop confirmation, sell drafts, tasks, world/catalog
    When the session resets for hero 2
    Then no old private state is stored and re-opening chat for hero 2 shows none of it

  Scenario: Open-menu time advances via the existing refresh
    When the authoritative /world timestamp advances and the poll runs
    Then the clock updates without another interval; an older timestamp never regresses it

  Scenario: The token-only poll path works without AbortController
    Given AbortController is unavailable
    When a poll runs and a later stale response resolves after teardown
    Then the current poll commits and the stale response is discarded by the token

  Scenario: Presence authority is disabled (flags OFF)
    When the player navigates and polls
    Then zero /presence/* requests and no heartbeat interval exist
```

Read stages covered by the late-response scenarios: `characters`, `world`,
`locations`, `weather`, `tasks` (every controller-owned GET carries private
flight metadata + optional AbortSignal; currency is checked before any 401
mutation/deauth).

Run from the lifesim root:

```bash
.venv/bin/python -m pytest tests/m489 -q
```
