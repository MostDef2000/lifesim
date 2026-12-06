# 032 — Tasks: presence/authority (#399), PR1–PR4

**Статус:** `PR1 done`; `PR2 done` (merged PR #426: head `4b0c52e3248aa9b426f073f0c2f2250b980f5955` → merge `71f6e49b9d3016d588f913f7f8fd630a58ad9a0a`); `PR3a done` (merged PR #428: head `f472afd41a06e00d29c5467eb9f20ed711688126` → merge `74646a1fdcf24b62073130fb9e75f253529d12de`); `PR3 done` (merged PR #431: head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` → merge `fdea9819d9683164a14776011a7517a8f37313fe` (2026-12-06)): полный гейт 2192 passed / 2 skipped / 13 deselected; focused `tests/m399` + 2 schema-пина → 131 passed; CI зелёный на head (run `47618309740`); peer review PASS после F1–F5; validator APPROVE; architect APPROVE; B1/B2/B3 закрыты. PR4 `done` (merged PR #433: head `37ac259877ed40e57dde2dd076ee7da46c62cf30` → merge `ab780256e2fe1804734e26b537c66efa662d1edd` (2026-12-06)): полный гейт 2271 passed / 2 skipped / 13 deselected; focused `tests/m399` 182, `tests/m432` 10, `tests/m370` 13 passed; CI зелёный на head (run `47677856694`); validator APPROVE; architect APPROVE после 5 итераций; peer review PASS после всех фиксов; B4 закрыт аддитивно (без переписывания строк и data migration; нормализация — отдельный гейт); #399 остаётся открытым. PR3a: база `ad0d506648757c0a746e0c9738329584e9a5f50e`, ветка `feat/399-pr3a-tick-transaction`. PR1: база `b812c2d6ba294121d597096f33561dc11734c28b`, PR #424 → `d6871e2ee97b56e93db38a169cfd7c7f0015ea2d`. PR2: база `19d8b20f407ec7001a41dcee354a37c2a0062e7e`, ветка `feat/399-presence-lease`.

Легенда: `pending` — не начато; `in-progress` — выполняется; `done` — подтверждено observed evidence (команда + base/head SHA + вывод); `blocked` — внешний блокер. Задача не становится `done` по памяти. PR1 закрывается только после инвентарного теста, полного гейта, независимого review и CI/merge evidence.

## PR1 — контракт и инвентарь писателей (done)

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| P1-01 | `spec.md`: состояния, lease/heartbeat/epoch/runtime-generation/G/cursor, идемпотентность, матрица прав, коды, Gherkin | `done` | A01–A09, E01/E02, R01 (контракт) |
| P1-02 | `plan.md`: четыре serial PR, пути, зависимости, риски, блокеры B1–B4 | `done` | R01 |
| P1-03 | Инвентарь: 11 прямых сайтов + косвенные пути + ограничения | `done` | A07 |
| P1-04 | `tests/m399/test_writer_inventory.py`: exact inventory, declaration, status contract, indirect modules, self-test | `done` | A07 |
| P1-05 | Фокусный прогон + ruff на PR1-артефактах | `done` | A07 |
| P1-06 | Полный гейт `bash scripts/check.sh` на final head | `done` | A07, регресс | `2084 passed, 2 skipped, 13 deselected` |
| P1-07 | Независимый review, CI `gate`/`gitleaks`/`pip-audit`, protected-action validator | `done` | A07 | peer PASS; CI #424 зелёный после rerun флейка; validator APPROVE |
| P1-08 | Merge PR1 и evidence ledger (base/head SHA) | `done` | R01 | PR #424 → `d6871e2ee97b56e93db38a169cfd7c7f0015ea2d` |

## PR2 — dormant storage + lease-сервис (done; merged PR #426)

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| P2-01 | RED: lease unit/concurrency/migration/dormant тесты | `done` — `tests/m399/{test_lease_service,test_lease_races,test_presence_migration,test_dormant_boundary}.py` написаны и зелёные | A02, A09 |
| P2-02 | Пять аддитивных таблиц (`CharacterPresence`, `CharacterPresenceParticipant`, `CharacterPresenceEvent`, `CharacterTaskAuthority`, `CharacterCommandReceipt`) в `db/models.py` | `done` — код в дереве, `create_all`/`checkfirst` наблюдаем; schema-пины 48→53 | A02 |
| P2-03 | `presence/lease.py`: join/heartbeat/leave/expire/revoke/invalidate_runtime, CAS по epoch, monotonic/UTC deadline, `BEGIN IMMEDIATE`+внешний commit, authority-bound `put/get_receipt` | `done` — код + 59 lease/receipt/race тестов зелёные | A02, A09 |
| P2-04 | `presence/backfill.py`: legacy owner → ABSENT/epoch 0/legacy, dry-run default, повторный apply `inserted=0` | `done` — код + migration/backfill тесты зелёные | A08 (частично) |
| P2-05 | Dormant-проверка: сервис/CLI не подключены к startup/API/ticker/engine, флаг не читается | `done` — `test_dormant_boundary.py` зелёный | R01 |
| P2-06 | Регресс + полный гейт + review/CI/merge | `done` — полный `bash scripts/check.sh` → 2155 passed, 2 skipped, 13 deselected; final peer review PASS после двух последних фиксов; CI `gate`/`gitleaks`/`pip-audit` success на head `4b0c52e`; validator APPROVE; merge PR #426 → `71f6e49b9d3016d588f913f7f8fd630a58ad9a0a` | A02, A09 |

## PR3a — caller-owned tick transaction seam + bulk-writer audit (done; merged PR #428)

Bounded subdivision PR3. Арбитр, authority-guard'ы, нормализация B4 и включение flag остаются в PR3 (`pending` на момент PR3a; на 2026-12-01 арбитр/guard'ы реализованы на ветке `feat/399-pr3-arbiter`, B4 всё ещё `blocked`); production presence authority не включена.

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| P3a-01 | RED/acceptance: caller-owned tick transaction boundary (`tests/m399/test_transaction_boundary.py`) на real file-backed SQLite + SQLAlchemy events | `done` | A07; предпосылка A01/A03/A06 |
| P3a-02 | `step_world_live_in_session` (caller-owned tick body) + `Engine.step(commit_interval=False)` keyword (дефолт сохраняет legacy) + legacy wrapper single commit | `done` | A07 |
| P3a-03 | Bulk-delete AST-детекция в `test_writer_inventory.py` + `test_bulk_writer_inventory.py`; `_delete_user_cascade` классифицирован `BULK_DELETE` с **OPEN** PR2 child-cleanup | `done` | A07 (на момент PR3a; B3 закрыт в PR3) |
| P3a-04 | Focused evidence: PR3a focused → 15 passed; dormant boundary → 6 passed; `tests/m399`+schema-пины → 104 passed; ruff/compileall/diff-check чисто | `done` (observed) | A07 |
| P3a-05 | Полный `bash scripts/check.sh`, peer review, CI, merge | `done` — полный гейт 2165 passed / 2 skipped / 13 deselected; peer review PASS; CI `gate`/`gitleaks`/`pip-audit` success на head; validator APPROVE; merge PR #428 head `f472afd41a06e00d29c5467eb9f20ed711688126` → `74646a1fdcf24b62073130fb9e75f253529d12de` | E01 |

