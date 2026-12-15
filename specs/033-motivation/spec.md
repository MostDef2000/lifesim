# 033 — Motivation: wishes/goals (#400) и мотивационный планировщик (#401)

**Статус:** SDD-спека волны 2 (docs-only). Реализация не объявлена завершённой; evidence появится только после исполнения PR-последовательности и будет записан в `tasks.md` с командой и наблюдаемым выводом. Нормативный источник: `specs/026-living-personality/spec.md` §6 (строки 88–97) и acceptance matrix §9, M01–M04 (строки 122–125). Допуск волны 2 зафиксирован владельцем в issue #396, комментарий `7468051203`. Документ не разрешает production-миграцию и deploy и не объявляет код реализованным.

## 1. Outcome

- **#400 (M02/M03):** собственные желания героя отделены от целей игрока. Wish — это предложение с проверяемой причиной и привязкой к доступному кандидату, а не задача и не команда. Принятие/отсрочка/устаревание/двойной accept дают ровно один эффект либо честный отказ, без штрафа послушания.
- **#401 (M01/M04):** мотивационный планировщик с детерминированным Tier-0 fallback и rate cap для опционального LLM. В online планировщик только предлагает и предупреждает; в offline герой живёт самостоятельно. При выключенной или недоступной LLM решение не меняется на случайное: работает детерминированный fallback.

## 2. Scope

- **Included:**
  - Аддитивная таблица `character_wishes`: целочисленные границы в игровых минутах, grounded action/params/reason, authority epoch + context revision, семантический dedup key, связь task/outcome.
  - Flag-gated acceptance command: одна сериализованная транзакция + receipt (idempotency key), повторная валидация доступности/эпохи/контекста.
  - Один чистый Tier-0 ranker, общий для offline-решений и online-предложений/предупреждений.
  - Planning-request ingress `ai/gateway.py::enqueue_decide` с `task="decide"` и persisted planning marker.
  - Off-loop consumer `ai/worker.py::run_planning_phase` и claim-token fence на запись результата.
  - Оба cap'а: не более 1 LLM planning request на героя за игровой день и не более 1 за скользящие 360 игровых минут.
- **Excluded:** data migration; deploy; реализация UI (волна 3); новый user-facing режим; второй планировщик; переписывание legacy-строк; исполнение старых wishes при уходе игрока.
- **Protected boundaries:** существующие строки и семантика `CharacterDesire`/`CharacterGoal`, их история, задачи, authority/presence-контракт `specs/032-presence-authority/`, балансы, инвентарь, место и события не переписываются. Legacy-строки не нормализуются этим скоупом. Один scheduler на героя.

## 3. Requirements

