# 044 — Activity catalog: реальные занятия для интересов (#404)

**Статус:** SDD-спека post-MVP волны 6 (docs-only). Нормативные источники: [026 Living Personality](../026-living-personality/spec.md) §2/§6/§8, [030 Delivery roadmap](../030-delivery-roadmap/spec.md) (волна 6), [031 Personality](../031-personality/spec.md), [033 Motivation](../033-motivation/spec.md), Конституция `.specify/memory/constitution.md`. База: `f310296` (`spec/wave6-catalog`; родитель `cd7e48a` — merge PR #455). Этот документ не реализует ни одного нового действия и не объявляет каталог расширенным; каждый пилот требует собственного bounded implementation issue.

## 1. Outcome

- Один честный каталог: для каждого из 12 интересов видно, какое **реальное** занятие стоит за ним сегодня, какое реализовано, но выключено флагом, и какое отсутствует.
- Матрица шести системных пресетов: интересы пресета → фактически доступные действия → честная граница «не обещать».
- Правило: **интерес без поддержанного действия не порождает исполнимого wish** и не показывает кнопку действия.
- Шесть bounded-направлений расширения (творчество, социальная жизнь, ремесло/предпринимательство, дом, исследование, обучение) с обязательными полями допуска.
- Ровно **два** пилота-кандидата: один творческий, один социальный; каждый — со своим будущим bounded issue.
- Медленное изменение личности через опыт — **не MVP**: отдельная будущая спека.

## 2. Scope

**Included (этот артефакт):**

- Инвентаризация существующего каталога действий и операций по коду и конфигу.
- Матрица «пресет → интересы → что реально поддержано».
- Нормативные правила допуска расширений и пилотов.
- Эскизы шести направлений с полями: prerequisites, resources, time, verifiable effects, events, memory, visible intentions, autonomy criterion.
- Два pilot candidates и их границы.

**Excluded (этой работой не делается):**

- Production-код, тесты, миграции, API, UI, deploy.
- Реализация любых новых действий, включая оба пилота.
- Новые POI, профессии, навыки, деревья прокачки.
- Изменение личности/осей от занятий (будущая спека).
- Переопределение 026, 030, 031, 033.

**Protected boundaries:** существующие действия, валидаторы, арбитр, ledger, события, память, consent- и возрастные правила не переписываются. Каталог только описывает, что уже есть, и то, что могло бы быть отдельными bounded issue.

## 3. Термины и уровни доступа

| Уровень | Значение | Как доказать |
|---|---|---|
| `available` | Реализовано и включено в `config/default.yaml`/`production.yaml` | Маршрут/валидатор + отсутствие гейта |
| `gated` | Реализовано, но флаг OFF по умолчанию (`social.enabled`, `org.enabled`, `romance.enabled`, `world.presence_authority_enabled`) | Код + значение флага в конфиге |
| `none` | Действия нет; интерес остаётся ярлыком | Отсутствие в registry/маршрутах/конфиге |
| `future` | Кандидат этого каталога; не реализован, не обещан | Только текст + будущий issue |

Термин «занятие» = действие, задача или операция, которая меняет состояние мира и имеет валидатор, длительность либо атомарный эффект, событие и наблюдаемый результат. Превью, портрет, текст LLM и запись «решения» не считаются занятием.

## 4. Существующий каталог (уже реализовано)

### 4.1 Движковые задачи `ACTION_REGISTRY`

Источник: `backend/app/actions/registry.py` (порядок и состав), `backend/app/actions/validators.py`, `backend/app/actions/lifecycle.py`, `backend/app/config/config.py`, `config/default.yaml`.

| Действие | Локация | Пререквизиты | Время | Проверяемый эффект | События | Интересы |
|---|---|---|---|---|---|---|
| SLEEP | home | energy < 100; при необходимости MOVE к дому | 480 мин | energy восстанавливается постепенно | TASK_COMPLETED | home |
| EAT | kitchen / owned food | hunger < 100; еда у персонажа или на кухне | 15 мин | −1 ед. еды; hunger растёт | ITEM_CONSUMED, TASK_COMPLETED | home (частично) |
| DRINK | well | thirst < 100; вода общины ≥ 0.5 | 5 мин | −0.5 воды; thirst растёт | TASK_COMPLETED | — |
| WORK | workplace | есть `CharacterJob`; MOVE к месту работы | 480 мин | занимает физическую задачу; зарплата — ежедневный тик `salary // 30`, не за задачу | SALARY_PAID (daily) | business, craft (частично) |
| MOVE | graph | destination существует, путь найден | по рёбрам | `location_id` меняется | CHARACTER_MOVED | travel |
| BUY_ITEM | shop | запас еды, средств хватает; MOVE | 5 мин | ledger-перевод + передача объекта | PURCHASE | business, home |
| SOCIALIZE | anywhere | `social.enabled`; social < 40; цель жива; affection > refusal | 30 мин | social растёт; affection ±; при конфликте stress +5 | SOCIAL_INTERACTION, RELATIONSHIP_CHANGED, CONFLICT | communication, relationships |
| IDLE | anywhere | — | 1–60 мин | нет | TASK_COMPLETED | — |

`SOCIALIZE` в `config/default.yaml` и `config/production.yaml` выключен (`social.enabled: false`) → уровень `gated`, а не `available`.

Колонка «Интересы» — смысловое соответствие для этого каталога, а не реализованный маппинг: ranker даёт лишь малый keyword-nudge по подстрокам (`backend/app/actions/ranker.py:66-72`), интерес без совпадения ключевого слова score не меняет (`ranker.py:108-123`).

### 4.2 Явные операции и маршруты (не registry)

| Операция | Точка | Условия | Эффект | События | Интересы |
|---|---|---|---|---|---|
| CONSTRUCT | `POST /build` | чертёж из `construction.costs`; маршрут ставит задачу без проверки материалов и активной задачи; наличие `required_items` (напр. `wood_pile`) проверяется при завершении задачи | расход материалов при завершении; новый объект | CONSTRUCTED | craft, home |
| TRAVEL_EXTERNAL | `POST /actions` (params) | `service_id`; purpose 1..64; у пирса; деньги на дорогу и корзину; NPC только при `external.npc_utility` (false) | деньги бизнес-организации; предметы; лечение | TRAVEL_EXTERNAL_DEPARTED/RETURNED | travel |
| Рынок: offer/list/buy/cancel | `/market/offers*` | свой объект, цена; атомарная операция | ledger + передача объекта | MARKET_LISTED, MARKET_SOLD | business |
| Wear / take_off | `/wear`, `/scene/act` | свой wearable | мгновенно; worn state | — | — |
| Диалог с NPC | `/dialogue/start`, `/dialogue/{id}/message` | player ↔ NPC (не player ↔ player); LLM опционален, есть fallback | эффект встречи на relationship | RELATIONSHIP_FORMED, RELATIONSHIP_CHANGED | communication, relationships |
| Письма | `/messages` | контакт или co-location | MESSAGE_SENT; детерминированный автоответ NPC | MESSAGE_SENT | communication |
| Романтика | `/interactions/romantic` | `romance.enabled`; consent; детерминированное решение NPC | InteractionPermission | — | relationships |
| Партнёрство | `/characters/{id}/partnership` | affection ≥ порог; 18+; NPC; один партнёр | Partnership + роли | PARTNERSHIP_DECLARED | relationships |
| Цели/желание игрока | `/characters/{cid}/goals`; `/desire` | явный ввод игрока | само действие не создаёт | GOAL_QUEUED (только goals; `/desire` пишет CharacterDesire без WorldEvent) | — |
| Wishes | `/characters/{cid}/wishes*` | только при `world.presence_authority_enabled` | proposal → accept/defer; задача только по accept | — / status only (`wish.status`) | все (видимое намерение) |
| Праздник/выборы/законы | tick | `org.enabled` + `social.enabled` (законы: ещё `org.laws.enabled`) | мировые процессы, не выбор игрока | ORG_FEAST, ELECTION, LAW_ENACTED | business, relationships (частично) |

`POST /travel/plan` не является внешней поездкой: он граундит пункт назначения и создаёт обычный MOVE (`backend/app/api/app.py:1798-2007`).

### 4.3 Интерес → реально поддержанное занятие

| Интерес (id) | Поддержано сегодня | Уровень | Честное обещание |
|---|---|---|---|
| communication | dialogue, messages, partnership; SOCIALIZE | `available` (+`gated`) | общение существует |
| entertainment | ничего | `none` | действия нет |
| music | ничего | `none` | действия нет |
| creativity | ничего | `none` | действия нет |
| business | WORK (зарплата), BUY_ITEM, market offers | `available` (частично) | торговля и работа, не предпринимательство |
| home | SLEEP, EAT своей еды, CONSTRUCT | `available` (частично) | сон/еда/стройка, не обустройство |
| relationships | dialogue, partnership; romance, SOCIALIZE | `available` (+`gated`) | знакомства и пара, не весь спектр |
| nature | ничего | `none` | действия нет |
| travel | MOVE, TRAVEL_EXTERNAL | `available` | перемещение и поездки |
| learning | ничего | `none` | действия нет |
| craft | CONSTRUCT; WORK у Crafter — та же механика WORK | `available` (частично) | стройка, не ремесло как производство |
| sport | ничего | `none` | действия нет |

### 4.4 Матрица шести пресетов

Пресет задаёт интересы по умолчанию, но **не** класс, профессию или ограничение действий ([026 §2](../026-living-personality/spec.md)); оси не выдают действий.

| Пресет | Интересы | Есть сегодня | Gated | Не обещать |
|---|---|---|---|---|
| socialite | communication, entertainment, music | dialogue, messages, partnership | SOCIALIZE | entertainment, music |
| creator | creativity, music, learning | — | — | creativity, music, learning: **ни одного действия** |
| entrepreneur | business, learning, communication | WORK, BUY_ITEM, market, dialogue | SOCIALIZE | предпринимательство, learning |
| homebody | home, nature, relationships | SLEEP, EAT, CONSTRUCT, dialogue, partnership | SOCIALIZE, romance | обустройство дома, nature |
| explorer | travel, nature, learning | MOVE, TRAVEL_EXTERNAL | — | nature, learning |
| romantic | relationships, communication, creativity | dialogue, messages, partnership | romance, SOCIALIZE | creativity |

Наблюдаемый вывод: пресет `creator` сегодня не имеет ни одного поддержанного интереса, кроме косвенных социальных маршрутов; это честная граница, а не повод выдумывать действие.

## 5. Нормативные правила

- **R1. Интерес ≠ действие.** Новая запись интереса не регистрирует действие; UI не показывает занятие, которого нет в registry/маршрутах/конфиге.
- **R2. Никаких выдуманных профессий, POI и навыков.** Источник сущности — seed/config/registry. Текст LLM никогда не создаёт профессию, локацию, предмет или навык; валидатор отклоняет неизвестные action/location/item. Новые сущности появляются только отдельным bounded issue с данными.
- **R3. Творчество = объект/факт.** Творческое занятие обязано зафиксировать устойчивый объект мира или записанный факт (строка + событие), а не только текст, портрет или превью.
- **R4. Восемь полей допуска.** Расширение описывает prerequisites, resources, time, verifiable effects, events, memory, visible intentions, autonomy criterion. Без любого поля оно не допускается.
- **R5. Автономия через валидатор.** Кандидат попадает в ranker только после `validate()`; online получает лишь wish-предложение, не enqueue; offline/NPC-решение детерминировано и объяснимо (`reason`, версия весов).
- **R6. Память не обещается заранее.** Memory создаётся только путём `capture_memories` из события и только при `llm.enabled`; событие расширения должно быть добавлено в `IMPORTANCE_MAP` отдельным решением, иначе каталог пишет «память: нет».
- **R7. Личность не меняется от занятия в MVP.** Четыре оси 0..100 каноничны; занятие меняет needs, отношения, объекты, деньги, задачи — но не оси. Медленное изменение через опыт — отдельная будущая спека (см. §9).
- **R8. `gated` ≠ `available`.** Флаг OFF в default/production означает «реализовано, но выключено»; каталог не выдаёт это за доступное по умолчанию.
- **R9. Одна физическая задача.** Расширения проходят общего арбитра; исключение — явно атомарные мгновенные операции (как market/wear).
- **R10. Переиспользование мира.** Расширения этого каталога используют существующие локации, объекты и работы; новые POI/профессии не вводятся.
- **R11. Внешние поездки NPC не открываются автоматически** (`external.npc_utility: false`); ИИ не получает новых внешних прав.
- **R12. Consent, возраст, приватность** действуют без изменений для любых социальных расширений.

## 6. Bounded-направления расширения (`future`, не реализовано)

Каждый пункт — эскиз для будущего issue, а не обещание. Все числа — инженерные defaults для обсуждения.

### 6.1 Творчество (`CREATIVE_WORK`, workshop)

| Поле | Значение |
|---|---|
| Prerequisites | мастерская существует и достижима; нет активной физической задачи; есть 1 × `wood_pile`; свободен слот задачи |
| Resources | 1 `wood_pile`; 120 игровых минут; ёмкость мастерской |
| Time | 120 мин (ActionParams, дефолт) |
| Verifiable effects | материал −1; новый WorldObject `craft_keepsake` (owner = actor, location = workshop, metadata: quality из существующих осей + made_at); TASK_COMPLETED |
| Events | CREATIVE_WORK_COMPLETED (`object_id`, `quality`, `minutes`); TASK_COMPLETED |
| Memory | только если CREATIVE_WORK_COMPLETED добавлен в `IMPORTANCE_MAP`; при LLM off — нет |
| Visible intentions | wish `CREATIVE_WORK` с reason (материал, свобода, интерес creativity) в bubble 033; accept → задача |
| Autonomy criterion | NPC/offline: нет критической потребности, `validate()` ok, affinity-бонус по интересу; детерминированный tie-break; online никогда не enqueue |
| Grounding | workshop, `wood_pile`, WorldObject, market, wishes, events, memory |
| Не обещать | профессию «художник», новый POI, уровни навыка, рост качества |

### 6.2 Социальная жизнь (`SHARED_MEAL`, kitchen)

| Поле | Значение |
|---|---|
| Prerequisites | персонаж на кухне; ≥ 1 ко-локированный живой NPC; на кухне ≥ 2 ед. еды; нет активной физической задачи |
| Resources | 2 ед. кухонной еды; 45 игровых минут |
| Time | 45 мин |
| Verifiable effects | кухонный запас −2; hunger + и social + обоим участникам; affection-delta в Relationship; запись события |
| Events | SOCIAL_INTERACTION (`activity: "shared_meal"`, participants), ITEM_CONSUMED ×2, TASK_COMPLETED |
| Memory | только при добавлении события в `IMPORTANCE_MAP`; при LLM off — нет |
| Visible intentions | wish «разделить трапезу с <имя>» с reason (hunger, social, affection); accept → задача; цель фиксируется на момент решения, как у SOCIALIZE |
| Autonomy criterion | NPC: social < порога или hunger < порога, еда есть, affection цели > refusal; выбор цели детерминирован существующим порядком |
| Grounding | kitchen, food-объекты, CharacterNeeds, Relationship, SOCIALIZE-паттерн |
| Не обещать | новый диалоговый контент, player ↔ player взаимодействия, автоответ NPC |

### 6.3 Ремесло/предпринимательство (`CRAFT_COMMISSION`, workshop)

| Поле | Значение |
|---|---|
| Prerequisites | мастерская; материал; открытый заказ организации/бизнес-структуры; нет активной задачи |
| Resources | материал; 180 игровых минут; счёт бизнес-организации |
| Time | 180 мин |
| Verifiable effects | создан объект с metadata `commission_id`; заказ закрыт; ledger-выплата исполнителю |
| Events | CRAFTED, COMMISSION_FULFILLED; ledger-транзакция |
| Memory | только при добавлении CRAFTED в `IMPORTANCE_MAP` |
| Visible intentions | wish «выполнить заказ <name>» или goal игрока; accept → задача |
| Autonomy criterion | NPC: заказ есть, материал есть, `validate()` ok; игрок — явная команда; цена заказа из конфига, не из LLM |
| Grounding | workshop, business-организация и её счёт, market/ledger, WorldObject |
| Не обещать | владение бизнесом, новые профессии, торг с LLM-ценами |

### 6.4 Дом (`HOME_REST`, home)

| Поле | Значение |
|---|---|
| Prerequisites | в своём доме; нет активной задачи; stress > порога или energy < 100 |
| Resources | время; без расходных материалов |
| Time | 90 мин |
| Verifiable effects | stress −10 (CharacterHealth), energy + небольшое; событие |
| Events | HOME_RESTED |
| Memory | только при добавлении в `IMPORTANCE_MAP` |
| Visible intentions | wish «отдохнуть дома»; accept → задача |
| Autonomy criterion | NPC: stress выше порога; детерминированный приоритет ниже критических потребностей |
| Grounding | home location, CharacterHealth.stress, needs |
| Не обещать | мебель, декорации, новые механики дома |

### 6.5 Исследование (`FORAGE`, island)

| Поле | Значение |
|---|---|
| Prerequisites | на локации island; дневное время и не шторм; нет активной задачи |
| Resources | время; погодные условия |
| Time | 120 мин |
| Verifiable effects | новый WorldObject `berries` или `wood_pile` (quantity 1–2, owner = actor) в текущей локации; детерминированный выход по сезону/погоде |
| Events | FORAGED (`item_type`, `quantity`) |
| Memory | только при добавлении в `IMPORTANCE_MAP` |
| Visible intentions | wish «собрать ягоды/хворост»; accept → задача |
| Autonomy criterion | NPC: голоден и нет еды или нужен материал; `validate()` ok; сезон/погода проверены |
| Grounding | island, object types `berries`/`wood_pile` (уже упоминаются в коде), weather |
| Не обещать | новые POI, рыбалку, животных, открытие карты |

### 6.6 Обучение (`STUDY`, home)

| Поле | Значение |
|---|---|
| Prerequisites | книга/запись (сегодня такого объекта нет) и место; нет активной задачи |
| Resources | объект-книга; 90 игровых минут |
| Time | 90 мин |
| Verifiable effects | **не определены**: без skill-системы нечего проверять. Варианты решения: (a) факт `known_blueprints`, (b) объект-заметка, (c) только memory |
| Events | только после выбора эффекта |
| Memory | возможна, но не заменяет эффект |
| Visible intentions | **не предлагать** до выбора эффекта |
| Autonomy criterion | нет, пока эффект не определён |
| Grounding | home; внешняя покупка существует как механика, но книги в сервисном каталоге нет (`config/default.yaml:281-291`) — нужен отдельный предмет/сервис |
| Не обещать | навыки, IQ, профессии, прокачку |

## 7. Pilot candidates (ровно два)

Оба пилота — `future`, не реализованы здесь. Каждый получает **свой** будущий bounded implementation issue; номера присваиваются оркестратором после принятия каталога и не выдумываются этим документом.

### 7.1 Творческий пилот: `CREATIVE_WORK`

- Границы: одно действие, один объект `craft_keepsake`, одно событие, одно решение о памяти, тесты; без нового POI, профессии, навыка и UI-экрана.
- Acceptance: объект и событие существуют после завершения; при отсутствии материала задача не создаётся; повтор не создаёт второй объект.
- Будущий issue: «044-P1: creativity pilot CREATIVE_WORK» (`pending`, создаётся оркестратором).

### 7.2 Социальный пилот: `SHARED_MEAL`

- Границы: один task type, два участника, расход кухонного запаса, один relationship-delta, одно событие; без изменений диалога и без player ↔ player.
- Acceptance: ровно одна задача через арбитр; запас −2; обоим участникам effects; событие с `activity=shared_meal`; retry не даёт второго эффекта.
- Будущий issue: «044-P2: social pilot SHARED_MEAL» (`pending`, создаётся оркестратором).

Других пилотов этот документ не предлагает.

## 8. Acceptance evidence (план)

Для этого артефакта: Markdown-разбор трёх файлов, валидность относительных ссылок, `git diff --check` (exit 0), `git status --short` (изменения только в этой папке; чужие untracked-файлы других воркеров не трогаются), неизменный HEAD `f310296`. Для будущих пилотов: evidence в их собственных `tasks.md` форматом «команда → observed output → SHA». Сейчас ни одна строка evidence для пилотов не заявляется.

## 9. Отношение к будущим спекам

- **Медленное изменение личности через опыт** (axes/traits drift от повторяющихся занятий) — отдельная будущая спека после MVP; текущий каталог его не проектирует и не обещает. Существующее изменение legacy-traits законами (`LawConfig.enact_traits`) не является обучением на опыте и не расширяется здесь.
- **Skill/прогрессия** не вводится: learning остаётся без эффекта до отдельного решения.

## 10. Gherkin

```gherkin
Feature: Каталог занятий (#404)

  Background:
    Given мир LifeSim с каталогом действий из registry
    And у персонажа до 3 интересов из каталога 12

  Rule: Интерес без поддержанного действия не обещает исполнимого wish

    Scenario: creator не получает творческое действие
      Given у героя интересы creativity, music, learning
      And в registry нет действий с этими интересами
      When герой открывает профиль или список предложений
      Then ни один из этих интересов не предлагает кнопку действия
      And wish с action_type вне registry/маршрутов при accept получает `unavailable`/`unknown_action`, а не задачу
      And «возможно» без bounded issue не показывается

    Scenario: communication имеет реальные действия
      Given у героя интерес communication
      When он пользуется существующими маршрутами
      Then dialogue, messages и partnership доступны по их правилам
      And SOCIALIZE доступен только при social.enabled
      And gated действие не выдаётся за доступное по умолчанию

  Rule: LLM не создаёт профессию, POI или навык

    Scenario: LLM предлагает новую профессию
      Given LLM-ответ предлагает профессию «художник» и точку «галерея»
      When намерение проходит серверную валидацию
      Then профессия и POI не создаются: их нет в seed/config
      And действие отклоняется как unknown action/location
      And сохраняется только безопасное объяснение отказа

  Rule: Творчество = объект/факт

    Scenario: творческое занятие без объекта не результат
      Given CREATIVE_WORK завершился
      Then в мире есть новый WorldObject с owner и location
      And записан CREATIVE_WORK_COMPLETED с object_id
      And одного текста или preview недостаточно для результата

  Rule: Автономия проходит через валидатор

    Scenario: NPC без материала не выбирает творчество
      Given у NPC нет wood_pile и workshop недоступен
      When ranker перебирает кандидатов
      Then CREATIVE_WORK отсутствует в списке
      And NPC не получает задачу обходным путём

  Rule: Медленное изменение личности не в MVP

    Scenario: повтор занятия не меняет оси
      Given герой выполнил CREATIVE_WORK N раз
      When сохраняется снимок личности
      Then четыре оси 0..100 не изменились
      And изменение личности через опыт остаётся будущей спекой

  Rule: Пилоты ограничены

    Scenario: shared meal
      Given на кухне 2 ед. еды и ко-локированный NPC
      When герой принимает wish «разделить трапезу»
      Then создаётся ровно одна задача через арбитр
      And кухонный запас уменьшается на 2
      And оба участника получают social/hunger
      And пишется SOCIAL_INTERACTION с activity=shared_meal
      And повтор с тем же idempotency key не даёт второго эффекта
```

## 11. Open questions

- Номера будущих issue для двух пилотов не присвоены.
- События пилотов не добавлены в `IMPORTANCE_MAP`; решение о памяти принимается в issue пилота.
- Эффект обучения не определён (blueprint-факт / объект-заметка / только память).
- `entertainment` need существует, но без decay/recovery и без действия.
- `wood_pile`/`berries` пока не имеют источника в мире; forage-пилот должен стать им или явно отказаться.
- Включать ли `SOCIALIZE` по умолчанию (`social.enabled`) — решение владельца, не этого каталога.
- Очерёдность пилотов относительно #405 и MVP-приёмки определяет delivery-оркестратор.