## PR3 — арбитр и engine-интеграция за флагом (done; merged PR #431: head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` → merge `fdea9819d9683164a14776011a7517a8f37313fe` (2026-12-06))

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| P3-01 | B3-проход: indirect/bulk-аудит до включения арбитра | `done` — account-delete cleanup: `_delete_user_cascade` стал FK-safe по presence/task-authority children (B3 закрыт для PR3) | A07 |
| P3-02 | RED: порядок, takeover, BUSY/NOT_INTERRUPTIBLE, retry, stale LLM | `done` — `tests/m399/{test_arbiter,test_authority_runtime,test_account_deletion}.py` написаны и зелёные | A01, A03–A06 |
| P3-03 | `actions/arbiter.py` + authority-check в `enqueue/activate` | `done` — `actions/arbiter.py` (`flag_enabled`, `validate_authority`, `stamp_authority`); gate в `enqueue_task`/`activate`/`/build`, receipt-идемпотентность | A01, A03 |
| P3-04 | Убрать прямой `STARTED` из `ai/worker.py`; нормализация B4 | `blocked` (B4) — под флагом ON worker fail-closed (STARTED не пишется), legacy OFF сохранён; миграция/нормализация статусов pending | A07 |
| P3-05 | Guard'ы `/actions`, `/scene/act`, `/travel/plan`, `/build`; legacy `/control` → `LEGACY_CONTROL_REMOVED` | `in-progress` — `/actions`, `/scene/act`, `/travel/plan` идут через `enqueue_task` gate, `/build` с receipt+stamp; legacy `/control` ещё не переведён в `LEGACY_CONTROL_REMOVED` | A05, A07 |
| P3-06 | Death/admin/disable: revoke lease, UNAVAILABLE, синхронизация цепочек | `pending` — logout-ревокация реализована в B1; death/admin/disable revoke ещё не сделаны | A08 (частично) |
| P3-07 | Регресс-пины + полный гейт + review/CI/merge | `done` — полный гейт 2192 passed / 2 skipped / 13 deselected; focused 131 passed; peer review PASS после F1–F5; CI зелёный на head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` (run `47618309740`, `conclusion=success`); validator APPROVE; architect APPROVE; merge PR #431, head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` → `fdea9819d9683164a14776011a7517a8f37313fe` (2026-12-06) | E01 |