- **R1 (предложение, не исполнение).** Wish не запускает действие сам. Только явная команда владельца и валидированное исполнение создают эффект; запись AI decision не есть фактическое исполнение.
- **R2 (разделение сущностей).** Personality — устойчивые предпочтения; needs — факты движка; player goal — явная необязательная цель игрока (текущая семантика `CharacterDesire`, один активный долгосрочный desire, 0 допустимо); краткосрочная очередь `CharacterGoal` — отдельно; собственные aspirations/wishes героя — отдельно, не в той же active row. Existing `CharacterDesire.source_text` мигрирует по смыслу как player goal, не как собственное желание.
- **R3 (кандидат и идентичность).** Кандидат содержит: actor, action_type/grounded params, source, reason (проверяемые факты, не скрытые мысли других), created_game, valid_until_game, authority_epoch, semantic revision/context token и dedup key. Идентичность цели не привязывается к отформатированному LLM-тексту.
- **R4 (lifecycle).** `proposed → accepted/requested → running → completed/failed/cancelled` со ссылкой на action/task и фактический outcome; ветка `proposed → deferred/expired/superseded/unavailable`. «Не сейчас» скрывает предложение и ставит cooldown 30 игровых минут для того же dedup key, не отменяя потребность и долгосрочное стремление. «Игнорировать» = отсутствие команды. TTL по умолчанию 60 игровых минут; актуальность перепроверяется по изменению фактов раньше TTL. После reconnect старые неподтверждённые заявки не повторяются.
- **R5 (online-видимость).** Один активный bubble, список до 3 актуальных предложений. Обновление на значимом событии или не чаще 15 игровых минут для обычной reevaluation; критический факт допускает немедленное обновление с dedup. Сроки измеряются игровым временем и не истекают из-за pause; authority/epoch устаревает в реальном времени независимо. Deferred wish никогда не запускается сам online.
- **R6 (принятие).** Принятие — явная команда владельца через тот же arbiter с повторной валидацией. Если busy или устарело — честный ответ и доступный вариант без мутации. Желания не блокируют прямую команду игрока. При BUSY/устаревании не создаётся duplicate action.
- **R7 (utility).** Порядок: hard feasibility filters → критические потребности (offline) → score = bounded need + personality affinity + interest affinity + goal relevance + context/memory − cost/risk/repetition; детерминированный tie-break; версия весов и seed. Конкретные коэффициенты принадлежат #401 и проверяемым сценариям, не LLM. Без искусственных расписаний и процентных квот. В online только предложение, не enqueue. Валидатор ограничивает кандидата registry/существующими location/item IDs; интерес без реализованного действия не создаёт результат.
- **R8 (LLM-границы).** Локальная LLM — опциональный Tier 1/2 слой (по Конституции): конфликты целей, интерпретация поручений, необычные события, диалоги. Повседневное планирование и рефлексия о рутине — Tier 0. Используется настроенный локальный транспорт, bounded schemas, timeout/бюджет; запрос не на каждый tick. Default верхнего лимита: 1 запрос на героя за 6 игровых часов (rate cap, не расписание). Очередь и глобальная конкуренция ограничены существующими settings/budgets. Детерминированный fallback немедленно при недоступности. Worker не удерживает транзакцию во время инференса; по ответу — свежая транзакция, revalidate и fence. В prompt нет секретов и приватных данных других игроков.
- **R9 (персистентность).** `character_wishes` добавляется аддитивно; границы времени — целые игровые минуты; хранятся authority epoch, context revision, семантический dedup key и task/outcome link. Схема не выполняет ALTER существующих строк.
- **R10 (acceptance transaction).** Acceptance command выполняется за флагом (имя фиксируется в work order PR W2-A; дефолт OFF) в одной сериализованной транзакции и возвращает receipt с idempotency key. Повтор с тем же ключом возвращает тот же receipt; разные ключи дают ровно один эффект.
- **R11 (ingress/consumer).** `enqueue_decide` создаёт planning request с `task="decide"` и persisted planning marker; `run_planning_phase` исполняется вне tick-loop. Claim-token fence: результат устаревшего claim не записывается. Один decision применяется ровно один раз.
- **R12 (caps).** Оба ограничения действуют одновременно: 1 request на героя за игровой день и 1 за скользящие 360 игровых минут. Исчерпанный cap даёт deterministic fallback, не ошибку и не ожидание.

## 4. Non-Functional Requirements

- **Security:** в LLM-prompt нет секретов и приватных данных других игроков; authority/adminship не расширяются планировщиком; stale epoch/claim fail closed.
- **Reliability:** exactly-once эффект acceptance и decision; терминальные состояния не воскресают после смерти/ухода; повтор запроса идемпотентен.
- **Performance:** инференс не блокирует tick и heartbeat; очередь planning requests ограничена; ranker — чистая функция без I/O к LLM.
- **Operability:** решение хранит причину (reason/terminal_reason) и версию весов; cap и fallback наблюдаемы; флаг позволяет staged release без двух планировщиков.
- **Compatibility:** схема аддитивна; legacy `CharacterGoal`/`CharacterDesire` и их история сохраняют семантику игрока; read model и клиенты не получают новый обязательный режим.

## 5. Acceptance Evidence (план; evidence ещё не получен)

