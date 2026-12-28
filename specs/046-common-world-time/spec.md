# Common world time: returning and recovering commands (PR-2B)

The simulation and its journal, not the browser, determine what happened while
the player was away. A missing command response does not imply a failed command.

Command keys and recovery metadata are stored synchronously by world, owner,
and character before dispatch. PR-2B uses localStorage instead of the preferred
IndexedDB: awaiting an IndexedDB commit delayed legacy command dispatch and
stalled when the browser test clock was paused. Storage denial limits recovery
to the current tab and is visible to the player. No drafts, command payloads,
receipt contents, or credentials are persisted.

## Interface and rules

* `GET /characters/{cid}/commands/{key}` is scoped and not cacheable. It returns
  `{state:"committed",http_status,result,game_timestamp,event_cursor}` or
  `404 {"detail":"COMMAND_NOT_FOUND"}`. This cursor is not a feed cursor.
* `GET /characters/{cid}/return-summary` returns
  `{state,boundary,through,next,has_more,game_timestamp,hero:{alive,location},
  tasks:{active,planned,completed},events}`. The boundary is `acknowledged_snapshot`;
  states are `first`, `empty`, `returned`, and `incomplete`. The first request
  lets the server select the stored checkpoint or zero (an explicit zero would
  hide `first`). Continuations use `since=next` and the original `through`.
* `POST /characters/{cid}/return-checkpoint` takes `{event_id}` and returns
  `{event_id,game_timestamp}`. It advances monotonically and rejects cursors
  beyond the journal with 422. Only a complete, rendered OFF snapshot may be
  acknowledged. ON keeps the existing presence join summary and never uses
  the separate summary/checkpoint path.
* Following the event log or active-task link dismisses the OFF summary and
  restores focus before navigation; ON keeps its existing navigation behavior.
  The task link is not offered if the hero has died.

## Registry exemptions

* **Partnership declaration** (`POST /characters/{target_id}/partnership`):
  `Partnership` in `backend/app/db/models.py` has a unique canonical pair and
  unique per-character indexes on each side. The route checks both characters
  and commits the partnership and its events in one transaction;
  `backend/app/social/roles.py` derives the singleton role from that row.
  Replaying the same POST cannot create another partnership or apply its
  events twice. This is DB-level idempotence, not a replay of the HTTP result.
* **Desire save** (`POST /characters/{cid}/desire`): `post_desire` in
  `backend/app/api/app.py` documents creation or replacement of the one active
  desire. Repeating the same accepted intent converges on the same active
  desire state, though it can create a replacement row.

Neither optional-tier endpoint was covered by PR-2A receipt wrapping. Routing
them through the client registry would imply recovery that does not exist:
receipt lookup would return 404. If a future backend change wraps either
endpoint, route its client calls through the registry then.

## Known limitations

* Legacy counter allocation in localStorage is not atomic across tabs. Two
  tabs can mint the same legacy key. The server replays the stored result for
  the same key and intent; for the same key and a different intent it returns
  a visible `409 COMMAND_CONFLICT`. Neither case applies the command twice.
  UUID-keyed commands do not use this counter.
* If storage becomes unavailable exactly during an account switch, the
  degraded-storage notice may be suppressed to avoid showing it in the new
  session. In-memory recovery still works while the owning session is active;
  teardown clears that session's memory-only entries.

```gherkin
Feature: Returning to the common world
  Scenario: Response lost after commit
    Given the browser recorded the command key before sending and the server committed
    When the authenticated player reloads
    Then the browser looks up that key and does not send the command again

  Scenario: Several return signals overlap
    Given a return read is in flight
    When the tab becomes visible and reconnects
    Then the signals share the same recovery run and no commands are replayed

  Scenario Outline: An OFF summary describes only verified facts
    Given the return snapshot is <state>
    When the summary is shown
    Then it shows <facts>
    Examples:
      | state      | facts                                           |
      | first      | current facts without claims about history      |
      | empty      | no relevant changes and current facts           |
      | returned   | server events and completed tasks               |
      | incomplete | that some history could not be verified         |

  Scenario: Rendering fails
    Given the server returned a complete snapshot
    When the browser cannot render it
    Then the checkpoint remains unchanged

  Scenario: Double submit
    Given a command submission is in flight
    When the player activates the same control again
    Then only one command and one idempotency key reach the server

  Scenario: Presence is off
    Given the world has disabled presence authority
    When the authenticated player enters, returns or submits a command
    Then the browser sends no presence requests
```
