# 032 — Presence/authority (#399): контракт, инвентарь, dormant storage/lease

**Статус:** `PR4 done` (merged в main). PR1 (`b812c2d6ba294121d597096f33561dc11734c28b`, ветка `specs/399-presence-inventory`, PR #424) зафиксировал контракт и исполняемый инвентарь писателей. PR2 (база `19d8b20f407ec7001a41dcee354a37c2a0062e7e`, ветка `feat/399-presence-lease`) добавляет аддитивную dormant-схему из пяти таблиц, сериализованный lease-сервис, backfill CLI и фокусные тесты (94 passed); PR #426: head `4b0c52e3248aa9b426f073f0c2f2250b980f5955` → merge `71f6e49b9d3016d588f913f7f8fd630a58ad9a0a` (2026-11-29). CI `gate`/`gitleaks`/`pip-audit` success на head; полный локальный гейт 2155 passed / 2 skipped / 13 deselected; peer PASS; validator APPROVE. PR3a `done` (merged PR #428: caller-owned tick transaction seam + AST-детекция bulk `query(CharacterTask)...delete()`; 12-й сайт `_delete_user_cascade`). `PR3 done` (merged PR #431: head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` → merge `fdea9819d9683164a14776011a7517a8f37313fe` (2026-12-06)): полный гейт 2192 passed / 2 skipped / 13 deselected; focused 131 passed; CI зелёный на head (run `47618309740`); peer review PASS после F1–F5; validator APPROVE; architect APPROVE; B1/B2/B3 закрыты. PR4 `done` (merged PR #433: head `37ac259877ed40e57dde2dd076ee7da46c62cf30` → merge `ab780256e2fe1804734e26b537c66efa662d1edd` (2026-12-06)): полный гейт 2271 passed / 2 skipped / 13 deselected; focused `tests/m399` 182 passed, `tests/m432` 10 passed, `tests/m370` 13 passed; CI зелёный на head (run `47677856694`); validator APPROVE; architect APPROVE после 5 итераций; peer review PASS после всех фиксов; B4 закрыт аддитивно (legacy STARTED/`queued` видимы и помечены, non-actionable под флагом; нормализация данных — отдельный гейт). Нормативный источник — `specs/026-living-personality/spec.md` §3–5/§8/§9 (A01–A09, E01/E02, R01); допуск волны — `specs/030-delivery-roadmap/{spec,tasks}.md` (волна 1, #399 после #398). Документ не объявляет presence включённым в runtime: арбитр за флагом `presence_authority_enabled` (дефолт OFF), production-миграция и deploy не выполнялись и остаются отдельными гейтами (lane B/lane A).

## 1. Outcome

Presence/authority — серверное состояние, а не режим UX. PR1 даёт: (а) канонические состояния и семантику lease/epoch/границ времени; (б) матрицу прав по операциям и типам задач; (в) коды ошибок и правила идемпотентности; (г) исполняемый инвентарь всех прямых писателей `CharacterTask` и мутаций статуса в `backend/app/**/*.py` с падением на новом неклассифицированном пути. Runtime-арбитр, хранилище lease и cutover — PR2–PR4.

## 2. Scope

- Included (PR1): `spec.md`/`plan.md`/`tasks.md` этой папки; `tests/m399/test_writer_inventory.py` (статический инвентарь: 11 сайтов на момент PR1 → 12 после PR3a bulk-delete детекции; self-test); явные ограничения инвентаря.
- Included (PR2): `specs/032-presence-authority/{spec,plan,tasks}.md`; пять аддитивных таблиц в `backend/app/db/models.py`; `backend/app/presence/{__init__,lease,backfill}.py` (lease-сервис + backfill CLI); тесты `tests/m399/{test_lease_service,test_lease_races,test_command_receipts,test_presence_migration,test_dormant_boundary}.py` и два schema-пина (`tests/db/test_bootstrap.py`, `tests/m186/test_partnership.py`, 48→53 таблиц).
- Included (PR3, merged PR #431): `backend/app/actions/{arbiter,lifecycle}.py`, `backend/app/ai/worker.py`, `backend/app/api/{app,ticker}.py`, `backend/app/config/config.py` (флаг `presence_authority_enabled`, дефолт `False`), `backend/app/external/npc_trips.py`, тесты `tests/m399/{test_arbiter,test_authority_runtime,test_account_deletion,test_dormant_boundary}.py`; B1/B2/B3 закрыты; B4 на момент PR3 оставался `blocked` (закрыт аддитивно в PR4).
- Excluded: production cutover, production-миграция/deploy; #400 (желания/цели), #401 (планировщик). Presence HTTP-роуты и клиент добавлены в PR4; арбитр/тикер-хук/роуты PR3–PR4 существуют только за флагом OFF по умолчанию и не включают presence в runtime.
- Protected boundaries: существующие presence-строки, задачи и task-authority, история, биография, балансы, инвентарь, место и события не переписываются; `control_mode` и legacy `/control` не меняются; тесты `tests/m398`, `tests/m67`, `tests/characters` не трогаются.

## 3. Non-goals (явно)

- **Нет user-facing режимов.** AUTONOMOUS/GUIDED/DIRECT не становятся выбором игрока; legacy поле остаётся только для совместимости до cutover.
- **Авторизация ≠ присутствие.** Валидный cookie/token даёт чтение по существующим правам, но не lease и не право инициировать новые действия.
- **Нет downtime replay.** Мир не продвигается за wall-clock простой; сводка честно сообщает отсутствие данных (026 §3 Catch-up).
- **Нет двух планировщиков.** Один writer/один scheduler на героя; старый и новый путь не работают одновременно (feature flag переключает, а не сосуществует).
- **PR1 не содержит production-кода, миграции и deploy.** PR2 содержит dormant-код (схема, lease-сервис, backfill) без runtime-подключения; PR3 добавляет арбитр и тикер-хук только за флагом OFF по умолчанию; production-миграция и deploy — отдельные гейты (lane B).
- **Dormant boundary PR2.** Сервис не подключён к `app` startup, API-роутам, ticker, engine и клиенту; нет чтения флага, нет HTTP-route, нет автозапуска. Таблицы появляются только аддитивно через `create_all`/idempotent `_ensure_schema`.
- **Нет production-миграции в PR2.** Backfill — offline CLI на копии/пред-проде базе; реальный прогон и миграционный гейт — lane B.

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

Скан `backend/app/**/*.py` четырьмя замороженными regex-паттернами (`CharacterTask(`, `.status =` на любой переменной в task-related модулях, bulk `.update({"status": …})`, raw `UPDATE character_tasks`/`insert(CharacterTask`) **плюс AST-детекция точной ORM-цепочки** `query(CharacterTask)...delete(...)` даёт ровно 12 task-сайтов; известные доменные статусы goal/request/offer/desire/crime явно перечислены в ignore-list теста. `tests/m399/test_writer_inventory.py` падает на новом неклассифицированном сайте:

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
| 12 | `api/app.py` `_delete_user_cascade` | `BULK_DELETE` — account deletion через bulk `query(CharacterTask)...delete()`; **OPEN**: PR2 task-authority/presence FK child-cleanup должен быть разрешён до того, как delete станет безопасным |

Косвенные пути через те же ворота: goal conversion (`_convert_queued_goal` → `enqueue_task`, сайт 1) и IDLE preemption (`fail_task`, сайт 4).

**Ограничения инвентаря (честно):** четырёхпаттерновый regex-скан плюс AST-детекция только точной формы `query(CharacterTask)...delete()` по `backend/app`; `.status =` сканируется на любой переменной, но ignore-list доменных статусов требует явного обновления при новом non-task writer. **Не покрывает:** aliased/indirect bulk deletes (`delete()` без прямой цепочки `query(CharacterTask)`), raw SQL иной формы, ORM event hooks (`@event.listens_for`), `getattr`/`setattr`-записи, тесты/скрипты/миграции. Не доказывает runtime-safety, транзакционный fencing и exactly-once; не является исчерпывающим аудитом доменных мутаций (market/wear/dialogue/desire проверяются отдельно тем, что не создают задачу).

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

  Rule: Dormant backfill не создаёт присутствия
    Scenario: P2 backfill на пред-#399 базе
      Given база без пяти presence/authority таблиц, есть владельческие и NPC персонажи
      When запускается `python -m app.presence.backfill --db PATH --dry-run`
      Then создаются ровно пять таблиц, presence-строк не появляется
      When запускается тот же CLI с `--apply`
      Then владельцы без строки получают `ABSENT`/`epoch=0`/`runtime_generation="legacy"`
      And NPC пропущены, существующие presence-строки не изменены
      When `--apply` повторяется
      Then `inserted=0`
```

## 8. Неразрешённые блокеры релиза (вход в PR2–PR4)

- **B1. Per-login logout vs account-wide generation — закрыт (account-wide rotation, PR3).** Принято решение: под флагом `presence_authority_enabled` `/auth/logout` ротирует account-wide `user.session_generation` (`auth.py`, v2-токены) и в одной serialized-транзакции revoke'ит все lease владельца; старые токены перестают проходить проверку generation. Legacy stateless logout при флаге OFF сохранён. Контрактная формулировка уточнена как account-wide отзыв; A08 для logout покрыт.
- **B2. Runtime-generation при нескольких API workers — закрыт (ticker-flock durable generation, PR3).** Durable-строка `character_presence` хранит `state`/`epoch`/`runtime_generation`; при старте под флагом только владелец tick-flock публикует свежую `runtime_generation` и инвалидирует все прежние (epoch += 1), второй worker не инвалидирует ничего и остаётся read-only по TIME. Restart-инвалидация и stale-epoch проверки атомарны в одной транзакции.
- **B3. Полный аудит indirect/bulk-записей — закрыт для PR3 (account-delete cleanup).** PR1 доказал 11 прямых сайтов; PR3a добавил AST-детекцию bulk `query(CharacterTask)...delete()`; PR3 сделал `api/app.py::_delete_user_cascade` FK-safe: presence-дети (participants/events/task-authority/receipts) чистятся до bulk-delete задач. Остаточные ограничения инвентаря (ORM hooks `@event.listens_for`, raw SQL иной формы, aliased/indirect deletes, скрипты/миграции, будущие #400/#401) остаются задокументированными в §5.1 и не блокируют flag-gated арбитр.
- **B4. Legacy STARTED/`queued` нормализация — закрыт аддитивно (PR4).** `ai/worker.py` под флагом ON больше не пишет прямой `STARTED` (fail-closed), legacy-путь при OFF сохранён. PR4 закрыл B4 аддитивно, без переписывания строк и без data migration: legacy `STARTED`/`queued` остаются неизменными и видимыми в read model, помечены `legacy` (UI-маркер), не выбираются AI-промптом и non-actionable под флагом. Нормализация данных остаётся отдельным гейтом.

## 9. PR2 — dormant storage, lease-сервис, backfill (реализовано и merged PR #426; тесты, полный гейт и CI зелёные; peer PASS; validator APPROVE)

PR2 добавляет аддитивное durable-хранилище presence/authority и сериализованный lease-сервис, физически не подключённые к runtime (dormant). Код: `backend/app/db/models.py` (пять таблиц), `backend/app/presence/lease.py`, `backend/app/presence/backfill.py`. Merge: PR #426, head `4b0c52e3248aa9b426f073f0c2f2250b980f5955` → merge commit `71f6e49b9d3016d588f913f7f8fd630a58ad9a0a`.

### 9.1 Точная схема (пять аддитивных таблиц; `create_all`/`checkfirst`, без alembic)

| Таблица | Ключ / ключевые колонки | Назначение |
|---|---|---|
| `character_presence` | PK `character_id`→characters; `world_id`→worlds NOT NULL; `owner_id`→users NULL; `state` NOT NULL DEFAULT `ABSENT` CHECK {NPC,ABSENT,PRESENT,UNAVAILABLE}; `epoch` NOT NULL DEFAULT 0 CHECK ≥0; `runtime_generation`, `session_generation`, `joined_game_timestamp`, `event_cursor`, `last_heartbeat_at`, `expires_at` NULL; `updated_at` NOT NULL | одна durable lease/authority-строка на владельца-персонажа; единственный источник authority |
| `character_presence_participants` | PK id; `character_id`→characters NOT NULL; `client_instance_id`, `session_generation`, `joined_at`, `last_heartbeat_at`, `expires_at` NOT NULL; `left_at` NULL; UNIQUE(`character_id`,`client_instance_id`); index `expires_at` | вкладки/инстансы того же lease; никогда не источник authority |
| `character_presence_events` | PK id; `character_id`→characters NOT NULL; `from_state`, `to_state`, `epoch`, `game_timestamp`, `reason`, `created_at` NOT NULL; `runtime_generation`, `event_cursor` NULL | append-only журнал переходов, одна строка на переход |
| `character_task_authority` | PK `task_id`→character_tasks; `character_id`→characters NOT NULL; `authority_epoch` NOT NULL; `chain_id` NULL; `source`, `created_at` NOT NULL | fencing-токен задачи на epoch; `chain_id` для #400/#401 |
| `character_command_receipts` | PK id; `character_id`→characters NOT NULL; `owner_id`→users NOT NULL; `session_generation`, `authority_epoch`, `idempotency_key`, `payload_hash`, `outcome_json`, `created_at` NOT NULL; UNIQUE(`character_id`,`idempotency_key`); index(`owner_id`,`character_id`) | записанный outcome идемпотентной команды |

Все `*_at` — real UTC epoch seconds, не game time. `create_all`/idempotent `_ensure_schema` создаёт только эти пять таблиц (`checkfirst=True`); существующие таблицы не ALTER-ятся.

### 9.2 API сервиса (`presence/lease.py`)

- `serialized(session)` — contextmanager: `BEGIN IMMEDIATE` **до** первого чтения; внутри не коммитит; на ошибке rollback; требует свежую сессию, вложенность → `SESSION_NOT_FRESH`. Коммит делает внешний вызывающий ровно один раз.
- `join(...)` — валидирует character/world/owner/alive; ABSENT→PRESENT (epoch += 1; фиксируются `session_generation`, boundary G `joined_game_timestamp`, `event_cursor`) или PRESENT→PRESENT (renew без смены epoch); mismatch `runtime_generation` инвалидирует; добавляет/возрождает participant с TTL.
- `heartbeat(...)` — продлевает lease и participant; fail closed на stale/expired/owner/runtime/session mismatch; истёкшую аренду не возрождает.
- `leave(...)` — снимает participant; последний живой participant → PRESENT→ABSENT, epoch += 1.
- `expire(...)` — sweep PRESENT-строк с `expires_at <= now` в real time, независимо от pause/`time_scale`; живой participant сохраняет lease.
- `revoke(...)` — системный отзыв (logout/disable/death): все participants leave, состояние `ABSENT` или `UNAVAILABLE` (мёртв).
- `invalidate_runtime(...)` — все строки старой generation → ABSENT, epoch += 1; возвращает count.
- `get_state(...)` — read-only; отсутствие строки: owner → ABSENT, NPC → NPC.
- `put_receipt(...)` / `get_receipt(...)` — authority-bound: обе сигнатуры принимают `character_id`, `owner_id`, `session_generation`, `authority_epoch`, `idempotency_key` и `now_utc` (write дополнительно `payload`/`outcome`). Чтение и запись fail closed **до** любой мутации: нет живой `PRESENT`-строки → `PRESENCE_UNAVAILABLE`; чужой owner/session/epoch → `PRESENCE_STALE`; regressed UTC (`now_utc < last_heartbeat_at`) → `CLOCK_UNAVAILABLE`; истёкший lease (`expires_at <= now_utc`, точка истечения включительно) → `PRESENCE_EXPIRED`.
- `now_utc` проходит `_validated_utc`: `NaN`/`inf`/`bool`/нечисловое значение → `CLOCK_UNAVAILABLE` (503) и не выдаёт authority. Тот же валидатор применяется к `now` внутри сервиса.
- Replay: тот же `(character_id, idempotency_key)` с тем же payload hash в пределах той же authority (owner/session/epoch) возвращает сохранённый outcome с `replayed=true`; другой payload → `COMMAND_CONFLICT`; receipt, выданный под другой authority, не реплеится под текущей → `PRESENCE_STALE`.
- Стабильные коды: `PRESENCE_STALE`, `PRESENCE_EXPIRED`, `PRESENCE_UNAVAILABLE`, `COMMAND_CONFLICT`, `CLOCK_UNAVAILABLE`, `SESSION_NOT_FRESH`.

### 9.3 Heartbeat/TTL, multi-tab, runtime invalidation, no downtime replay

- heartbeat interval **10 s**; lease TTL **45 s** от последнего принятого heartbeat; точка истечения **включительно** (`expires_at <= now` — истёк).
- multi-tab: N participant-строк на один authority epoch в `character_presence`; очередь команд последовательна, вкладка не создаёт второй epoch.
- runtime invalidation: перезапуск процесса/инсталляции → bump generation, все строки старой generation → ABSENT (epoch += 1); открытый cookie не считается присутствием, нужен повторный join.
- session-generation mismatch: `join` под другой account session generation помечает старых участников `left_at`, увеличивает epoch и пишет событие `session_generation_mismatch` — даже если активных участников не осталось; `heartbeat` под несовпадающей generation fail closed с `PRESENCE_STALE` и не выполняет мутаций. Старые fencing-токены/участники fail closed.
- expiry-first sweep: если sweep уже снял участника и очистил lease, последующий heartbeat возвращает `PRESENCE_EXPIRED` (не `PRESENCE_STALE`): проверка истечения выполняется раньше проверки session.
- clock: регресс monotonic и regressed/нечисловой/нефинитный UTC → `CLOCK_UNAVAILABLE`; спорное право не продлевается.
- no downtime replay: TTL — real UTC, не зависит от `time_scale`/pause; expiry не проигрывает wall-clock простой и не создаёт выдуманных событий; game time и lease независимы.

### 9.4 Dormant boundary

Сервис не подключён к `app` startup, API-роутам, ticker, engine и клиенту: нет чтения флага, нет HTTP-route, нет автозапуска, сервис недоступен из API. Таблицы появляются только аддитивно через `create_all`/idempotent `_ensure_schema`; новая схема не трогает существующие строки.

### 9.5 Migration/backfill и lane-B production gate

- `python -m app.presence.backfill --db PATH [--dry-run|--apply]`; `--dry-run` по умолчанию.
- `_ensure_schema(engine)` создаёт **только** пять presence/authority таблиц (`checkfirst=True`) до любого запроса и работает на genuine pre-#399 базе.
- `backfill(session, apply=False)` сканирует owner-персонажей (`Character.user_id IS NOT NULL`) без `CharacterPresence`; вставляет `state=ABSENT`, `epoch=0`, `runtime_generation="legacy"`, `owner_id`, `world_id`, `updated_at=0`. NPC пропускаются, существующие строки не обновляются, задачи/history/biography/events не меняются. Отчёт: `scanned/inserted/skipped/invalid` (в dry-run `inserted` = сколько было бы вставлено). Dry-run пишет только схему; второй apply → `inserted=0`.
- Production-прогон/миграция — **lane B** (stateful/migrations), отдельный гейт; PR2 его не выполняет.

### 9.6 Локальные тесты PR2 (наблюдено)

- `uv run pytest -q tests/m399 tests/db/test_bootstrap.py tests/m186/test_partnership.py` → **94 passed** (76 в `tests/m399` + 18 schema-пинов).
- `uv run pytest -q tests/m399/test_lease_service.py tests/m399/test_command_receipts.py tests/m399/test_lease_races.py` → **59 passed** (lease/heartbeat/leave/expire/revoke, receipts, гонки).
- `uv run pytest -q tests/m399/test_presence_migration.py tests/m399/test_dormant_boundary.py` → **12 passed** (migration/backfill + dormant boundary).
- Два schema-пина подняты 48→53 таблиц (`tests/db/test_bootstrap.py`, `tests/m186/test_partnership.py`).
- Эти прогоны — фокусное локальное evidence. Полный гейт `bash scripts/check.sh` → **2155 passed, 2 skipped, 13 deselected**; final independent peer review → **PASS** после двух последних фиксов; защитный validator в PR2-пайплайне → **APPROVE** (CI condition satisfied). Merge: PR #426 → `71f6e49b9d3016d588f913f7f8fd630a58ad9a0a` (head `4b0c52e3248aa9b426f073f0c2f2250b980f5955`); CI `gate`/`gitleaks`/`pip-audit` success на head; P2-06 `done`. Production-миграция/deploy не выполнялись.

## 10. PR3 — flag-gated арбитр, authority runtime, account cleanup (merged PR #431: head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` → merge `fdea9819d9683164a14776011a7517a8f37313fe` (2026-12-06))

Под флагом `world.presence_authority_enabled` (дефолт `False`) PR3 добавляет сериализованный арбитр и authority-проверки на писателях задач; при OFF сохраняется legacy-поведение byte-for-byte. Presence **не включён** в runtime по умолчанию.

- `actions/arbiter.py`: `flag_enabled`, `validate_authority` (fail closed: нет аренды → `PRESENCE_UNAVAILABLE`, stale epoch/session → `PRESENCE_STALE`, истёкшая аренда → `PRESENCE_EXPIRED`), `stamp_authority` (fencing-строка `character_task_authority`). Модуль не коммитит и не берёт lock — внешний вызывающий коммитит ровно один раз.
- `actions/lifecycle.py`: под флагом `enqueue_task` для player-команды валидирует authority, пишет/читает receipt по `idempotency_key` (replay того же outcome, конфликт payload → `COMMAND_CONFLICT`), штампует задачу; `activate` с authority-аргументами валидирует live PRESENT; IDLE-preemption под флагом fail-closed без PRESENT authority.
- `api/app.py`: `/build` под флагом требует `authority_epoch`+`idempotency_key`, валидирует lease, реплеит receipt, штампует задачу; `/auth/logout` под флагом ротирует `user.session_generation` и revoke'ит все lease владельца в одной транзакции (B1). Legacy `/control` пока не переведён в `LEGACY_CONTROL_REMOVED`.
- `api/ticker.py`: под флагом владелец tick-flock публикует новую durable `runtime_generation` и инвалидирует прежние поколения (B2); второй worker не инвалидирует.
- `ai/worker.py`: под флагом ON прямой `STARTED` не пишется (fail-closed), legacy OFF сохранён; `external/npc_trips.py` под флагом не пишет незаштампованную AI-задачу.
- Account deletion: `_delete_user_cascade` FK-safe по presence/participants/events/task-authority/receipts до bulk-delete задач (B3).
- Наблюдено: `tests/m399` + 2 schema-пина → 131 passed; полный `bash scripts/check.sh` → 2192 passed / 2 skipped / 13 deselected; peer review PASS после F1–F5. Merge: PR #431, head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` → merge commit `fdea9819d9683164a14776011a7517a8f37313fe` (2026-12-06); CI зелёный на head (run `47618309740`, `conclusion=success`); validator APPROVE; architect APPROVE; deploy/production-миграция не выполнялись.

## 11. Ссылки

- Контракт и матрица: `specs/026-living-personality/spec.md` §3–5, §8, §9.
- Очередь и допуск: `specs/030-delivery-roadmap/{spec,tasks}.md`, волна 1.
- Стиль SDD и конвенции: `specs/031-personality/*`, `specs/README.md`, `.specify/templates/overrides/*`.
- Инвентарь: `tests/m399/test_writer_inventory.py` (5 тестов, self-test включён).