## PR4 — actor routes, клиент, cutover-репетиция (done; merged PR #433: head `37ac259877ed40e57dde2dd076ee7da46c62cf30` → merge `ab780256e2fe1804734e26b537c66efa662d1edd` (2026-12-06))

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| P4-01 | B1/B2-решение: session-id/реестр или account-wide отзыв; durable runtime generation | `done` — B1/B2 закрыты в PR3 (account-wide rotation + ticker-flock durable generation) | A08, R01 |
| P4-02 | RED: presence API, старый/новый клиент, cutover on→off | `done` — `tests/m399/{test_presence_api,test_client_compat,test_cutover_rehearsal,test_command_adapter,test_command_adapter_routes,test_direct_writes,test_revoke_hooks,test_takeover_b4}.py` зелёные | A02, E02, R01 |
| P4-03 | `api/presence_routes.py`: join/heartbeat/leave, authority в read model, error codes | `done` — `backend/app/api/presence_routes.py` (`POST /presence/join`, `/presence/heartbeat`, `/presence/leave`, `GET /presence/{character_id}`) + runtime generation | A02, A08 |
| P4-04 | `web/app.js`: heartbeat 10 s, reconnect без replay, статус связи | `done` — клиентский presence-блок за флагом: heartbeat, reconnect без replay mutating-запросов, индикатор связи | A02, E02 |
| P4-05 | Cutover-репетиция flag on→off на fixture-БД, dump diff | `done` — `tests/m399/test_cutover_rehearsal.py` | R01 |
| P4-06 | Полный гейт + review/CI; production cutover — отдельный lane-гейт | `done` — полный гейт 2271 passed / 2 skipped / 13 deselected; focused m399 182, m432 10, m370 13; CI зелёный на head (run `47677856694`); validator APPROVE; architect APPROVE после 5 итераций; peer PASS после всех фиксов; merge PR #433, head `37ac259877ed40e57dde2dd076ee7da46c62cf30` → `ab780256e2fe1804734e26b537c66efa662d1edd` (2026-12-06); production cutover/миграция/deploy не выполнялись | R01 |

## Verification (точные команды)

