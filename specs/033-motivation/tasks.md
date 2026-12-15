# 033 — Tasks: motivation (#400/#401), W2-A…W2-E

**Статус:** W2-A…W2-E `done` (реализация смержена): PR #435 → merge `e01fd89df1123b2d801aa628a8f06e9808d1d41b` (2026-12-15), head `1be22ac4c555886e1ee307872e8f176aaf12eeae`, ветка `feat/400-401-motivation` (база `21bab944a778cf2d1eb392dcbf10e89f563e263a`). Статусы обновляются только по observed evidence (команда + SHA + вывод), записанному в этой таблице.

Легенда: `pending` — не начато; `in-progress` — выполняется; `done` — подтверждено observed evidence; `blocked` — внешний блокер. Задача не становится `done` по памяти или по наличию кода в дереве.

## W2-A — spec + schema

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| W2A-01 | `spec.md`/`plan.md`/`tasks.md` этой папки: контракт, границы, Gherkin | `done` | M01–M04 |
| W2A-02 | Аддитивная `CharacterWish` в `backend/app/db/models.py` (игровые минуты, grounded action/params/reason, epoch/revision, dedup key, task/outcome link) | `done` | R9 |
| W2A-03 | Schema-пин (`tests/db/test_bootstrap.py`, партнёрский пин при изменении счётчика) | `done` | R9 |
| W2A-04 | Флаг (дефолт OFF) и пустые настройки cap'ов; dormant-проверка: таблица не читается runtime-путями | `done` | R10, R12 |
| W2A-05 | Focused schema-тесты + полный гейт на head W2-A | `done` | R9 |

## W2-B — acceptance + reconciliation

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| W2B-01 | Lifecycle: proposed → accepted/requested → running → completed/failed/cancelled; deferred/expired/superseded/unavailable с terminal reason | `done` | M03 |
| W2B-02 | Acceptance command: одна сериализованная транзакция, receipt с idempotency key, same-key replay | `done` | M03-R1 |
| W2B-03 | Revalidate epoch/revision/доступности через общий arbiter; BUSY/stale честный отказ без мутации | `done` | M03 |
| W2B-04 | Cooldown 30 игровых минут на dedup key после «Не сейчас»; TTL 60 игровых минут; reconcile по изменению фактов и после reconnect | `done` | M03 |
| W2B-05 | Race-тесты: different-key double accept, accept-vs-defer | `done` | M03-R2, M03-R3 |
| W2B-06 | Reconciliation смерти и ухода: терминальные состояния не воскресают, старые wishes не исполняются при PRESENT→ABSENT | `done` | M04-T1, M02-D1 |

## W2-C — ranker

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| W2C-01 | Чистый Tier-0 ranker: hard feasibility → критические потребности (offline) → bounded score (need/personality/interest/goal/context − cost/risk/repetition) | `done` | M01, M04 |
| W2C-02 | Детерминированный tie-break, версия весов и seed; одинаковый вход → одинаковый выход | `done` | M01 |
| W2C-03 | Общий ranker для offline-решений и online-предложений/предупреждений; online не enqueue'ит | `done` | M02, M04 |
| W2C-04 | Тесты: две личности с одинаковым миром различаются воспроизводимо; ноль goals; предупреждение без перехвата и спама | `done` | M01, M02, M04 |

## W2-D — ingress/consumer/caps

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| W2D-01 | `enqueue_decide` с `task="decide"` и persisted planning marker; bounded очередь | `done` | R11 |
| W2D-02 | `ai/worker.py::run_planning_phase` вне tick-loop; транзакция не удерживается во время inference | `done` | M01-R2, R8 |
| W2D-03 | Claim-token fence: устаревший claim не пишет decision; ровно один decision применяется | `done` | M01-R1 |
| W2D-04 | Оба cap'а: 1 на героя за игровой день и 1 за скользящие 360 игровых минут; fallback при исчерпании | `done` | R12 |
| W2D-05 | Blocked transport: heartbeat/tick не блокируются, терминальный исход с причиной, повтор не спамит | `done` | M01-R2 |
| W2D-06 | Offline survival при LLM off: deterministic fallback выбирает survival-действие | `done` | M04 |

## W2-E — full gate, review, merge

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| W2E-01 | Focused-прогон `tests/m400`, `tests/m401` и смежных регрессов на final head | `done` | M01–M04; focused `tests/m400` 17 passed + `tests/m401` 22 passed; `uv run pytest -q tests/m400 tests/m399` → 199 passed; head `1be22ac4c555886e1ee307872e8f176aaf12eeae` |
| W2E-02 | Полный гейт `bash scripts/check.sh` на final head | `done` | Регресс; `bash scripts/check.sh` → ruff All checks passed; 2310 passed, 2 skipped (Chromium unavailable — browser-only), 13 deselected; 570.92s; head `1be22ac4c555886e1ee307872e8f176aaf12eeae` |
| W2E-03 | `git diff --check`, lint/typecheck по проектным правилам | `done` | Регресс; `git diff --check` → clean; ruff (полный гейт) → All checks passed; head `1be22ac4c555886e1ee307872e8f176aaf12eeae` |
| W2E-04 | Независимый peer review + validator; закрытие всех material findings | `done` | M01–M04; validator APPROVE (no blocking defects); peer review MAJOR (planning consumer not scheduled → caps permanently consumed) fixed via `PlanningConsumer` + RED test, re-check PASS; MINOR stale-claim reaper implemented with RED test; MINOR docs verification command fixed; MINOR-3 flag-OFF/shutdown pins added |
| W2E-05 | CI и merge PR по отдельному допуску; запись base/head/merge SHA и observed evidence | `done` | M01–M04; commits `831d9ff` (W2-A/B), `1be22ac` (W2-C/D incl. reaper + docs command fix); CI на PR #435: gate pass 12m28s (run 49474769613), audit pass, gitleaks pass, slow skipped; merge `e01fd89df1123b2d801aa628a8f06e9808d1d41b` (2026-12-15); #400/#401 closed 2026-12-15 with evidence comments; no data migration, no deploy, no legacy-row rewrite; flag `world.presence_authority_enabled` default OFF |

## Verification (exact commands; observed 2026-12-15 на head `1be22ac4c555886e1ee307872e8f176aaf12eeae`)

```bash
cd lifesim
uv run pytest -q tests/m401              # 22 passed
uv run pytest -q tests/m400 tests/m399   # 199 passed
bash scripts/check.sh                   # ruff All checks passed; 2310 passed, 2 skipped (Chromium unavailable — browser-only), 13 deselected; 570.92s
git diff --check                        # clean
```

Focused `tests/m400`: 17 passed. Evidence-формат для `done`: `команда` → `observed output` → base/head SHA. Без этого задача остаётся `pending`.

## Definition of Done

- [x] Финал diff совпадает с допущенным scope (только разрешённые пути каждого PR).
- [x] Требования M01–M04 и R-сценарии трассируются в тесты.
- [x] Focused и полный гейт зелёные на final head (observed).
- [x] Нет неразрешённых material findings review.
- [x] Нет двух планировщиков, нет data migration, нет deploy, нет UI-реализации, нет rewrite legacy-строк.
- [x] Evidence ledger заполнен командами и выводами, без пересказа.
