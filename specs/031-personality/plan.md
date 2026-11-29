# 031 — Plan (#398: личность, пресеты, шкалы, интересы, биография)

**Статус:** `pending`. Документационный план; кода не содержит. База `8cd6949af051dc846936c4b8edf1b2f55fe9d6b7`, ветка `feat/398-personality`, 2026-11-29. Контракт — `specs/026-living-personality/spec.md` §2/§8/§9; допуск волны — `specs/030-delivery-roadmap/spec.md` (волна 1, #398 ∥ #399). Реализация — отдельные bounded work orders после `commit approved`; документ не разрешает merge, deploy, production-миграцию и не закрывает #398.

## 1. Current Behavior

- **Персонаж и traits.** `characters` (`backend/app/db/models.py:77`) хранит `biography` и `looks`; `CharacterProfile` (`models.py:117`) — свободный текст; структурированной личности нет. `CharacterTrait` (`models.py:151`) — плоские `(character_id, trait_key, value)`; набор ключей конфигурируется: `config/default.yaml:143` и `config/production.yaml:153` задают `["sociability", "discipline", "risk_tolerance"]`.
- **Создание.** `POST /characters` (`backend/app/api/app.py:639`) принимает name/sex/age/looks/biography/appearance/outfit, вызывает `create_player_character` и коммитит персонажа с companion-записями одной транзакцией (`app.py:681-713`). Игрок получает trait-строки со значением 0 (`backend/app/characters/player.py:166-167`); NPC — случайные −100..100 в фиксированном порядке `rng` (`backend/app/characters/generator.py:128-129`). `tests/m67/test_profile_read_model.py:127-129` пиннит ровно три нулевые строки игрока; `tests/characters/test_generator.py` пиннит детерминизм traits.
- **Чтение.** Owner-only блок `GET /characters/{cid}` (`app.py:1951-2027`) уже отдаёт `traits` списком `{trait_key, value}` в порядке `CharacterTrait.id`; не-владелец новых ключей не получает. `visual/descriptor.py` и `policies/org.py` читают traits как есть — их семантику менять нельзя.
- **Creator draft.** `POST /characters/draft` (`backend/app/api/creator_routes.py`) — единственный существующий LLM-путь креатора: строгая схема 19 ключей (`characters/creator.py`), без записи в БД, rate-limit 5/мин и single-flight. Поле `revision` сейчас только эхо (`creator_routes.py:196,201`), реальной проверки revision нет; черновик личности должен закрыть этот разрыв, не меняя `generate`/`variant` (пины `tests/m120`).
- **Схема.** `Base.metadata.create_all` в `_lifespan` (`app.py:170`) и `bootstrap` (`models.py:801`) создаёт только таблицы; колонки существующих таблиц лечит точечный идемпотентный seam (`ensure_outfit_column` `models.py:735`, `ensure_dialogue_source_column` `models.py:766`). `SchemaMeta` остаётся `0.15.0` для аддитивных изменений (конвенция в комментарии `models.py:142`).
- **Контракт.** 026 §2 уже фиксирует шесть пресетов, четыре оси, каталог интересов, пороги описания, проекцию traits и правила миграции; 030 относит #398 к волне 1 и требует отдельного допуска. Реализации личности в runtime нет.

## 2. Proposed Design

### 2.1 Schema (аддитивно)

Новые таблицы в `db/models.py` (в конец секции персонажей, без правок существующих колонок):

`character_personality` — 1:1 снимок, PK=FK `characters.id` (паттерн `CharacterProfile`/`CharacterAppearance`):

| Колонка | Тип | Правило |
|---|---|---|
| `character_id` | String PK, FK characters.id | одна запись на персонажа |
| `schema_version` | Integer NOT NULL default 1 | версия формы записи |
| `sociability`, `openness`, `organization`, `ambition` | Integer NOT NULL | `CheckConstraint 0..100` |
| `interests` | JSON NOT NULL default `[]` | 0..3 уникальных id, валидация приложением |
| `source` | String NOT NULL | `preset|custom|biography|import` |
| `source_preset_id` | String nullable | id системного/пользовательского пресета-происхождения |
| `internal_model` | JSON nullable | внутренние признаки |
| `model_version` | Integer NOT NULL default 1 | версия внутренней модели |
| `rules_version` | Integer NOT NULL default 1 | версия формул описания/проекции |
| `revision` | Integer NOT NULL default 1 | оптимистическая блокировка |
| `created_at`, `updated_at` | Integer NOT NULL | game/real timestamp по конвенции |

`character_personality_presets` — пользовательские именованные пресеты: `id` PK autoincrement, `user_id` FK `users.id` NOT NULL, `name` String(40) NOT NULL, `name_key` String(40) NOT NULL (trim+casefold), четыре оси Integer с тем же CheckConstraint, `interests` JSON, `source_preset_id` nullable, `created_at`/`updated_at`; `UniqueConstraint(user_id, name_key)` — уникальное имя в пределах аккаунта. Системные пресеты в БД не хранятся: они константы кода, поэтому их нельзя изменить/удалить через API.

Схема остаётся аддитивной: `create_all` создаёт обе таблицы; новых колонок в существующих таблицах нет, поэтому новый `ensure_*`-heal не нужен. Правило на будущее: любая новая колонка идёт через PRAGMA-гейт по образцу `ensure_outfit_column`, без alembic. `SchemaMeta` не бампается (конвенция проекта), версия формы личности — в записи.

### 2.2 Чистый модуль `backend/app/characters/personality.py` (новый)

Без FastAPI/DB-зависимостей на уровне импорта; DB-функции принимают `Session`:

- Константы: `AXIS_KEYS`, `AXIS_BOUNDS = 0..100`, `NEUTRAL_AXES = 50/50/50/50`, `SYSTEM_PRESETS` (frozen, ровно шесть из 026 §2), `INTEREST_CATALOG` (12 id + русские подписи), `DESCRIPTION_BANDS = ((0,30,"low"),(31,69,"mid"),(70,100,"high"))`, `PRESET_NAME_MAX = 40`.
- Валидация: `validate_axes(dict)`, `validate_interests(list)`, `validate_preset_name(str)`, `normalize_preset_name(str)`; ошибки — `ValueError` с клиент-безопасным текстом (маршрут → 422).
- Детерминизм: `describe_personality(axes, interests, rules_version) -> str` — фраза на каждую ось по band + интересы в порядке каталога; одинаковый вход → одинаковые байты; текст не выдумывает факты биографии.
- Проекция: `project_traits(session, character_id, axes, configured_keys)` обновляет только существующие строки ключей `sociability`/`discipline`/`curiosity` **если ключ есть в конфиге**; `ambition` не проецируется; прочие ключи не трогаются; значения клампятся −100..100.
- Снимок: `create_snapshot(session, character_id, payload) -> CharacterPersonality` — копирует пресет/оси/интересы, `revision=1`, источник; повторный вызов для существующей строки — `ValueError` (идемпотентность обеспечивает вызывающий).
- Миграция: `derive_axes_from_traits(rows)` (round((t+100)/2), отсутствующий/невалидный → 50, ambition 50), `backfill_legacy_personality(session, apply=False) -> report` (scan/insert/skip/invalid; только INSERT отсутствующих, без UPDATE существующих и без записи traits), CLI `python -m app.characters.personality backfill --db PATH [--dry-run]` (по образцу `simulation/cli.py`, `argparse`).
- Draft: `validate_personality_draft(payload)` — strict-схема `{axes, interests, explanation}` (оси 0..100, 0..3 интереса, explanation ≤1000), неизвестные/лишние ключи → `ValueError`.

### 2.3 API-контракт (`api/app.py`, `api/creator_routes.py`)

| Метод / путь | Доступ | Поведение |
|---|---|---|
| `POST /characters` (расширение `CharacterIn`) | auth | необязательный `personality`: `{"preset": "<id>"}` или `{"axes": {...}, "interests": [...]}`; отсутствие → neutral; одновременно preset и axes → 422; чужой/неизвестный preset → 422; снимок пишется в той же транзакции, что персонаж |
| `GET /characters/{cid}` (расширение) | владелец | owner-only `personality`: оси, интересы, description, source, source_preset_id, schema_version, rules_version, revision; `traits` остаётся |
| `PATCH /characters/{cid}/personality` | владелец | тело `{axes, interests, revision}` или `{preset, revision}`; revision обязателен и должен совпасть, иначе 409 и ноль записи; для ещё не мигрированного персонажа `revision=0` разрешает лениво создать snapshot с `revision=1`; успех → revision+1, пересчёт описания и проекции; no-op семантики toggle нет |
| `GET /personality/presets` | auth | `{"system": [...6...], "custom": [...только свои...], "interests": [...]}`; системные помечены readonly |
| `POST /personality/presets` | auth | создать свой пресет; duplicate `name_key` → 409; системный id зарезервирован → 422 |
| `PATCH /personality/presets/{id}` | владелец | изменить name/axes/interests; чужой → 404; системный id → 404 |
| `DELETE /personality/presets/{id}` | владелец | удалить; персонажи сохраняют свои снимки; чужой/системный → 404 |
| `POST /characters/draft` (новая `operation: "personality"`) | auth | `{biography 1..2000, revision ≥0, axes?, interests?}` → `{draft: {axes, interests, explanation}, revision}`; без записи в БД; `generate`/`variant` не изменяются |

Коды: 401 без сессии; 403 — персонаж не принадлежит; 404 — неизвестный/чужой пресет (не раскрывает существование); 409 — stale revision или duplicate имя; 422 — форма/диапазоны/каталог; для draft — существующие 429/502/503/504. Валидация выполняется до записи; `PATCH` коммитит снимок и проекцию вместе.

### 2.4 Создание персонажа и NPC

- `characters/player.py:create_player_character(..., personality=None)`: после `session.flush()` персонажа — `create_snapshot(...)`; trait-строки пишутся как сегодня для `settings.population.trait_keys`, значения сконфигурированных проектируемых ключей берутся из формулы (neutral → 0), остальные 0. Так `tests/m67` (нейтральное создание) видит те же три нуля, а кастомный пресет даёт ненулевые `sociability`/`discipline`.
- `api/app.py:create_character`: валидирует `personality` до вызова, передаёт в `create_player_character`; companion-запись и снимок попадают в существующий единый commit.
- `characters/generator.py`: после trait-строк — `create_snapshot` из уже вытянутых значений (S/P из traits, openness 50, ambition 50, интересы `[]`, `source="custom"`); **никаких дополнительных `rng`-вызовов**, порядок значений не меняется. Проекция при генерации не пишется (traits остаются байт-идентичными).
- Мигрированные/старые персонажи без записи: read path отдаёт нейтральную личность (50/50/50/50, без интересов, revision 0) и не создаёт строку неявно.

### 2.5 Миграция

- Backfill — отдельная команда, не startup-hook: `create_all` только создаёт таблицы. `backfill_legacy_personality(session, apply=False)` идёт батчами, читает `CharacterTrait` всех персонажей без записи, вставляет снимок по R9; `source="import"`, `revision=1`.
- Идемпотентность: `INSERT` только при отсутствии строки; существующие снимки не обновляются; traits/биография/история не пишутся. Повторный запуск: `inserted=0`, дампы затронутых таблиц идентичны.
- Local rehearsal: копия/fixture-БД (`python -m tests.m398.fixture_db /tmp/opencode/m398/rehearsal.db`), dry-run → apply → python-дамп выбранных таблиц (`character_personality`, `character_traits`, `characters`, `character_profiles`, `world_events`) → повторный apply → второй дамп; diff обоих дампов и counts до/после, проверка неизменности биографий. Rollback репетиции — восстановление копии/удаление scratch.
- Production: только lane B отдельным scope — backup, dry-run отчёт, apply, повторный apply, проверка counts/hash; rollback — восстановление backup. В PR #398 production-прогон и deploy не выполняются.

### 2.6 LLM draft / revision

- Запрос строго явный (кнопка «разобрать биографию»), не на slider/save. Промпт: биография текущего пользователя + текущие оси/интересы + каталог id; без данных других игроков и секретов; bounded-схема, `max_chars` существующего транспорта, timeout.
- Сервер валидирует ответ (`validate_personality_draft`) и возвращает `revision`, с которым черновик был построен. Применение — только `PATCH /characters/{cid}/personality` с тем же revision; при изменении личности между запросом и применением — 409, черновик отбрасывается.
- Транзакция не удерживается во время инференса: draft-маршрут не открывает writes вовсе; PATCH проверяет revision и пишет одной транзакцией.
- LLM off/timeout/invalid → 503/504/502 и ручной путь; конституционный Tier 1/2 (поправка #316) не расширяется. Существующие limiter/single-flight переиспользуются, без нового планировщика.

### 2.7 Change Map

| Path | Change | Requirement |
|---|---|---|
| `backend/app/db/models.py` | +`CharacterPersonality`, +`CharacterPersonalityPreset` (аддитивно, в конец секции); без правок существующих таблиц; `SchemaMeta` не меняется | R1, R5 |
| `backend/app/characters/personality.py` (new) | константы, валидация, описание, проекция, снимок, backfill + CLI | R2–R9 |
| `backend/app/characters/player.py` | необязательный `personality` в создании; снимок + проекция в текущей транзакции; neutral сохраняет нули | R1, R8, R10 |
| `backend/app/characters/generator.py` | снимок NPC из уже вытянутых traits; без новых `rng`; интересы `[]` | R11 |
| `backend/app/api/creator_routes.py` | `operation: "personality"`: валидация запроса/ответа, revision-binding, существующие лимиты; `generate`/`variant` без изменений | R7 |
| `backend/app/api/app.py` | `CharacterIn.personality`; owner-only `personality` в `GET /characters/{cid}`; `PATCH /characters/{cid}/personality`; CRUD `/personality/presets`; tenant-проверки | R1, R5, R7, R10 |
| `tests/m398/**` (new) | RED/GREEN-тесты P01–P03, регресс-контракты, миграция дважды, revision race | AE1–AE3 |

Вне change map: UI (`app.js`, `style.css`), конфиг trait_keys, `visual/*`, `policies/*`, presence/арбитр, deploy-файлы.

### 2.8 Risk Profile

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Конфликт с #399 в общих `db/models.py`/`api/app.py` | high (параллельная волна) | medium | только аддитивные блоки; новые классы в конец, маршруты отдельным блоком; не трогать `control_mode`/actions; координировать порядок merge, перечитывать файл перед правкой |
| Пин `tests/m67` на три нулевых trait | medium | high | neutral-дефолт проецируется в 0; набор traits остаётся конфиг-driven; регресс-команда обязательна |
| Детерминизм генератора ломается новым `rng` | medium | high | снимок NPC выводится из уже вытянутых значений; `tests/characters` в гейте |
| Устаревший LLM-ответ затирает свежую личность | medium | high | revision в запросе/ответе/`PATCH`; 409 без записи; тест гонки |
| Случайная/массовая миграция портит данные | low | high | только INSERT отсутствующих; dry-run отчёт; два прогона с diff; backup/rollback lane B |
| Утечка чужих пресетов/биографий | low | high | owner/tenant-проверки на каждом маршруте; чужой id → 404; промпт только из ввода текущего пользователя |
| Расхождение описания после смены правил | medium | low | `rules_version` в записи; детерминированные band-функции и пины границ 30/31/69/70 |
| Интересы воспринимаются как обещание механики | medium | low | каталог не регистрирует действия; тест на отсутствие новых tasks/events |
| Дубли/расхождение системных пресетов | low | medium | один frozen-источник в коде, тест exact-таблицы 6×4+интересы |

### 2.9 Test Design

- `tests/m398/test_presets.py` — системные шесть (exact значения/интересы), neutral custom, создание/изменение/удаление своего пресета, duplicate имя → 409, чужой/системный id → 404, список без чужих, копия системного не меняет оригинал.
- `tests/m398/test_axes_interests.py` — границы 0/100, −1/101, bool/float/str, 0..3 интереса, дубли, id вне каталога, неизменность snapshot после правки пресета.
- `tests/m398/test_description.py` — band-границы 30/31 и 69/70, стабильные байты, отсутствие выдуманных фактов, нейтральность.
- `tests/m398/test_character_api.py` — создание с пресетом/осями/neutral, read model owner-only, не-владелец без новых ключей, `PATCH` revision-конфликт (два запроса с одним revision → ровно один 200, второй 409), проекция только сконфигурированных ключей, `risk_tolerance` не тронут.
- `tests/m398/test_biography_draft.py` — fake transport через `app.state.llm_transport_factory`; draft не пишет БД; LLM off 503; timeout 504; invalid output 502; revision race 409; slider-сохранение не вызывает транспорт (счётчик вызовов).
- `tests/m398/test_migration.py` — legacy-персонажи (traits/биография/события), derive-формулы, unknown→50, сохранение всех таблиц, второй прогон `inserted=0` и идентичный снимок; пустая БД; уже мигрированный персонаж не перезаписывается.
- `tests/m398/fixture_db.py` — построение populated legacy-БД для локальной rehearsal миграции; не использует рабочие данные.
- Regression: `tests/m67`, `tests/m120`, `tests/characters` без правок; integration: реальный `TestClient` + sqlite fixture; manual/runtime: local rehearsal дважды (см. tasks). Browser evidence не в scope — UI не реализуется.

## 3. Correct-Course Check

- Отдельная таблица вместо JSON-колонки в `characters`: не требует ALTER/heal, даёт 1:1-снимок, версии и CheckConstraint без риска для legacy-строк.
- Запись личности вместо переиспользования `CharacterTrait` как канона: traits остаются производной проекцией, нет второго редактируемого источника и не ломаются потребители (`descriptor`, `policies`).
- Системные пресеты в коде, а не в БД: неизменяемость и версионирование гарантированы без админ-поверхности; пользовательские — в БД с tenant-ключом.
- Backfill отдельной командой, а не в старте приложения: массовая запись не происходит неявно, lane-B гейт и rollback сохраняются.
- Draft не на slider: стоимость, недетерминизм и гонки исключены; revision-binding делает LLM-предложение безопасным.
- Интересы как ярлыки, не как каталог действий: не обещаем механику, которую реализует #404/#401.

## 4. Verification and Gates

- Документационный scope проверяется `git diff --check`, `git status --short` и readback трёх файлов; production-тесты в этом work order не запускаются.
- Реализация: RED-first на каждый пункт, затем GREEN; `uv run pytest -q -rs tests/m398`, `uv run pytest -q tests/m67 tests/m120 tests/characters`, `bash scripts/check.sh`; миграция дважды с diff; независимый review; зелёные CI `gate`/`gitleaks`/`pip-audit` и protected-action validator; merge — только оркестратор после `commit approved`. Deploy и production-миграция — вне #398, отдельные lane-A/lane-B гейты.
