# 033 — Plan: motivation (#400/#401), bounded PR-последовательность W2-A…W2-E

**Статус:** planning document, docs-only. База — `21bab944a778cf2d1eb392dcbf10e89f563e263a`, ветка `feat/400-401-motivation` (HEAD сверен на момент написания). Реализация не объявлена `done`; статусы задач — только из `tasks.md`, и только по observed evidence. Контракт — `spec.md` этой папки и `specs/026-living-personality/spec.md` §6/§9 (M01–M04). Допуск волны 2 — #396, комментарий `7468051203`.

## 1. Current Behavior (наблюдено на базе `21bab944`)

- **Нормативный контракт.** `specs/026-living-personality/spec.md` §6 (строки 88–97) задаёт wishes/goals/planner; §9 (строки 122–125) задаёт M01–M04.
- **Roadmap.** `specs/030-delivery-roadmap/spec.md` §4: волна 2 = «Мотивация + идентичность», #400 → #401, #378 параллельно; в таблице на базе статус `pending` (допуск волны обновляется отдельно, вне allowed paths этой работы).
- **Существующий chooser.** `backend/app/actions/utility.py::choose_action` — детерминированный need-weighted выбор по `ACTION_REGISTRY` с tie-break по порядку registry; вызывает `validate()` до скоринга. Используется `backend/app/actions/lifecycle.py:985,1099`. Это ядро Tier-0, но сейчас оно не содержит personality/interest/goal-термов и возвращает action/params напрямую.
- **Planning ingress.** `backend/app/ai/gateway.py:57::enqueue_decide` уже существует: гейт `settings.llm.enabled` и не более 1 `decide` на героя за игровой день (`_decisions_today`). `backend/app/ai/worker.py:79` обрабатывает `task == "decide"`; `_apply_decision` применяет только `socialize_with` через существующий путь и учитывает `presence_authority_enabled`.
- **Consumer.** `run_planning_phase` на базе отсутствует (grep без совпадений) — это новый off-loop consumer.
- **Authority.** Флаг `presence_authority_enabled` (`backend/app/config/config.py:26`, дефолт `False`) и контракт `specs/032-presence-authority/*` различают `PRESENT`/`ABSENT`; planner обязан их соблюдать.
- **Схема.** `character_wishes` на базе отсутствует (`git show HEAD:backend/app/db/models.py` без совпадений) — аддитивная схема входит в W2-A.

## 2. Proposed Design (по PR)

### W2-A — spec + schema

- **Paths:** `specs/033-motivation/{spec,plan,tasks}.md`; `backend/app/db/models.py` (аддитивная `CharacterWish`); schema-пины по конвенции #399 (`tests/db/test_bootstrap.py`, при необходимости `tests/m186/test_partnership.py`); `tests/m400/` (schema-тесты). Точный набор тестовых файлов фиксируется в work order.
- **Содержание:** таблица по R9/R4: целочисленные игровые границы (`created_game`, `valid_until_game`, cooldown-граница), grounded `action_type`/`params`/`reason`, `source`, `authority_epoch`, `context_revision`, `dedup_key`, связь `task_id`/outcome/terminal reason. Без reader/writer wiring.
- **Feature:** dormant schema. Никакие API/tick/worker пути не читают таблицу до W2-B.
- **Migration/rollback:** аддитивно через `create_all`/idempotent `_ensure_schema` (`checkfirst=True`); data migration отсутствует; rollback — флаг OFF и удаление таблицы на фикстуре. Production-прогон не выполняется.
- **Acceptance:** контрактная база M02/M03/M01/M04; schema-пин зелёный; полный гейт без регресса.

### W2-B — acceptance + reconciliation

- **Paths:** сервис wishes (точный модуль фиксируется в work order), acceptance endpoint/команда, тесты `tests/m400/`.
- **Содержание:** accept/defer/ignore/expire/supersede/unavailable; одна сериализованная транзакция + receipt (idempotency key); revalidate `authority_epoch`/`context_revision`/доступности через общий arbiter; cooldown 30 игровых минут на dedup key; TTL 60 игровых минут; reconcile при изменении фактов, authority/epoch, смерти и уходе; терминальные состояния не воскресают.
- **Acceptance:** M03, M03-R1, M03-R2, M03-R3, M04-T1, M02-D1.

### W2-C — ranker

- **Paths:** чистая функция ранжирования (новый модуль или выделенное ядро `actions/utility.py` — фиксируется в work order), тесты `tests/m400/`.
- **Содержание:** hard feasibility filters → критические потребности (offline) → bounded score R7 с personality/interest/goal/context/cost-термами; версия весов и seed; детерминированный tie-break. Ranker используется и offline-решением, и online-предложением/предупреждением; сам ничего не enqueue'ит и не мутирует.
- **Acceptance:** M01, M01-R2 (fallback-часть), M02, M04.

### W2-D — ingress/consumer/caps

