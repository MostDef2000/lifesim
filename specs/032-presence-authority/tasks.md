# 032 — Tasks: presence/authority (#399), PR1–PR4

**Статус:** `PR1 done`; `PR2 done` (merged PR #426: head `4b0c52e3248aa9b426f073f0c2f2250b980f5955` → merge `71f6e49b9d3016d588f913f7f8fd630a58ad9a0a`); PR3–PR4 `pending`/`blocked`; #399 остаётся открытым. PR1: база `b812c2d6ba294121d597096f33561dc11734c28b`, PR #424 → `d6871e2ee97b56e93db38a169cfd7c7f0015ea2d`. PR2: база `19d8b20f407ec7001a41dcee354a37c2a0062e7e`, ветка `feat/399-presence-lease`.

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

## PR3 — арбитр и engine-интеграция за флагом (pending)

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| P3-01 | B3-проход: indirect/bulk-аудит до включения арбитра | `blocked` (B3) | A07 |
| P3-02 | RED: порядок, takeover, BUSY/NOT_INTERRUPTIBLE, retry, stale LLM | `pending` | A01, A03–A06 |
| P3-03 | `actions/arbiter.py` + authority-check в `enqueue/activate` | `pending` | A01, A03 |
| P3-04 | Убрать прямой `STARTED` из `ai/worker.py`; нормализация B4 | `blocked` (B4) | A07 |
| P3-05 | Guard'ы `/actions`, `/scene/act`, `/travel/plan`, `/build`; legacy `/control` → `LEGACY_CONTROL_REMOVED` | `pending` | A05, A07 |
| P3-06 | Death/admin/disable: revoke lease, UNAVAILABLE, синхронизация цепочек | `pending` | A08 (частично) |
| P3-07 | Регресс-пины + полный гейт + review/CI/merge | `pending` | E01 |

## PR4 — actor routes, клиент, cutover-репетиция (pending)

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| P4-01 | B1/B2-решение: session-id/реестр или account-wide отзыв; durable runtime generation | `blocked` (B1, B2) | A08, R01 |
| P4-02 | RED: presence API, старый/новый клиент, cutover on→off | `pending` | A02, E02, R01 |
| P4-03 | `api/presence_routes.py`: join/heartbeat/leave, authority в read model, error codes | `pending` | A02, A08 |
| P4-04 | `web/app.js`: heartbeat 10 s, reconnect без replay, статус связи | `pending` | A02, E02 |
| P4-05 | Cutover-репетиция flag on→off на fixture-БД, dump diff | `pending` | R01 |
| P4-06 | Полный гейт + review/CI; production cutover — отдельный lane-гейт | `pending` | R01 |

## Verification (точные команды)

```bash
# PR1 фокус
uv run pytest -q -rs tests/m399/test_writer_inventory.py
uv run ruff check tests/m399/test_writer_inventory.py

# PR2 фокус (lease/receipt/race + migration/dormant + schema-пины)
uv run pytest -q tests/m399/test_lease_service.py tests/m399/test_command_receipts.py tests/m399/test_lease_races.py
uv run pytest -q tests/m399/test_presence_migration.py tests/m399/test_dormant_boundary.py
uv run pytest -q tests/m399 tests/db/test_bootstrap.py tests/m186/test_partnership.py
uv run python -m compileall -q backend/app/presence
uv run ruff check backend/app/presence tests/m399
python -m app.presence.backfill --db PATH --dry-run
python -m app.presence.backfill --db PATH --apply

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
| 3–4 | всё | `pending`/`blocked` |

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