```bash
# PR1 фокус
uv run pytest -q -rs tests/m399/test_writer_inventory.py
uv run ruff check tests/m399/test_writer_inventory.py

# PR3a фокус (транзакционная граница + bulk-writer audit)
uv run pytest -q tests/m399/test_transaction_boundary.py tests/m399/test_bulk_writer_inventory.py tests/m399/test_writer_inventory.py
uv run pytest -q tests/m399/test_dormant_boundary.py
uv run pytest -q tests/m399 tests/db/test_bootstrap.py tests/m186/test_partnership.py
uv run ruff check backend/app/api/ticker.py backend/app/simulation/engine.py tests/m399
uv run python -m compileall -q backend/app/api/ticker.py backend/app/simulation/engine.py

# PR2 фокус (lease/receipt/race + migration/dormant + schema-пины)
uv run pytest -q tests/m399/test_lease_service.py tests/m399/test_command_receipts.py tests/m399/test_lease_races.py
uv run pytest -q tests/m399/test_presence_migration.py tests/m399/test_dormant_boundary.py
uv run pytest -q tests/m399 tests/db/test_bootstrap.py tests/m186/test_partnership.py
uv run python -m compileall -q backend/app/presence
uv run ruff check backend/app/presence tests/m399
python -m app.presence.backfill --db PATH --dry-run
python -m app.presence.backfill --db PATH --apply

# PR3 фокус (arbiter/authority runtime + account deletion + schema-пины)
uv run pytest -q tests/m399 tests/db/test_bootstrap.py tests/m186/test_partnership.py
uv run pytest -q tests/m399/test_arbiter.py tests/m399/test_authority_runtime.py tests/m399/test_account_deletion.py
uv run ruff check backend/app/actions backend/app/api/app.py backend/app/api/ticker.py backend/app/ai/worker.py tests/m399

# Регресс (не менять эти тесты)
uv run pytest -q tests/m67 tests/m120 tests/characters

# Полный гейт каждого PR
bash scripts/check.sh

# Гигиена diff и scope
git diff --check
git status --short
```

## Evidence ledger