- **Paths:** `backend/app/ai/gateway.py` (`enqueue_decide`, `task="decide"`, planning marker), `backend/app/ai/worker.py` (`run_planning_phase`), конфиг флага/cap'ов при необходимости, тесты `tests/m400/`.
- **Содержание:** persisted planning marker; off-loop consumer; claim-token fence; оба cap'а (1/игровой день + скользящие 360 игровых минут); blocked transport не блокирует tick/heartbeat; deterministic fallback; повторная транзакция revalidate перед записью decision.
- **Acceptance:** M01-R1, M01-R2, caps-сценарии, M04 (offline survival без LLM).

### W2-E — full gate, review, merge

- **Paths:** без новых изменений, кроме исправлений по review.
- **Содержание:** focused-прогоны `tests/m400`, `tests/m401`, полный гейт `bash scripts/check.sh`, `git diff --check`, независимый peer review, validator, CI, merge по отдельному допуску. Evidence с командой и observed output записывается в `tasks.md`.

## 3. Change Map

| Path | PR | Change | Requirement |
|---|---|---|---|
| `specs/033-motivation/{spec,plan,tasks}.md` | W2-A | Новые SDD-артефакты | M01–M04 контракт |
| `backend/app/db/models.py` | W2-A | Аддитивная `CharacterWish` | R9 |
| `tests/db/test_bootstrap.py` (+ schema-пин партнёрства при изменении счётчика) | W2-A | Пин новой таблицы | R9 |
| Сервис wishes (точный модуль — в work order) | W2-B | Lifecycle, acceptance transaction, receipt, reconciliation | R4, R6, R10 |
| Ranker-модуль (точный модуль — в work order) | W2-C | Чистый Tier-0 ranker | R7 |
| `backend/app/ai/gateway.py` | W2-D | `enqueue_decide` + planning marker | R11 |
| `backend/app/ai/worker.py` | W2-D | `run_planning_phase`, claim fence | R8, R11 |
| `backend/app/config/config.py` | W2-A/D | Флаг (имя в work order, дефолт OFF), cap-настройки | R10, R12 |
| `tests/m400/*` | W2-A…D | Focused acceptance/race-тесты | M01–M04, R-сценарии |

## 4. Risk Profile

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Двойной эффект accept (retry/race) | Средняя | Высокий | Одна сериализованная транзакция, receipt, unique-инварианты, M03-R1/R2/R3 |
| Устаревшая authority/context записывает wish или decision | Средняя | Высокий | Revalidate epoch/revision в транзакции; claim-token fence; fail closed |
| LLM блокирует tick/heartbeat | Средняя | Высокий | Off-loop consumer, timeout/бюджет, fallback; M01-R2 |
| Cap превращается в расписание или обходится двумя путями | Средняя | Средний | Единая проверка обоих cap'ов в ingress; тесты дневного и rolling-лимита |
| Два планировщика/двойное исполнение при staged release | Низкая | Высокий | Один флаг переключает old/new, не сосуществование; один scheduler |
| Повреждение legacy semantics Goal/Desire | Низкая | Высокий | Отдельная таблица, без rewrite; player goal не выдаётся за собственное желание |
| Недетерминизм ranker (dict/set order, float) | Средняя | Средний | Версия весов/seed, детерминированный tie-break, воспроизводимый тест двух личностей |
| Wish исполняется при уходе игрока | Низкая | Высокий | Явный reconcile на PRESENT→ABSENT; M02-D1 |

## 5. Test Design

- **Focused:** `tests/m400`, `tests/m401` — lifecycle/acceptance receipt, сериализация и race (same-key, different-key, accept-vs-defer), TTL/cooldown, stale epoch/revision, BUSY, reconciliation, death terminal state, ranker determinism/weights version, cap-тесты, claim reclaim, blocked transport.
- **Integration:** tick + planning request + worker decision + wish proposal в одном сценарии; PRESENT/ABSENT различие; один scheduler.
- **Regression:** полный `bash scripts/check.sh`; существующие тесты goals/desires/presence/worker не ослабляются и не переписываются.
- **Runtime evidence:** API-level приёмка после W2-D; UI-приёмка исключена (волна 3). Evidence фиксируется в `tasks.md` только наблюдаемым выводом.

## 6. Correct-Course Check

- **Один ranker, а не два пути.** Раздельные offline/online алгоритмы разъехались бы по весам и решениям; общая чистая функция даёт M01 и одинаковое объяснение предложения и offline-решения.
- **Собственная таблица wishes, а не reuse `CharacterGoal`/`CharacterDesire`.** 026 прямо запрещает использовать ту же active row; аддитивная таблица сохраняет legacy-историю и не требует migration/rewrite.
- **Acceptance через receipt, а не fire-and-forget.** Двойной accept и retry реального клиента иначе дают две задачи; receipt и сериализация дают exactly-once.
- **Отклонённая альтернатива:** синхронный LLM в tick-loop — нарушает R8 и блокирует мир; отклонён в пользу enqueue + off-loop consumer + fence.
