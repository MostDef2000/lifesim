# 033 — Tasks: motivation (#400/#401), W2-A…W2-E

**Статус:** все задачи `pending`; evidence не получен. База — `21bab944a778cf2d1eb392dcbf10e89f563e263a`, ветка `feat/400-401-motivation` (HEAD сверен). Статусы обновляются только по observed evidence (команда + SHA + вывод), записанному в этой таблице.

Легенда: `pending` — не начато; `in-progress` — выполняется; `done` — подтверждено observed evidence; `blocked` — внешний блокер. Задача не становится `done` по памяти или по наличию кода в дереве.

## W2-A — spec + schema

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| W2A-01 | `spec.md`/`plan.md`/`tasks.md` этой папки: контракт, границы, Gherkin | `pending` | M01–M04 |
| W2A-02 | Аддитивная `CharacterWish` в `backend/app/db/models.py` (игровые минуты, grounded action/params/reason, epoch/revision, dedup key, task/outcome link) | `pending` | R9 |
| W2A-03 | Schema-пин (`tests/db/test_bootstrap.py`, партнёрский пин при изменении счётчика) | `pending` | R9 |
| W2A-04 | Флаг (дефолт OFF) и пустые настройки cap'ов; dormant-проверка: таблица не читается runtime-путями | `pending` | R10, R12 |
| W2A-05 | Focused schema-тесты + полный гейт на head W2-A | `pending` | R9 |

## W2-B — acceptance + reconciliation

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| W2B-01 | Lifecycle: proposed → accepted/requested → running → completed/failed/cancelled; deferred/expired/superseded/unavailable с terminal reason | `pending` | M03 |
| W2B-02 | Acceptance command: одна сериализованная транзакция, receipt с idempotency key, same-key replay | `pending` | M03-R1 |
| W2B-03 | Revalidate epoch/revision/доступности через общий arbiter; BUSY/stale честный отказ без мутации | `pending` | M03 |
| W2B-04 | Cooldown 30 игровых минут на dedup key после «Не сейчас»; TTL 60 игровых минут; reconcile по изменению фактов и после reconnect | `pending` | M03 |
| W2B-05 | Race-тесты: different-key double accept, accept-vs-defer | `pending` | M03-R2, M03-R3 |
| W2B-06 | Reconciliation смерти и ухода: терминальные состояния не воскресают, старые wishes не исполняются при PRESENT→ABSENT | `pending` | M04-T1, M02-D1 |

## W2-C — ranker

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| W2C-01 | Чистый Tier-0 ranker: hard feasibility → критические потребности (offline) → bounded score (need/personality/interest/goal/context − cost/risk/repetition) | `pending` | M01, M04 |
| W2C-02 | Детерминированный tie-break, версия весов и seed; одинаковый вход → одинаковый выход | `pending` | M01 |
| W2C-03 | Общий ranker для offline-решений и online-предложений/предупреждений; online не enqueue'ит | `pending` | M02, M04 |
| W2C-04 | Тесты: две личности с одинаковым миром различаются воспроизводимо; ноль goals; предупреждение без перехвата и спама | `pending` | M01, M02, M04 |

## W2-D — ingress/consumer/caps

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| W2D-01 | `enqueue_decide` с `task="decide"` и persisted planning marker; bounded очередь | `pending` | R11 |
| W2D-02 | `ai/worker.py::run_planning_phase` вне tick-loop; транзакция не удерживается во время inference | `pending` | M01-R2, R8 |
| W2D-03 | Claim-token fence: устаревший claim не пишет decision; ровно один decision применяется | `pending` | M01-R1 |
| W2D-04 | Оба cap'а: 1 на героя за игровой день и 1 за скользящие 360 игровых минут; fallback при исчерпании | `pending` | R12 |
| W2D-05 | Blocked transport: heartbeat/tick не блокируются, терминальный исход с причиной, повтор не спамит | `pending` | M01-R2 |
| W2D-06 | Offline survival при LLM off: deterministic fallback выбирает survival-действие | `pending` | M04 |

## W2-E — full gate, review, merge

| ID | Задача | Статус | Acceptance |
|---|---|---|---|
| W2E-01 | Focused-прогон `tests/m400`, `tests/m401` и смежных регрессов на final head | `pending` | M01–M04 |
| W2E-02 | Полный гейт `bash scripts/check.sh` на final head | `pending` | Регресс |
| W2E-03 | `git diff --check`, lint/typecheck по проектным правилам | `pending` | Регресс |
| W2E-04 | Независимый peer review + validator; закрытие всех material findings | `pending` | M01–M04 |
| W2E-05 | CI и merge PR по отдельному допуску; запись base/head/merge SHA и observed evidence | `pending` | M01–M04 |

## Verification (exact commands; результаты ещё не наблюдались)

```bash
cd lifesim
python -m pytest tests/m400 tests/m401 -q
bash scripts/check.sh
git diff --check
```

Evidence-формат для `done`: `команда` → `observed output` → base/head SHA. Без этого задача остаётся `pending`.

## Definition of Done

- [ ] Финал diff совпадает с допущенным scope (только разрешённые пути каждого PR).
- [ ] Требования M01–M04 и R-сценарии трассируются в тесты.
- [ ] Focused и полный гейт зелёные на final head (observed).
- [ ] Нет неразрешённых material findings review.
- [ ] Нет двух планировщиков, нет data migration, нет deploy, нет UI-реализации, нет rewrite legacy-строк.
- [ ] Evidence ledger заполнен командами и выводами, без пересказа.