| PR | Поле | Значение |
|---|---|---|
| 1 | base SHA | `b812c2d6ba294121d597096f33561dc11734c28b` |
| 1 | ветка | `specs/399-presence-inventory` |
| 1 | инвентарь | 11 прямых сайтов, 7 indirect-модулей без писателя, self-test детектирует rogue `CharacterTask(` и `task.status =` |
| 1 | фокус | `tests/m399/test_writer_inventory.py` → 5 passed |
| 1 | lint | `ruff check tests/m399/test_writer_inventory.py` → All checks passed |
| 1 | полный гейт | `bash scripts/check.sh` → 2084 passed, 2 skipped, 13 deselected |
| 1 | review / CI / merge | peer PASS; CI #424 success (gate rerun после Chromium-port флейка); validator APPROVE; merge `d6871e2ee97b56e93db38a169cfd7c7f0015ea2d` |
| 2 | base SHA / ветка | `19d8b20f407ec7001a41dcee354a37c2a0062e7e` / `feat/399-presence-lease` |
| 2 | схема `create_all` (наблюдено) | на fixture-базе с удалёнными пятью таблицами `_ensure_schema` создал ровно 5: `character_presence`, `character_presence_participants`, `character_presence_events`, `character_task_authority`, `character_command_receipts`; data-строк 0 |
| 2 | head SHA / merge | head `4b0c52e3248aa9b426f073f0c2f2250b980f5955`; merge PR #426 → `71f6e49b9d3016d588f913f7f8fd630a58ad9a0a` (2026-11-29) |
| 2 | backfill smoke (наблюдено, ad-hoc fixture) | dry-run: `scanned=3 inserted=2 skipped=1 invalid=0`, 0 строк; apply: 2× `ABSENT/epoch=0/runtime_generation=legacy/updated_at=0` с `owner_id`+`world_id`; повтор apply: `inserted=0`; NPC пропущен; существующая `PRESENT`-строка не изменена |
| 2 | compileall / ruff | `uv run python -m compileall -q backend/app/presence` → OK; `uv run ruff check backend/app/presence tests/m399` → All checks passed |
| 2 | тесты (наблюдено) | `tests/m399` + 2 schema-пина → 94 passed; lease/receipt/race → 59 passed; migration/dormant → 12 passed; `git diff --check` чист |
| 2 | гейт / review / CI / merge | `done` (P2-06): полный `bash scripts/check.sh` → 2155 passed, 2 skipped, 13 deselected; final independent peer review PASS после двух последних фиксов; CI `gate`/`gitleaks`/`pip-audit` success на head; validator APPROVE (CI condition satisfied); merge `71f6e49b9d3016d588f913f7f8fd630a58ad9a0a` |
| 3a | base SHA / ветка | `ad0d506648757c0a746e0c9738329584e9a5f50e` / `feat/399-pr3a-tick-transaction` |
| 3a | поведение | `step_world_live_in_session(session, settings, carry)` — caller-owned tick body, без commit; `Engine.step(..., *, commit_interval=False)` skip persistence-commit, дефолт `True` сохраняет legacy; legacy `step_world_live` коммитит ровно один раз на успешном тик-пути (pause/sub-minute — без commit); presence не импортируется, флаг не читается, маршруты не подключены |
| 3a | bulk-writer audit | `tests/m399/test_writer_inventory.py` AST-детекция `query(CharacterTask)...delete()`; `api/app.py::_delete_user_cascade` классифицирован `BULK_DELETE` с **OPEN** PR2 child-cleanup dependency; B3 не закрыт на момент PR3a (закрыт в PR3 account-delete cleanup'ом) |
| 3a | тесты (наблюдено) | PR3a focused (transaction+bulk+inventory) → 15 passed; dormant boundary → 6 passed; `tests/m399` + 2 schema-пина → 104 passed |
| 3a | lint/compile/diff | `uv run ruff check backend/app/api/ticker.py backend/app/simulation/engine.py tests/m399` → All checks passed; `compileall` OK; `git diff --check` чист |
| 3a | гейт / review / CI / merge | полный `bash scripts/check.sh` → 2165 passed, 2 skipped, 13 deselected; независимый peer review → PASS; CI `gate`/`gitleaks`/`pip-audit` success на head; validator APPROVE; merge PR #428, head `f472afd41a06e00d29c5467eb9f20ed711688126` → `74646a1fdcf24b62073130fb9e75f253529d12de` (out-of-scope follow-up по `spec.md` §5.1/table/B3 **закрыт** docs-изменением: 12-сайтовый инвентарь согласован; B3 не закрыт); deploy и production-миграция **не выполнялись** |
| 3a | head SHA / merge | head `f472afd41a06e00d29c5467eb9f20ed711688126`; merge PR #428 → `74646a1fdcf24b62073130fb9e75f253529d12de` (2026-11-30) |
| 3 | база / ветка | `main` после PR #430/`74646a1`; ветка `feat/399-pr3-arbiter`; head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb`; merge PR #431 → `fdea9819d9683164a14776011a7517a8f37313fe` (2026-12-06) |
| 3 | поведение (наблюдено в diff) | `actions/arbiter.py`: `flag_enabled`/`validate_authority`/`stamp_authority`; `enqueue_task`/`activate` проходят authority-check под флагом, receipt-идемпотентность (`get_receipt`/`put_receipt`), `/build` guard+stamp; `ai/worker.py` под флагом ON fail-closed (legacy STARTED не пишется, OFF сохранён); `npc_trips` пропускает незаштампованную AI-задачу под флагом; флаг `world.presence_authority_enabled` дефолт `False` |
| 3 | B1 (account-wide rotation) | `POST /auth/logout` под флагом ротирует `user.session_generation` и revoke'ит все lease владельца в одной serialized-транзакции; legacy stateless logout при OFF сохранён |
| 3 | B2 (ticker-flock durable generation) | `ticker.start_tick_driver`: только владелец flock публикует свежую durable `runtime_generation` и инвалидирует прежние; второй worker ничего не инвалидирует; флаг ON |
| 3 | B3 (account-delete cleanup) | `_delete_user_cascade` FK-safe: presence/participants/events/task-authority/receipts чистятся до bulk-delete `CharacterTask`; B3 закрыт для PR3 |
| 3 | тесты (наблюдено) | `uv run pytest -q tests/m399 tests/db/test_bootstrap.py tests/m186/test_partnership.py` → 131 passed (113 в `tests/m399` + 18 schema-пинов) |
| 3 | гейт / review / CI / merge | полный `bash scripts/check.sh` → 2192 passed, 2 skipped, 13 deselected; независимый peer review → PASS после F1–F5; CI зелёный на head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` (run `47618309740`, `conclusion=success`); validator APPROVE; architect APPROVE; merge PR #431, head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` → `fdea9819d9683164a14776011a7517a8f37313fe` (2026-12-06) |
| 4 | остаток | B4 закрыт аддитивно (без переписывания строк и data migration); нормализация legacy-статусов, production cutover/migration и deploy остаются отдельными гейтами; PR4 merged (PR #433); #399 OPEN до bookkeeping; deploy/production-миграция не выполнялись |

## Definition of Done (PR3 — flag-gated арбитр; merged PR #431)

- [x] Scope = diff ветки `feat/399-pr3-arbiter` поверх `main`: `backend/app/actions/{arbiter,lifecycle}.py`, `backend/app/ai/worker.py`, `backend/app/api/{app,ticker}.py`, `backend/app/config/config.py`, `backend/app/external/npc_trips.py`, `tests/m399/{test_arbiter,test_authority_runtime,test_account_deletion,test_dormant_boundary}.py`, docs `specs/032-presence-authority/{spec,plan,tasks}.md`.
- [x] Арбитр (`actions/arbiter.py`) и authority-check в `enqueue_task`/`activate`/`/build`; receipt-идемпотентность; всё за флагом `world.presence_authority_enabled` (дефолт `False`).
- [x] `ai/worker.py` под флагом ON не пишет прямой `STARTED`; `npc_trips` не пишет незаштампованную AI-задачу; legacy-поведение при OFF сохранено.
- [x] B1 закрыт: account-wide rotation + revoke всех lease на `/auth/logout` под флагом.
- [x] B2 закрыт: только ticker-flock владелец публикует durable runtime generation и инвалидирует прежние.
- [x] B3 закрыт для PR3: account-delete (`_delete_user_cascade`) FK-safe по presence/task-authority children.
- [x] Focused evidence: `tests/m399` + 2 schema-пина → 131 passed; полный `bash scripts/check.sh` → 2192 passed / 2 skipped / 13 deselected; peer review PASS после F1–F5.
- [ ] На момент PR3: B4 `blocked` (нормализация legacy STARTED/`queued` не сделана); legacy `/control`, death/admin/disable revoke остаются pending; PR4 `pending`.

> Follow-up PR4 (#433, 2026-12-06): B4 закрыт аддитивно (legacy STARTED/`queued` видимы, помечены, non-actionable под флагом; без переписывания строк и data migration); legacy `/control` removal, death/admin/disable revoke и cutover-репетиция выполнены; PR4 merged; нормализация данных остаётся отдельным гейтом.
- [x] Merge выполнен: PR #431, head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` → `fdea9819d9683164a14776011a7517a8f37313fe` (2026-12-06); CI зелёный на head (run `47618309740`, `conclusion=success`); validator APPROVE; architect APPROVE; deploy/production-миграция не выполнялись; #399 OPEN.

## Definition of Done (PR3a — bounded subdivision, merged PR #428)

- [x] Scope = итоговый diff merged PR #428 поверх `ad0d506648757c0a746e0c9738329584e9a5f50e`: `backend/app/api/ticker.py`, `backend/app/simulation/engine.py`, `tests/m399/{test_writer_inventory,test_transaction_boundary,test_bulk_writer_inventory}.py`, docs `specs/032-presence-authority/{plan,tasks}.md`.
- [x] `step_world_live_in_session` caller-owned tick body, без создания session и без commit; `Engine.step(commit_interval=False)` keyword, дефолт `True` сохраняет legacy-commit.
- [x] Legacy `step_world_live` коммитит ровно один раз на успешном тик-пути; pause/sub-minute — без commit; дробный carry сохранён.
- [x] Presence не импортируется, флаг не читается, маршруты не подключены; production presence authority остаётся выключенной.
- [x] Bulk `query(CharacterTask)...delete()` детектируется AST-проходом; `_delete_user_cascade` классифицирован `BULK_DELETE` с OPEN PR2 child-cleanup dependency; B3 **не закрыт** на момент PR3a (закрыт account-delete cleanup'ом в PR3).
- [x] Out-of-scope follow-up (PR3a) **закрыт docs-изменением**: `spec.md` §5.1/таблица/B3 согласованы с исполняемым 12-сайтовым инвентарём — 11→12, добавлен `BULK_DELETE api/app.py::_delete_user_cascade` с OPEN PR2 task-authority/presence FK child-cleanup dependency; B3 остаётся **не закрытым** на момент PR3a (на 2026-12-01 закрыт account-delete cleanup'ом в PR3), полный PR3 `pending` на момент PR3a.
- [x] Focused evidence: 15 / 6 / 104 passed; ruff/compileall/diff-check чисто.
- [x] Полный `bash scripts/check.sh` → 2165 passed / 2 skipped / 13 deselected; независимый peer review → PASS для допущенного PR3a scope (out-of-scope follow-up по `spec.md` §5.1/table/B3 закрыт docs-изменением).
- [x] CI `gate`/`gitleaks`/`pip-audit` success на head; validator APPROVE; merge PR #428, head `f472afd41a06e00d29c5467eb9f20ed711688126` → `74646a1fdcf24b62073130fb9e75f253529d12de`. Deploy и production-миграция **не выполнялись**.
- [x] Полный PR3 (арбитр/guard'ы/B4) и PR4 **не начаты** на момент merge PR3a (на 2026-12-01 арбитр/guard'ы на ветке `feat/399-pr3-arbiter`, B4 `blocked`, PR4 `pending`); #399 остаётся открытым.

## Definition of Done (PR2)

- [x] Согласованный scope = итоговый diff merged PR #426: `backend/app/db/models.py` (пять аддитивных таблиц), `backend/app/presence/{__init__,lease,backfill}.py`, `tests/m399/*` PR2, два schema-пина 48→53, docs `specs/032-presence-authority/*`.
- [x] Фокусные тесты: 94 passed (76 `tests/m399` + 18 schema-пинов); полный гейт 2155 passed / 2 skipped / 13 deselected.
- [x] Независимый peer review PASS; CI `gate`/`gitleaks`/`pip-audit` success на head; validator APPROVE.
- [x] Merge выполнен: head `4b0c52e3248aa9b426f073f0c2f2250b980f5955` → `71f6e49b9d3016d588f913f7f8fd630a58ad9a0a`.
- [x] Сервис остаётся dormant: нет подключения к startup/API/ticker/engine; production-миграция/deploy не выполнялись.
- [x] PR3–PR4 не начаты; #399 остаётся открытым.

## Definition of Done (PR1)

- [x] Согласованный scope = итоговый diff: ровно `specs/032-presence-authority/{spec,plan,tasks}.md` + `tests/m399/test_writer_inventory.py`.
- [x] Контракт содержит состояния, lease/epoch/G/cursor, идемпотентность, матрицу, коды, Gherkin A01–A09/E01/E02/R01.
- [x] Явно зафиксировано: нет user-facing режимов, auth ≠ presence, нет downtime replay, нет dual scheduler, нет production-миграции/deploy в PR1.
- [x] Инвентарь исполняемый: новый неклассифицированный конструктор/мутация падает; self-test доказывает детекцию.
- [x] Ограничения инвентаря записаны в spec §5.1 и docstring теста.
- [x] Блокеры B1–B4 записаны в spec §8 и plan §5.
- [x] `bash scripts/check.sh` зелёный на final head (2084 passed, 2 skipped).
- [x] Независимый review и CI зелёные; merge выполнен оркестратором после `commit approved`.
- [x] PR2–PR4 не начаты; production cutover/deploy явно вне scope.