| ID | Чем доказывается | Где фиксируется |
|---|---|---|
| M01 | Focused-тест ranker: две личности, общий мир/seed, воспроизводимо разные решения; LLM off → fallback | `tasks.md` после реализации (команда + observed output) |
| M02 | Тест: conflicting goal/wish не создаёт задачу, goal не изменена, игнор без штрафа; прямая команда не блокируется | `tasks.md` |
| M03 | Тесты accept/defer/TTL/stale/BUSY + race same-key, different-key, accept-vs-defer: ровно один эффект | `tasks.md` |
| M04 | Тесты online warning без enqueue; offline survival при LLM off; терминальное состояние после смерти | `tasks.md` |
| M01-R1 | Тест claim reclaim: decision старого токена отклонён fence'ом | `tasks.md` |
| M01-R2 | Тест blocked transport: tick/heartbeat не блокируются, fallback и терминальный исход | `tasks.md` |
| M02-D1 | Тест ухода: старые wishes не исполняются, offline planner выбирает заново | `tasks.md` |
| Caps | Тесты дневного cap и rolling 360 игровых минут: запрос не отправлен, fallback | `tasks.md` |

Ни одна строка выше не является observed evidence; числа прогонов, SHA head/merge и вывод команд появятся только после реального исполнения.

## 6. Acceptance (Gherkin)

