# 032 — Presence/authority (#399 PR1): контракт и инвентарь писателей

**Статус:** `PR1 in-progress` (документация + исполняемый инвентарь). База `b812c2d6ba294121d597096f33561dc11734c28b`, ветка `specs/399-presence-inventory`, 2026-11-29. Нормативный источник — `specs/026-living-personality/spec.md` §3–5/§8/§9 (A01–A09, E01/E02, R01); допуск волны — `specs/030-delivery-roadmap/{spec,tasks}.md` (волна 1, #399 после #398). Документ не объявляет presence реализованным, не меняет runtime/schema/клиент, не разрешает merge, deploy и production-миграцию. PR1 фиксирует контракт и доказывает, что список прямых писателей задач в дереве полон в рамках замороженных паттернов (`§5.1`).

## 1. Outcome

Presence/authority — серверное состояние, а не режим UX. PR1 даёт: (а) канонические состояния и семантику lease/epoch/границ времени; (б) матрицу прав по операциям и типам задач; (в) коды ошибок и правила идемпотентности; (г) исполняемый инвентарь всех прямых писателей `CharacterTask` и мутаций статуса в `backend/app/**/*.py` с падением на новом неклассифицированном пути. Runtime-арбитр, хранилище lease и cutover — PR2–PR4.

## 2. Scope

- Included: `spec.md`/`plan.md`/`tasks.md` этой папки; `tests/m399/test_writer_inventory.py` (статический инвентарь, 11 сайтов, self-test); явные ограничения инвентаря.
- Excluded: любые изменения `backend/**`, схемы, миграции, API, клиента, конфигов, других тестов; видимый UI; production-миграция/deploy; #400 (желания/цели), #401 (планировщик).
- Protected boundaries: `control_mode` и legacy `/control` не меняются в PR1; существующие задачи, цели, балансы, инвентарь, место и события не переписываются; тесты `tests/m398`, `tests/m67`, `tests/characters` не трогаются.

## 3. Non-goals (явно)

- **Нет user-facing режимов.** AUTONOMOUS/GUIDED/DIRECT не становятся выбором игрока; legacy поле остаётся только для совместимости до cutover.
- **Авторизация ≠ присутствие.** Валидный cookie/token даёт чтение по существующим правам, но не lease и не право инициировать новые действия.
- **Нет downtime replay.** Мир не продвигается за wall-clock простой; сводка честно сообщает отсутствие данных (026 §3 Catch-up).
- **Нет двух планировщиков.** Один writer/один scheduler на героя; старый и новый путь не работают одновременно (feature flag переключает, а не сосуществует).
- **PR1 не содержит production-кода, миграции и deploy.**

## 4. Каноническая модель присутствия

| Состояние | Условие | Инициатор новых действий |
|---|---|---|
| `NPC` | Нет владельца | AI (engine catalog) |
| `ABSENT` | Владелец есть, действующего lease нет | AI (engine catalog) |
| `PRESENT` | Живой герой, действующий lease игровой сессии | Игрок; AI только предлагает |
| `UNAVAILABLE` | Герой мёртв или недоступен по системным правилам | Новых команд нет; системные последствия продолжаются |

Инварианты:
- Lease — серверная запись `(world, character, owner, session_generation, lease_epoch)`; client instance ID вкладок — отдельный список участников, не источник authority.
- Старт lease: только после auth + выбора/создания живого собственного персонажа на игровой поверхности, **до** выдачи actionable snapshot/первой команды. Landing, login, creator, чтение публичного профиля, visual preview, наличие cookie — не приобретают lease.
- Один authority epoch на владельца-персонажа; несколько вкладок = несколько live participants + одна последовательная очередь запросов.
- Server UTC real-time, не client clock и не `game_timestamp`; lease не зависит от `time_scale`/pause.

### 4.1 Heartbeat, TTL, epoch

| Параметр | Default v1 | Правило |
|---|---|---|
| heartbeat interval | 10 s | UI шлёт, пока вкладка жива (включая фоновые игровые подстраницы) |
| lease TTL | 45 s от последнего принятого heartbeat | точка истечения включительно |
| renew | каждый принятый heartbeat | **не** меняет epoch и не сбрасывает часы; stale client не возрождает старую аренду |
| expiry | последний live participant истёк / явный leave / logout соответствующей сессии | epoch += 1, фиксируются game boundary G и event cursor, AI возобновляется |

- Переход ABSENT→PRESENT сериализуется с tick: завершаются только реально наступившие границы старых задач до G, новые AI-задачи fence, уже активная задача сохраняется, незапущенные AI-шаги отменяются/возвращаются в намерение с причиной takeover, без телепортации.
- PRESENT→PRESENT (новая вкладка/reconnect до TTL): присоединить/renew participant, сохранить epoch/задачу/цели, не повторять сводку/takeover.
- ABSENT→PRESENT после TTL/restart: новый epoch, revalidate, snapshot актуального состояния; старые команды/LLM-ответы не повторяются.
- Перезапуск сервера: все process leases invalidated, generation bump, открытый cookie не считается присутствием — повторный join обязателен.
- Real clock отступил/недостоверен: не продлевать спорное право; monotonic deadline в процессе, fail closed на stale epoch.
- Одно место сериализации DB-транзакции для boundary/authority/enqueue/activation/commit; read-check вне транзакции недостаточен.

### 4.2 Game boundary G, event cursor, runtime generation

- **G** — момент игрового времени, на котором атомарно фиксируется join/leave/expiry; catch-up режется на этих границах; ни один autonomous шаг не стартует внутри PRESENT-интервала, ни одна player-команда не датируется задним числом.
- **Event cursor** — позиция журнала событий на момент G; возвратная сводка строится из committed событий между последней утратой presence и текущим snapshot; повтор на heartbeat/reconnect до TTL не выполняется.
- **Runtime generation** — маркер жизни процесса/инсталляции, инвалидирующий process leases при restart. Существующий `session_generation` (`gen`) в session-token — уровень аккаунта, не процесса (см. §8, блокер B2).

### 4.3 Идемпотентность и outcome

- Действующая команда несёт `authority_epoch` + `idempotency_key` (или эквивалентный серверный fencing token).
- Повтор с тем же key/epoch возвращает **тот же записанный outcome** (тот же task_id/статус), без второго платежа/покупки/toggle.
- Тот же key с другим payload → отказ `IDEMPOTENCY_CONFLICT`, без мутации.
- Команда со stale epoch → отказ, без мутации; отложенный LLM-ответ со старым epoch/revision не запускает действие.
- Принятое пожелание/текст/preview/ожидание **не** равны результату; outcome — только committed transaction + событие/состояние.
- Ошибка новой команды не отменяет текущую задачу.

## 5. Матрица прав и типов задач

`P` — подтверждённое активное присутствие владельца; `A` — NPC/отсутствие владельца (AI только для явно поддержанных engine-действий); `R` — чтение с действующими правами; `—` — запрещено. Доменные ограничения и права действуют поверх матрицы.

| Операция | P | A | Путь сегодня | Класс писателя |
|---|---|---|---|---|
| Карта, LOD, inspect, инвентарь, профиль, события | R | R с правами | `GET /world`, `/locations`, `/characters`, `/inventory`, `/actions/{id}` | без задачи |
| Пойти/есть/пить/спать/работать/общаться/покупка в магазине | Явная команда | Валидируемая AI-задача | `POST /actions`, `/scene/act`, `/travel/plan` | `enqueue_task` (source player/need/goal) |
| Поездка за пределы острова | Явная команда | Только существующая поддержанная возможность | `TRAVEL_EXTERNAL` via `/actions` | `enqueue_task` (player), NPC — `npc_trips` |
| Строительство | Явная команда | — в MVP | `POST /build` | **прямой конструктор** (`planned`, player) |
| Рынок: offer/list/cancel/buy | Явная подтверждённая операция | — новые операции | `/market/offers*` | без задачи (atomic ledger) |
| Экипировка | Явная операция | будущая AI-возможность | `POST /wear`, scene wear | без задачи (`toggle_wear`) |
| Чат, письма, романтика, партнёрство | Явная инициатива | ответ NPC/системы по правилам | `/dialogue/*`, `/messages`, `/interactions/romantic`, `/partnership` | без задачи (свои домены) |
| Цель/желание игрока | Создать/изменить/отменить | AI читает, не авторизует | `/characters/{cid}/goals`, `/desire*` | без задачи (`CharacterGoal/Desire`) |
| Принять/отложить пожелание | Явное решение | планировщик решает сам | сервис #400 | без задачи в PR1 |
| Настройки/visual/preview/creator | Существующие права | Существующие права | `/visual/*`, `/characters/draft`, `/outfit` | без задачи |
| Системные процессы / admin | Существующие полномочия | Существующие полномочия | tick, health, `/admin/*` | смерть/admin cancel — прямые мутации |

Правила совместимости (v1): market (atomic), wear и коммуникация допустимы параллельно физической задаче только при выполнении действующих доменных проверок, без второй physical task и без расхода зарезервированного ресурса; `CONSTRUCT` — физическая задача, параллельно не запускается; неизвестная совместимость — fail closed до явного решения.

### 5.1 Инвентарь прямых писателей (PR1, исполняемый)

Скан `backend/app/**/*.py` четырьмя замороженными паттернами (`CharacterTask(`, `.status =` на любой переменной в task-related модулях, bulk `.update({"status": …})`, raw `UPDATE character_tasks`/`insert(CharacterTask`) даёт ровно 11 task-сайтов; известные доменные статусы goal/request/offer/desire/crime явно перечислены в ignore-list теста. `tests/m399/test_writer_inventory.py` падает на новом неклассифицированном сайте:

| # | Сайт | Класс |
|---|---|---|
| 1 | `actions/lifecycle.py:41` `enqueue_task` | planned; единственные ворота для player/need/goal/utility/ai |
| 2 | `actions/lifecycle.py:75` `activate` | planned→active |
| 3 | `actions/lifecycle.py:537` `complete_task` | active→completed (+settle goal) |
| 4 | `actions/lifecycle.py:552` `fail_task` | active→failed; сюда же ведёт IDLE preemption |
| 5 | `ai/worker.py:139` `_apply_decision` | **STARTED** (`source="ai"`) — прямой обход, migration gap |
| 6 | `external/npc_trips.py:84` `run_npc_trip_phase` | planned TRAVEL_EXTERNAL (`utility`) |
| 7 | `api/app.py:3314` `build_construct` | planned CONSTRUCT (`player`) — обход арбитра |
| 8 | `api/app.py:1123` `set_control` | legacy `/control` DIRECT cancel |
| 9 | `api/app.py:2912` `admin_cancel_task` | terminal cancel |
| 10 | `api/app.py:2942` `admin_disable_user` | bulk cancel planned/active |
| 11 | `characters/health.py:40` `handle_death` | cancel всех незавершённых |

Косвенные пути через те же ворота: goal conversion (`_convert_queued_goal` → `enqueue_task`, сайт 1) и IDLE preemption (`fail_task`, сайт 4).

**Ограничения инвентаря (честно):** статический текстовый скан четырёх паттернов по `backend/app`; `.status =` сканируется на любой переменной, но ignore-list доменных статусов требует явного обновления при новом non-task writer; не покрывает raw SQL иной формы, ORM event hooks, `getattr`/`setattr`-записи, тесты/скрипты/миграции; не доказывает runtime-safety, транзакционный fencing и exactly-once; не является исчерпывающим аудитом доменных мутаций (market/wear/dialogue/desire проверяются отдельно тем, что не создают задачу).

## 6. Коды ошибок (нормативные для PR2–PR4)

| HTTP | code | Смысл |
|---|---|---|
| 401 | `UNAUTHENTICATED` | нет валидной сессии |
| 403 | `FORBIDDEN_CHARACTER` | персонаж не принадлежит вызывающему |
| 409 | `LEASE_REQUIRED` | нет действующего PRESENT для mutating-команды |
| 409 | `STALE_EPOCH` | epoch/fencing token устарел; без мутации |
| 409 | `BUSY` | активная физическая задача, новая команда отклонена |
| 409 | `NOT_INTERRUPTIBLE` | текущий тип нельзя прервать (MOVE/BUY/TRAVEL/CONSTRUCT v1) |
| 409 | `IDEMPOTENCY_CONFLICT` | тот же key с другим payload |
| 409 | `LEGACY_CONTROL_REMOVED` | `/control` отключён на migration-этапе, authority не меняется |
| 409 | `UNAVAILABLE` | герой мёртв/системно недоступен |
| 422 | `ACTION_NOT_POSSIBLE` | доменный валидатор отказал (существующая семантика) |

Повтор идемпотентной команды → 200/201 с сохранённым outcome. Все коды дополняют, а не заменяют существующие доменные ответы.

## 7. Acceptance (Gherkin)

```gherkin
Feature: Presence/authority #399

  Rule: Авторизация не даёт присутствия
    Scenario: A01 auth без входа в игру, затем первый join
      Given владелец аутентифицирован и открыл landing
      And его герой жив и не имеет lease
      When tick продвигает мир
      Then AI продолжает инициировать действия (ABSENT)
      When владелец входит на игровую поверхность
      Then атомарно фиксируются lease, epoch, boundary G и event cursor
      And после join ни одна новая AI-задача не стартует

  Rule: Одна authority-сессия на несколько вкладок
    Scenario: A02 две вкладки, закрытие одной, TTL, rejoin
      Given две вкладки одного владельца удерживают один epoch
      When закрывается одна вкладка
      Then lease сохраняется, epoch не меняется, takeover не повторяется
      When последний heartbeat не приходит 45 s
      Then lease истекает, epoch увеличивается, AI возобновляется
      When владелец снова входит
      Then новый epoch и актуальный snapshot, старые команды не повторяются

  Rule: Один допустимый порядок при гонке
    Scenario: A03 tick, команда и LLM-ответ одновременно, duplicate retry
      Given активный tick и команда с текущим epoch и idempotency key
      When приходит отложенный LLM-ответ со старым epoch
      Then он не запускает действие
      When повторяется та же команда с тем же key
      Then возвращается тот же outcome, второго платежа/задачи нет
      And не более одной активной физической задачи

  Rule: Вход не отменяет принятую работу
    Scenario: A04 активная WORK при входе
      Given герой в PRESENT с активной WORK
      When игрок не даёт команду
      Then задача продолжается без фиктивного completion
      When игрок явно прерывает с предупреждением
      Then восстановление применяется один раз до G, зарплата за неполный шаг не выдаётся

  Rule: Запрет телепортации и двойного эффекта
    Scenario: A05 в пути, покупка, поездка, стройка; новая команда
      Given активный MOVE
      When игрок даёт новую физическую команду
      Then ответ BUSY, место не меняется, команда доступна после прибытия
      When активна BUY_ITEM
      Then баланс и владение меняются только после commit, повтор не списывает дважды

  Rule: Цель не теряется и не запускается онлайн
    Scenario: A06 незапущенная AI-цепочка при активной цели
      Given ACTIVE цель и незапущенные AI-шаги
      When владелец входит
      Then новые AI-шаги не стартуют
      And dependent chain урегулирована, цель остаётся достижимой

  Rule: Ни одного обхода арбитра
    Scenario: A07 IDLE preemption, AI-worker STARTED, legacy /control, build
      Given перечисленные пути существуют в дереве
      When выполняется инвентарь писателей
      Then каждый сайт классифицирован, новый неклассифицированный падает
      And legacy /control на migration-этапе не меняет authority

  Rule: Отзыв прав и старый epoch
    Scenario: A08 logout/disable/death/restart/stale client
      Given действующий lease
      When сессия отозвана, аккаунт отключён, герой умер или сервер перезапущен
      Then lease и командные права отзываются, committed факты сохраняются
      And команда старого epoch отклоняется

  Rule: Время игры и TTL независимы
    Scenario: A09 pause, timescale, большой tick, downtime
      Given мир на pause или с ускоренным timescale
      When tick двигает игру большими шагами
      Then TTL lease измеряется в real time
      And ни одна команда не датируется задним числом
      And простой не создаёт выдуманных событий

  Rule: Асинхронная задача и atomic-операции различаются
    Scenario: E01 магазин BUY_ITEM vs marketplace, wear retries
      Given покупка в магазине идёт как BUY_ITEM-задача
      When маркетплейс выполняет atomic buy
      Then баланс/вещь/worn меняются только после факта
      And повтор wear не выполняет второй toggle

  Rule: Приватность и consent не обходятся присутствием
    Scenario: E02 dialogue/message/consent/partner, admin/visual
      Given invite в диалог и запрос романтики
      When владелец в PRESENT пытается обойти consent или приватность
      Then действующие проверки сохраняются
      And visual preview не выдаётся за экипировку, admin-права не наследуются от входа в игру

  Rule: Один scheduler и обратимый cutover
    Scenario: R01 feature flag migration и rollback; old/new clients
      Given flag переключает старый путь на новый
      When новый путь включён
      Then работает ровно один scheduler, данные не теряются
      When выполняется rollback
      Then старый путь воспроизводимо возвращается без потери committed фактов
      And старый клиент не получает authority и не ломает read model
```

## 8. Неразрешённые блокеры релиза (вход в PR2–PR4)

- **B1. Per-login logout vs account-wide generation.** Session-token stateless (`app/api/auth.py`), `gen` — один на аккаунт с момента создания (`models.py:502`), серверной таблицы сессий нет; текущий `/auth/logout` только чистит cookie. Контракт требует отзыва lease «соответствующей сессии». Нужно решение: per-login session id в токене + реестр, либо явное принятие account-wide отзыва (тогда формулировка контракта уточняется). Без решения A08 не доказуем.
- **B2. Runtime-generation владелец при нескольких API workers.** `ticker.py` держит single-writer flock на БД, но in-process lease registry не переживает restart и не разделяется между процессами. Нужен durable носитель epoch/generation (БД-строка) до PR2, иначе restart-инвалидация и stale-epoch проверка не атомарны.
- **B3. Полный аудит indirect/bulk-записей.** PR1 доказывает 11 прямых сайтов и отсутствие прямых записей в market/wear/dialogue/desire. Не доказаны: ORM hooks, raw SQL иной формы, скрипты/миграции, будущие пути #400/#401. Требуется отдельный проход перед PR3, иначе «нет обходов арбитра» остаётся частичным.
- **B4. Legacy STARTED/`queued` нормализация.** `ai/worker.py` пишет `STARTED`, read model в `api/app.py:852` учитывает `"queued"`/`"STARTED"`; `enqueue_task` пишет `planned`. Нужна аддитивная миграция статусов и правило, что нельзя активировать неизвестный legacy-шаг.

## 9. Ссылки

- Контракт и матрица: `specs/026-living-personality/spec.md` §3–5, §8, §9.
- Очередь и допуск: `specs/030-delivery-roadmap/{spec,tasks}.md`, волна 1.
- Стиль SDD и конвенции: `specs/031-personality/*`, `specs/README.md`, `.specify/templates/overrides/*`.
- Инвентарь: `tests/m399/test_writer_inventory.py` (5 тестов, self-test включён).
