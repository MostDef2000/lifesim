# 032 — Plan: presence/authority, четыре последовательных PR

**Статус:** `PR4 done` (merged в main через PR #433). PR1 закрыт PR #424 → `d6871e2`. База PR2 — `19d8b20f407ec7001a41dcee354a37c2a0062e7e`, ветка `feat/399-presence-lease`; PR #426: head `4b0c52e3248aa9b426f073f0c2f2250b980f5955` → merge `71f6e49b9d3016d588f913f7f8fd630a58ad9a0a`. `PR3a done` (merged в main через PR #428: head `f472afd41a06e00d29c5467eb9f20ed711688126` → merge `74646a1fdcf24b62073130fb9e75f253529d12de`). `PR3 done` (merged PR #431: head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` → merge `fdea9819d9683164a14776011a7517a8f37313fe` (2026-12-06)): полный гейт 2192 passed / 2 skipped / 13 deselected, focused 131 passed, CI зелёный на head (run `47618309740`), peer review PASS после F1–F5, validator APPROVE, architect APPROVE; B1/B2/B3 закрыты. PR4 `done` (merged PR #433: head `37ac259877ed40e57dde2dd076ee7da46c62cf30` → merge `ab780256e2fe1804734e26b537c66efa662d1edd` (2026-12-06)): полный гейт 2271 passed / 2 skipped / 13 deselected; focused `tests/m399` 182, `tests/m432` 10, `tests/m370` 13 passed; CI зелёный на head (run `47677856694`); validator APPROVE; architect APPROVE после 5 итераций; peer review PASS после всех фиксов; B4 закрыт аддитивно (без переписывания строк и data migration; нормализация — отдельный гейт); #399 остаётся открытым. Контракт — `spec.md` этой папки и `specs/026-living-personality/spec.md` §3–5/§8/§9; допуск — `specs/030-delivery-roadmap/*` (волна 1). План не разрешает deploy и production-миграцию. Каждый PR — отдельный bounded scope с `commit approved`, RED-first тестами и CI.

## 1. Current Behavior (наблюдено на `b812c2d6`)

- **Presence отсутствует.** Authority выводится из legacy `character.control_mode` (`api/app.py:1240` — 409 при `AUTONOMOUS`); lease/epoch/heartbeat нет. `/auth/logout` только чистит cookie (`api/app.py:374`), токены stateless HMAC с account-wide `gen` (`api/auth.py:28`, `models.py:502`).
- **Задачи пишутся из 12 прямых сайтов** (`spec.md` §5.1; 11 после PR1 + bulk-delete сайт после PR3a): единые ворота `enqueue_task` (`actions/lifecycle.py:21`), плюс три прямых конструктора (`ai/worker.py:139` STARTED, `api/app.py:3314` build, `external/npc_trips.py:84`) и мутации статуса (`activate`, `complete_task`, `fail_task`, `set_control`, `admin_cancel_task`, `admin_disable_user`, `handle_death`).
- **Планировщик один.** `api/ticker.py` — единственный live-writer (flock + шаги game-time, без wall-downtime replay); `simulation/engine.py` двигает фазы.
- **Чтение без задачи:** `GET /world|/locations|/characters|/inventory|/actions/{id}`; market/wear/dialogue/desire пишут свои доменные таблицы и задачу не создают (доказано тестом инвентаря).
- **Legacy-статусы:** `planned/active/completed/failed/cancelled` + `STARTED`; read model (`api/app.py:852`) уже допускает `queued`/`STARTED`.

## 2. Proposed Design (по PR)

### PR1 — контракт и инвентарь (эта ветка)

- Paths: `specs/032-presence-authority/{spec,plan,tasks}.md`, `tests/m399/test_writer_inventory.py`.
- Содержание: канонические состояния/lease/epoch/G/cursor/идемпотентность, матрица прав, коды ошибок, Gherkin A01–A09/E01/E02/R01; исполняемый инвентарь 11 писателей с self-test (12 после PR3a bulk-delete детекции).
- Зависимости: нет (параллельно с #398 завершённым). Acceptance: A07 (частично — инвентарь), контрактная база для A01–A06/A08/A09/E01/E02/R01.
- Migration/rollback: нет. Риск: инвентарь воспримут как runtime-гарантию — ограничения зафиксированы в spec §5.1 и docstring теста.

### PR2 — dormant storage + сериализованный lease-сервис (done, merged PR #426)

- Paths (факт): `backend/app/db/models.py` (+`CharacterPresence`, `CharacterPresenceParticipant`, `CharacterPresenceEvent`, `CharacterTaskAuthority`, `CharacterCommandReceipt` — аддитивно, в конец секции персонажей); новый `backend/app/presence/{__init__,lease}.py`; новый `backend/app/presence/backfill.py` (CLI, dry-run/apply). Тесты (факт): `tests/m399/{test_lease_service,test_lease_races,test_command_receipts,test_presence_migration,test_dormant_boundary}.py` + два schema-пина `tests/db/test_bootstrap.py`, `tests/m186/test_partnership.py` (48→53).
- Содержание: durable lease-строка `(world_id, owner_id, session_generation, runtime_generation, epoch, joined_game_timestamp, event_cursor, last_heartbeat_at, expires_at)` + participant/event/task-authority/receipt таблицы; `join/heartbeat/leave/expire/revoke/invalidate_runtime/get_state` как единственный serialized writer; мутирующие вызовы идут под `with serialized(session):` — `BEGIN IMMEDIATE` до первого чтения, внешний вызывающий коммитит ровно один раз; monotonic/UTC clock с fail-closed; heartbeat 10 s / TTL 45 s включительно; backfill: legacy owner-персонажи без строки → ABSENT/epoch 0/legacy, dry-run по умолчанию, второй прогон `inserted=0`.
- Feature: **dormant** — маршруты/startup/ticker/engine не подключены, флаг не читается; сервис недоступен из API.
- Зависимости: PR1. Допуск: A02 (unit), A09 (TTL/монотоника), часть A08 (явное leave/expiry). Наблюдено ядро: `create_all` создаёт ровно пять таблиц на пред-#399 базе; backfill smoke (dry-run/apply/повтор) — evidence в `tasks.md`; фокусные тесты локально зелёные (94 passed: 76 в `tests/m399` — 59 lease/receipt/race + 12 migration/dormant + 5 inventory — и 18 schema-пинов). Merge (наблюдено): PR #426, head `4b0c52e3248aa9b426f073f0c2f2250b980f5955` → merge commit `71f6e49b9d3016d588f913f7f8fd630a58ad9a0a`; CI `gate`/`gitleaks`/`pip-audit` success на head; validator APPROVE.
- Migration: аддитивные таблицы через `create_all`/idempotent `_ensure_schema` (`checkfirst=True`); backfill CLI `python -m app.presence.backfill --db PATH [--dry-run|--apply]`; rollback — flag off + удаление таблиц на фикстуре; production-прогон — отдельная lane B.
- Риски: SQLite write-lock под конкуренцией; расхождение in-process и DB-clock. Митигация: единственный CAS-апдейт; тест параллельных join/expire (`test_lease_races.py`) и expiry-first heartbeat покрыты локально.

### PR3 — физический арбитр и интеграция engine, flag off

- Paths (вероятные): `backend/app/actions/lifecycle.py` (`enqueue_task`/`activate` проходят authority-check; `fail_task` для takeover), `backend/app/actions/arbiter.py` (новый: order system → completing action → player command/wish → chain → AI), `backend/app/ai/worker.py` (убрать прямой `STARTED`, идти через enqueue или fence), `backend/app/api/app.py` (`/actions`, `/scene/act`, `/travel/plan`, `/build` — authority guard вместо legacy `control_mode` 409), `backend/app/characters/health.py` (death → revoke lease + UNAVAILABLE), `backend/app/external/npc_trips.py` (AI-путь через арбитр), `tests/m399/test_arbiter_*.py`.
- Содержание: takeover-последовательность ABSENT→PRESENT (наступившие границы до G, fence новых AI-шагов, отмена незапущенных, без телепортации); порядок приоритетов; прерывание по типам (IDLE сразу, MOVE/BUY/TRAVEL/CONSTRUCT — BUSY/NOT_INTERRUPTIBLE); идемпотентность команд (key/epoch → тот же outcome); stale LLM-ответ не исполняется; legacy `/control` → `LEGACY_CONTROL_REMOVED` без смены authority.
- Зависимости: PR2. Допуск: A01, A03, A04, A05, A06, A07, E01.
- Migration: нормализация legacy `STARTED`/`queued` → `planned` (аддитивно, dry-run отчёт), правило «неизвестный шаг не активируется». Rollback — flag off возвращает старый путь; статусы не переписываются повторно.
- Риски: изменение поведения существующих тестов/пин; двойной scheduler при включённом flag; потеря цели при takeover. Митигация: flag-gated интеграция, `tests/m67`/`m120`/`characters` в гейте, тест «цель не потеряна».

#### PR3a — caller-owned tick transaction seam + bulk-writer audit (done, merged PR #428)

- Bounded subdivision PR3: только транзакционная граница live-тика и классификация bulk-удалений. Арбитр, authority-guard'ы, нормализация статусов и включение flag — по-прежнему PR3 (`pending` на момент PR3a; на 2026-12-01 арбитр/guard'ы реализованы на ветке `feat/399-pr3-arbiter`, нормализация B4 всё ещё `blocked`); production presence authority **не включена**, presence не импортируется, флаг не читается, маршруты не подключены.
- Paths (факт): `backend/app/api/ticker.py`, `backend/app/simulation/engine.py`, `tests/m399/{test_writer_inventory,test_transaction_boundary,test_bulk_writer_inventory}.py`.
- Поведение: `step_world_live_in_session(session, settings, carry)` в `ticker.py` — реальное тело тика на caller-owned session; сам не создаёт session и не коммитит. `Engine.step(..., *, commit_interval=False)` — keyword-only параметр; при `False` persistence-commit-interval не коммитит изнутри step, дефолт `True` сохраняет legacy-поведение. Legacy `step_world_live` — тонкая обёртка: открывает session, вызывает новое тело, коммитит ровно один раз только на успешном тик-пути (маркер `session.info`); pause и sub-minute no-op остаются без commit.
- Допуск: A07 (bulk-аудит), предпосылка транзакционной границы для A01/A03/A06 (не полное доказательство — takeover/arbiter остаются в PR3).
- Migration/rollback: изменений схемы нет; rollback — вернуть тело тика в обёртку. На выключенную presence-подсистему не влияет.
- Docs follow-up (PR3a) **закрыт** этим docs-изменением: `spec.md` §5.1/таблица/B3 согласованы с исполняемым 12-сайтовым инвентарём (11→12, добавлен `BULK_DELETE api/app.py::_delete_user_cascade` с OPEN PR2 child-cleanup). B3 **не закрыт** на момент PR3a; на 2026-12-01 B3 закрыт account-delete cleanup'ом в PR3.

#### PR3 — flag-gated арбитр (done; merged PR #431: head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` → merge `fdea9819d9683164a14776011a7517a8f37313fe` (2026-12-06))

- Paths (факт ветки): `backend/app/actions/arbiter.py` (новый), `backend/app/actions/lifecycle.py`, `backend/app/ai/worker.py`, `backend/app/api/app.py`, `backend/app/api/ticker.py`, `backend/app/config/config.py`, `backend/app/external/npc_trips.py`, `tests/m399/{test_arbiter,test_authority_runtime,test_account_deletion,test_dormant_boundary}.py`.
- Поведение: флаг `world.presence_authority_enabled` (дефолт `False`). Под флагом `actions/arbiter.py` даёт `validate_authority`/`stamp_authority`; `enqueue_task`/`activate`/`/build` валидируют live PRESENT lease, пишут receipt (`idempotency_key`, replay/конфликт) и fencing-строку; `ai/worker.py` fail-closed (без прямого `STARTED`), `npc_trips` пропускает незаштампованную AI-задачу; `/auth/logout` ротирует account-wide generation и revoke'ит lease (B1); ticker-flock публикует durable runtime generation (B2); account deletion FK-safe по presence-детям (B3). При OFF — legacy-путь без изменений.
- Допуск: A01, A03–A07 (unit), часть A08 (logout rotation); закрытие B1/B2/B3. На момент PR3 оставались: B4 `blocked` (legacy STARTED/`queued` нормализация), legacy `/control` → `LEGACY_CONTROL_REMOVED`, death/admin/disable revoke, PR4/cutover; PR4 (#433) закрыл их (B4 — аддитивно).
- Migration/rollback: новых таблиц нет (используются PR2-таблицы); rollback — флаг OFF. Production-миграция/deploy не выполнялись.
- Evidence (наблюдено): focused `tests/m399` + 2 schema-пина → 131 passed; полный `bash scripts/check.sh` → 2192 passed / 2 skipped / 13 deselected; peer review PASS после F1–F5. Merge: PR #431, head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` → merge `fdea9819d9683164a14776011a7517a8f37313fe` (2026-12-06); CI зелёный на head (run `47618309740`, `conclusion=success`); validator APPROVE; architect APPROVE.

### PR4 — actor routes, совместимость клиента, cutover-репетиция (done; merged PR #433: head `37ac259877ed40e57dde2dd076ee7da46c62cf30` → merge `ab780256e2fe1804734e26b537c66efa662d1edd` (2026-12-06))

- Paths (вероятные): `backend/app/api/presence_routes.py` (новый: `POST /presence/join|heartbeat|leave`, authority в read model), `backend/app/api/app.py` (подключение роутера, удаление legacy mode-guard после флага), `backend/app/web/app.js` (heartbeat 10 s, reconnect без replay mutating-запросов, статус связи), `backend/app/web/style.css` (индикатор связи), `tests/m399/test_presence_api.py`, `tests/m399/test_client_compat.py`, `tests/m399/test_cutover_rehearsal.py`.
- Содержание: join до actionable snapshot; event-cursor сводка из committed-событий; ошибки LEASE_REQUIRED/STALE_EPOCH/BUSY/NOT_INTERRUPTIBLE в UI; старый клиент без lease не получает мутаций и не ломает read model; cutover-репетиция flag on→off на fixture-БД.
- Зависимости: PR3 + решение блокеров B1/B2. Допуск: A02, A08, E02, R01 (и повторный прогон A01/A03/A05 на реальном API).
- Migration/rollback: rehearsal на fixture-БД (dump до/после, `REHEARSAL_DIFF_EMPTY`), rollback = flag off; production cutover — отдельный lane-A/B гейт, не в PR4.
- Риски: разъезд клиента и сервера; logout не отзывает lease (B1); multi-worker epoch (B2). Митигация: контракт ошибок + compatibility-тесты + решение блокеров до cutover.
- Evidence (наблюдено): focused `tests/m399` 182 passed; purchase panel #432 — `tests/m432` 10 passed, `tests/m370` 13 passed; полный `bash scripts/check.sh` → 2271 passed / 2 skipped / 13 deselected; CI зелёный на head (run `47677856694`); validator APPROVE; architect APPROVE после 5 итераций; peer review PASS после всех фиксов. Merge: PR #433, head `37ac259877ed40e57dde2dd076ee7da46c62cf30` → merge `ab780256e2fe1804734e26b537c66efa662d1edd` (2026-12-06); PR #433 также несёт purchase panel #432. Production cutover/миграция/deploy не выполнялись.

## 3. Change Map (сводно)

| Path | PR | Change | Requirement |
|---|---|---|---|
| `specs/032-presence-authority/*` | 1 | контракт, план, задачи | §4–§6 |
| `tests/m399/test_writer_inventory.py` | 1 | статический инвентарь 11 писателей + self-test | §5.1, A07 |
| `tests/m399/test_writer_inventory.py` | 3a | AST-детекция bulk `query(CharacterTask)...delete()`; 12-й сайт `_delete_user_cascade` с OPEN PR2 child-cleanup | §5.1, A07 |
| `backend/app/api/ticker.py` | 3a | `step_world_live_in_session` (caller-owned tick body) + legacy wrapper single commit | §4, §5 |
| `backend/app/simulation/engine.py` | 3a | `Engine.step(commit_interval=)` keyword, default сохраняет legacy-commit | §5 |
| `backend/app/db/models.py` | 2 | пять аддитивных presence/authority таблиц | §4.1, §9.1 |
| `backend/app/presence/{lease,backfill}.py` | 2 | сериализованный lease-сервис + backfill CLI (dormant) | §4.1–4.3, §9 |
| `backend/app/actions/{lifecycle,arbiter}.py` | 3 | authority-check, порядок, takeover | §4, §5 |
| `backend/app/ai/worker.py` | 3 | убрать прямой STARTED | §5.1 |
| `backend/app/api/app.py` | 3–4 | guard'ы, presence-роутер, read model | §5, §6 |
| `backend/app/characters/health.py` | 3 | death → revoke/UNAVAILABLE | §4 |
| `backend/app/external/npc_trips.py` | 3 | AI-путь через арбитр | §5 |
| `backend/app/web/{app.js,style.css}` | 4 | heartbeat, reconnect, статус связи | §4.1, §7 |

Вне change map: `control_mode` как новый выбор, UI-режимы, downtime catch-up, #400/#401, production-миграция/deploy.

## 4. Риски (сводно)

| Риск | Вероятность | Влияние | Митигация |
|---|---|---|---|
| Инвентарь принимают за runtime-гарантию | высокая | среднее | явные ограничения в spec §5.1 и docstring; B3-проход закрыт account-delete cleanup'ом в PR3; остаточные ограничения — §5.1 |
| Гонка tick/join/команда на SQLite | средняя | высокое | один CAS-writer, транзакция на boundary, тест параллельных join/expire |
| Двойной scheduler при включении flag | средняя | высокое | flag переключает, не сосуществует; тест «ровно один путь» |
| Потеря цели/цепочки при takeover | средняя | высокое | dependent chain settle, тест A06 |
| Legacy STARTED активируется как неизвестный шаг | средняя | высокое | нормализация + fail closed, A07 |
| Logout не отзывает lease (B1) | закрыт PR3 | — | account-wide rotation + revoke под флагом (A08 logout покрыт) |
| Multi-worker epoch (B2) | закрыт PR3 | — | ticker-flock владелец публикует durable generation, второй worker read-only |
| Регресс существующих пин-тестов | средняя | среднее | flag off по умолчанию, регресс-команды в каждом PR |

## 5. Неразрешённые блокеры (вход, не выход)

- **B1 — per-login logout vs account-wide generation — закрыт (PR3).** Принято account-wide rotation: под флагом `/auth/logout` ротирует `user.session_generation` и revoke'ит все lease владельца в одной serialized-транзакции; legacy stateless logout при OFF сохранён.
- **B2 — владелец runtime-generation при нескольких API workers — закрыт (PR3).** Durable `character_presence.runtime_generation` + ticker-flock: только владелец lock публикует новую generation и инвалидирует прежние; второй worker read-only и не инвалидирует. Restart-инвалидация и stale-epoch атомарны.
- **B3 — полный аудит indirect/bulk-записей — закрыт для PR3.** Account-delete (`api/app.py::_delete_user_cascade`) FK-safe: presence/participants/events/task-authority/receipts чистятся до bulk-delete `CharacterTask`. Остаточные ограничения покрытия (ORM hooks, raw SQL иной формы, aliased/indirect deletes, скрипты/миграции, будущие #400/#401) остаются задокументированными в `spec.md` §5.1; flag-gated арбитр они не блокируют.
- **B4 — legacy STARTED/`queued` нормализация — закрыт аддитивно (PR4).** `ai/worker.py` под флагом ON не пишет `STARTED`, legacy OFF сохранён. PR4 (#433) закрыл B4 без переписывания строк и data migration: legacy `STARTED`/`queued` видимы в read model, помечены `legacy`, non-actionable под флагом; нормализация данных остаётся отдельным гейтом.

## 6. Test Design

- PR1: `uv run pytest -q -rs tests/m399/test_writer_inventory.py` (5 тестов: exact inventory, declaration, status contract, indirect modules, self-test); `uv run ruff check tests/m399/test_writer_inventory.py`; `git diff --check`.
- PR2: unit lease (renew не меняет epoch, expiry включительно, monotonic, stale epoch, authority-bound receipts, session-generation fence), concurrency (параллельные join/expire), migration дважды (`inserted=0`), dormant boundary. **Наблюдено:** `tests/m399` + два schema-пина → 94 passed (59 lease/receipt/race + 12 migration/dormant); полный `bash scripts/check.sh` → 2155 passed, 2 skipped, 13 deselected; final independent peer review → PASS после двух последних фиксов; CI `gate`/`gitleaks`/`pip-audit` success на head PR #426; validator APPROVE; merge `71f6e49b9d3016d588f913f7f8fd630a58ad9a0a` (P2-06 done).
- PR3a (done, merged PR #428): `tests/m399/test_transaction_boundary.py` — real file-backed SQLite + SQLAlchemy-события: один outer commit на persistence-interval, rollback целиком при сбое после step, ordering join/tick по committed clock, legacy wrapper commit, default `Engine.step` commit, pause без commit; `tests/m399/test_bulk_writer_inventory.py` — account-delete классифицирован с OPEN PR2 child-cleanup, rogue bulk delete репортится; `tests/m399/test_writer_inventory.py` обновлён AST-детекцией `query(CharacterTask)...delete()`. **Наблюдено:** PR3a focused (transaction+bulk+inventory) → 15 passed; dormant boundary → 6 passed; `tests/m399` + два schema-пина → 104 passed; ruff/compileall/`git diff --check` чисто; полный `bash scripts/check.sh` → 2165 passed, 2 skipped, 13 deselected; независимый peer review → PASS; CI `gate`/`gitleaks`/`pip-audit` success на head; validator APPROVE; merge PR #428, head `f472afd41a06e00d29c5467eb9f20ed711688126` → merge `74646a1fdcf24b62073130fb9e75f253529d12de`. Deploy и production-миграция — **не выполнялись**; полный PR3 и #399 остаются открытыми.
- PR3 (done, merged PR #431): `tests/m399/test_arbiter.py` (порядок, BUSY/NOT_INTERRUPTIBLE, takeover без телепортации, idempotent retry, stale LLM), `tests/m399/test_authority_runtime.py` (authority gate, receipts, logout rotation, ticker generation), `tests/m399/test_account_deletion.py` (FK-safe account delete). **Наблюдено:** focused `tests/m399` + 2 schema-пина → 131 passed; полный `bash scripts/check.sh` → 2192 passed / 2 skipped / 13 deselected; peer review PASS после F1–F5; merge PR #431, head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` → `fdea9819d9683164a14776011a7517a8f37313fe` (2026-12-06); CI зелёный на head (run `47618309740`, `conclusion=success`); validator APPROVE; architect APPROVE. На момент PR3: B4 оставался `blocked`, legacy `/control`, death/admin/disable revoke и PR4 были pending; PR4 (#433) закрыл их (B4 — аддитивно).
- PR4: presence API на реальном TestClient, старый/новый клиент, cutover-репетиция flag on→off, браузерная проверка heartbeat/reconnect.
- Полный гейт каждого PR: `bash scripts/check.sh`; независимый review; CI + protected-action validator перед merge.

## 7. Correct-Course Check

- Четыре serial PR вместо одного: контракт и инвентарь проверяемы без runtime; dormant-хранилище исключает раннюю активацию; arbiter за флагом не ломает текущий main; cutover отдельно и обратим.
- Инвентарь тестом, а не списком в markdown: новый писатель роняет CI, а не остаётся незамеченным.
- Durable lease в БД, а не in-memory: переживает restart и не зависит от числа API workers (при закрытии B2).
- Legacy `control_mode` не переиспользуется как новый выбор: миграция выводит presence из фактов, а не из ручного режима.