```gherkin
Feature: Мотивация: желания/цели (#400) и планировщик (#401)

  Background:
    Given мир LifeSim с игровым временем в целых игровых минутах
    And герой с personality vector, interests и доступным каталогом действий

  Rule: M02 — желание не подменяет цель игрока и не запускает действие само
    Scenario: M02 цель игрока конфликтует с желанием
      Given у героя активная player goal «сходить на рынок»
      And Tier-0 ranker предложил wish «пойти в таверну» с reason из проверяемых фактов
      When предложение показано игроку
      Then это предложение, а не задача: новая задача не создана
      And player goal не изменена и не отменена
      When игрок игнорирует предложение
      Then ничего не запускается
      And нет штрафа послушания: черты не изменены, искусственные очки не начислены и не списаны

    Scenario: M02 прямая команда не блокируется желанием
      Given есть активное предложение wish
      When игрок отдаёт прямую команду «купить хлеб»
      Then команда проходит обычный arbiter и доменные валидаторы
      And wish не блокирует и не подменяет команду

    Scenario: M02-D1 уход не исполняет старые wishes
      Given у героя есть proposed wishes из online-очереди
      When герой уходит (PRESENT -> ABSENT)
      Then ни одно старое wish не запускается
      And offline planner выбирает заново по состоянию, а не воспроизводит UI-очередь

  Rule: M03 — принять/отложить/устареть/двойной accept: ровно один эффект
    Scenario: M03 принять доступное желание
      Given wish proposed с актуальными authority epoch и context revision
      And valid_until_game в будущем, действие доступно по registry/location/item
      When игрок нажимает «Согласиться»
      Then ровно одна задача создана через общий arbiter
      And wish переходит accepted/requested -> running со ссылкой на задачу
      And ответ содержит receipt с idempotency key

    Scenario: M03 «Не сейчас»
      Given wish с dedup key K
      When игрок нажимает «Не сейчас»
      Then wish скрыт и переходит в deferred
      And тот же dedup key не предлагается 30 игровых минут
      And потребность и долгосрочное стремление не отменены

    Scenario: M03 TTL по игровому времени
      Given wish с valid_until_game = G+60
      When игровое время достигает G+60, в том числе после pause
      Then wish переходит в expired и не предлагается повторно
      And reconnect не повторяет старые неподтверждённые заявки

    Scenario: M03 устаревший или занятый accept
      Given context revision изменился, или authority epoch устарел, или герой BUSY
      When игрок нажимает «Согласиться»
      Then честный отказ (expired/unavailable/busy), задача не создана, wish не запущен
      And доступен понятный вариант: новое предложение или «Не сейчас»

    Scenario: M03-R1 same-key replay
      Given accept с idempotency key K уже применён и receipt сохранён
      When клиент повторяет accept с тем же K
      Then возвращается тот же receipt
      And второй задачи и второго эффекта нет

    Scenario: M03-R2 different-key double accept
      Given wish W proposed
      When два accept с разными ключами K1 и K2 приходят одновременно
      Then ровно один создаёт задачу и переводит W в running
      And второй получает отказ already_accepted/stale без мутации

    Scenario: M03-R3 accept против defer
      Given wish W proposed
      When accept и defer приходят одновременно
      Then исход ровно один: W running с задачей либо W deferred без задачи
      And нет состояния, где W одновременно running и deferred

  Rule: M01 — воспроизводимая самостоятельная жизнь offline
    Scenario: M01 разные личности в одинаковом мире
      Given два героя с разными personality vectors
      And одинаковый доступный мир, seed и версия весов
      When offline planner выполняет Tier-0 ranking
      Then решения воспроизводимо различаются
      And tie-break детерминирован, версия весов и seed записаны
      And ranker не создаёт новых действий: только ранжирует существующих кандидатов

    Scenario: M01 ноль goals
      Given у героя ноль goals
      When идёт offline tick
      Then герой продолжает жить по потребностям и личности
      And обязательный квест не создаётся

    Scenario: M01-R1 claim reclaim
      Given worker W1 взял planning request с claim token T1 и завис
      When claim истёк и worker W2 забрал request с токеном T2
      Then decision от W1 отклоняется по fence (T1 не равен T2)
      And применяется ровно один decision от W2

    Scenario: M01-R2 blocked transport
      Given LLM transport недоступен
      When идут heartbeat и tick
      Then inference не блокирует tick и не удерживает транзакцию
      And request завершается терминальным исходом с причиной
      And deterministic fallback применяется немедленно

  Rule: M04 — критическая потребность online и offline
    Scenario: M04 online предупреждение без перехвата
      Given герой PRESENT и критическая потребность
      When planner видит реальное изменение порога
      Then online только предупреждение или предложение
      And нет enqueue и нет захвата управления
      And повтор того же порога дедуплицирован, без спама

    Scenario: M04 offline survival без LLM
      Given герой ABSENT и критическая потребность
      And локальная LLM выключена или недоступна
      When идёт tick
      Then deterministic Tier-0 fallback выбирает survival-действие
      And tick не ждёт LLM

    Scenario: M04-T1 терминальное состояние после смерти
      Given wish running со связанной задачей
      When герой умирает
      Then wish переходит в терминальное состояние failed/cancelled с outcome
      And задача не продолжается
      When после этого приходит accept или claim
      Then wish не запускается повторно

  Rule: Rate cap, а не расписание
    Scenario: Дневной cap
      Given герой уже сделал 1 LLM planning request за текущий игровой день
      When planner снова хочет LLM
      Then запрос не отправлен, используется deterministic fallback

    Scenario: Rolling 360 игровых минут
      Given последний LLM request был 300 игровых минут назад и дневной лимит не исчерпан
      When planner снова хочет LLM
      Then запрос не отправлен, пока не пройдут 360 игровых минут с последнего

  Rule: Planning request: ingress и consumer
    Scenario: enqueue_decide
      Given planner нужен LLM-этап и cap'ы не исчерпаны
      When вызывается ai/gateway.py::enqueue_decide
      Then создана ровно одна planning request с task="decide"
      And persisted planning marker записан
      And очередь ограничена: заявки не создаются на каждый tick
```

## 7. Open Questions

- Имя feature flag мотивации/планировщика не зафиксировано в этом work order; фиксируется в work order W2-A (дефолт OFF).
- Точное размещение сервиса wishes и ranker вне `db/models.py` фиксируется в work order W2-A/W2-B/W2-C.
- API/read model для до 3 предложений может проектироваться в #402 (волна 3); эта спека фиксирует только контракт данных и поведение.
- Обновление статуса волны 2 в `specs/030-delivery-roadmap/*` не входит в allowed paths этой работы.
