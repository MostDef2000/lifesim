# 045 — Visual memory: наблюдения и рендеры (#471/#472, PR-3)

**Статус:** SDD-спека PR-3 (PR-3A + PR-3B1 + PR-3B2) на ветке `feat/visual-memory-pr3`, база `2db5896b28fa46e66ea1e27e23850a351e8056ad`; код и тесты PR-3 лежат в рабочем дереве без коммита (uncommitted). Документ описывает реализованное поведение; нормативный источник — код и тесты в дереве. Флаги `visual.observations_enabled` и `llm.visual_prompt_enabled` по умолчанию **OFF**; production-миграция и deploy не выполнялись и остаются отдельными гейтами. PR-5 (lens UI), PR-6 (Exila), PR-7 (diary) и sharing между игроками вне скоупа.

## 1. Outcome

- Наблюдение — серверный детерминированный снимок видимого состояния (target, area, camera, environment, scene, references) и его хеши; одинаковое видимое состояние не перерисовывается и переоткрывается без нового FLUX-вызова.
- FLUX-рендер выполняется off-loop worker'ом с ограниченной очередью и claim-fence; расходы (ref Qwen/FLUX) идут только после допуска; ошибки честно терминальны (`failed`/`unavailable`) и не меняют состояние мира.
- У наблюдения есть провенанс: какой промпт и источник промпта, seed, какие референсы потреблены, какая модель/LoRA/граф реально отработали (по заголовкам адаптера), размеры и sha256 результата.
- Историческое наблюдение остаётся доступным; устаревание (`stale_reason`) вычисляется лениво по текущему committed-состоянию и фиксируется липко, но не удаляет и не перерисовывает снимок.
- Приватность: публичный bundle может делить один рендер между наблюдателями, но строка наблюдения и приватные входы (clarification, свой объект/персонаж, приватный родитель) никогда не разделяются; чужой альбом/файл — 404, чужой персонаж в списке — 403.
- Удаление аккаунта каскадно чистит наблюдения наблюдателя, зависимых потомков и осиротевшие рендеры; файлы удаляются после коммита best-effort.

## 2. Scope

- **Included (PR-3A):** `backend/app/db/models.py` — таблицы `visual_observation_renders`, `visual_observations`, аддитивные колонки `WorldObject.visual_instance_id` / `appearance_version` + частичный unique-index + `ensure_world_object_visual_columns`; `backend/app/config/config.py` — поля `VisualConfig`/`LlmConfig` (дефолты OFF); `backend/app/visual/observation_snapshot.py` (нормализация, видимость, snapshot/hash/dedupe/seed, privacy scope); `backend/app/visual/observations.py` (reservation, claim/finalize/fail/unavailable, staleness, deletion helper); schema-пины `tests/db/test_bootstrap.py`, `tests/m186/test_partnership.py` (55 → 57 таблиц).
- **Included (PR-3B1):** `backend/app/api/observation_routes.py` (5 роутов под флагом); `backend/app/visual/observation_worker.py` (off-loop consumer, prompt freeze, reference precedence, FLUX-вызов, финализация); `backend/app/visual/observation_prompt.py` (шаблон, опциональный Qwen с бюджетом, closed `prompt_source`); `backend/app/visual/store.py` (атомарные flat-файлы наблюдений); `backend/app/visual/transports.py` (`generate_with_metadata`, `extract_effective_metadata`); `deploy/comfy_adapter.py` (provenance-заголовки `/generate`); `backend/app/api/app.py` (lifespan consumer, регистрация роутов, account-deletion cascade).
- **Included (PR-3B2):** `tests/visual_memory/{conftest,test_snapshot_hash,test_observations_service,test_schema_heal,test_visual_config,test_api_integration}.py`; эта SDD-папка (`spec.md`, `plan.md`, `tasks.md`).
- **Excluded:** lens UI (PR-5); Exila (PR-6); diary (PR-7); sharing/публичная галерея чужих наблюдений; production-миграция и deploy; live Qwen/FLUX smoke; изменение legacy-портретных/сценовых визуальных роутов; переписывание `VisualAsset`; подъём `SchemaMeta` (остаётся `0.15.0`); alembic.
- **Protected boundaries:** существующие визуальные ассеты, `VisualAsset`, портретные/сценовые роуты, descriptor и его negative не переписываются. Worker пишет только подсистему наблюдений (`visual_observation_renders` / `visual_observations` и файлы), не состояние симуляции и не `WorldEvent`. Legacy-контракт `FluxTransport.generate` сохранён (bytes-only); `reference_b64`-граф адаптера и PNG-тело не меняются.

## 3. Non-goals (явно)

- **Нет sharing приватных наблюдений.** Публичный scope делит только render-строку для одинакового публичного bundle; строка наблюдения у каждого наблюдателя своя. Clarification/owned target/player character/приватный родитель навсегда остаются `character:<observer_id>`.
- **Нет блокировки tick и heartbeat.** Рендер идёт в отдельном daemon-thread, ни одна DB-транзакция не охватывает сетевой вызов.
- **Нет генерации без запроса.** Рендер создаётся только `POST /visual/observations`; worker обрабатывает `pending`-строки, не создаёт наблюдения сам.
- **Нет выдуманных фактов в промпте.** Шаблон и Qwen-brief строятся только из committed snapshot; сырой `object_metadata`, traits, memories, приватные сообщения, скрытый инвентарь и канонические референсы чужих игроков исключены.
- **Нет авто-перерисовки.** Изменение мира делает историческое наблюдение stale, но не запускает новую генерацию; новое наблюдение — отдельный запрос.
- **Нет нового UI в PR-3.** Lens UI — PR-5; роуты дают данные, но не экран.
- **Нет production-деплоя/миграции.** Флаги OFF по умолчанию; включение на существующей БД требует отдельного гейта (см. plan.md § Known gaps: heal не подключён в lifespan).

## 4. Термины и контракт

| Понятие | Значение |
|---|---|
| Observer | персонаж-наблюдатель (`Character.id`), чей владелец запрашивает наблюдение |
| Target kind | закрытый набор `world_object`, `character`, `location`, `region` |
| Contract | строка `visual-memory-v1` в snapshot и provenance |
| Render | строка `visual_observation_renders`, общий результат для `(world, scope, dedupe)` |
| Observation | строка `visual_observations` одного наблюдателя для его `dedupe_key` |
| Scope key | `world:<world_id>` (все входы публичны) или `character:<observer_id>` (иначе) |
| Dedupe key | sha256 канонического JSON цели/видимого состояния/камеры/области/референсов/clarification |
| Visible state hash | sha256 канонического JSON `snapshot` |
| Status render | `pending`, `ready`, `failed`, `unavailable` (CHECK) |
| Error code | `timeout`, `transport_error`, `invalid_output`, `prompt_error`, `storage_error`, `too_large`, `cancelled`, `unknown`; worker расширяет `reference_missing`, `interrupted` |
| Stale reason | `target_missing`, `observer_moved`, `target_moved`, `appearance_changed`, `historical_parent`, `scene_changed` |

## 5. Нормативные правила

### R1. Идентичность и версии внешности

- `WorldObject`: `visual_instance_id` (String(36), uuid4, nullable до heal) и `appearance_version` (Integer NOT NULL default 1). Частичный unique-index `uq_world_objects_visual_instance_id` допускает много NULL, но запрещает дубли заполненных токенов; heal никогда не перегенерирует уже заполненный токен. Перенос/сплит количества: тест фиксирует, что исходный объект сохраняет токен, а новый разделённый объект получает новый токен и новый `dedupe_key` (`test_snapshot_hash.py::test_split_identity_semantics_at_snapshot_level`).
- Персонаж: `appearance_version` — детерминированный sha256-fingerprint подтверждённой визуальной презентации (id, имя, пол, возраст, `looks`, `appearance` anatomy, `custom_clothing`, эффективный режим одежды `outfit`, worn-предметы, разрешённый `canonical_asset_id`). Traits, memories, biography и приватные поля не читаются.
- В `target` snapshot попадают `kind`, `id`, `instance_id`, `appearance_version` (для character — fingerprint, для location/region — `None`). Для legacy-строки мира без токена используется детерминированный fallback `legacy-world-object-<id>` (heal заполняет uuid4).

### R2. Snapshot, канонический JSON, видимость

- `canonical_json` — UTF-8 JSON с отсортированными ключами, компактными разделителями, NFC-нормализацией строк, `allow_nan=False`; неупорядоченные списки сортируются вызывающим кодом по стабильной идентичности.
- Snapshot (`contract: visual-memory-v1`) содержит: `world_id`, `environment` (`location {id,type,name}`, `lighting` bucket, `weather`), `camera`, `area`, `target`, `scene` (`characters` + публичные `objects`, отсортированы), `references` (отсортированный уникальный список), `lineage` (метаданные родителя или `null`).
- Геометрия: `area` — `full`, `point` (кроп 20% от кадра 10000, координаты квантованы к 10), `rect` (x,y ≥ 0, w,h > 0, в пределах [0,10000], квантование к 10, минимум 10); `camera` — `view scene|detail|macro|inventory`, `yaw mod 360` квантован к 15, `pitch` clamp [-90,90] квантован к 15, `zoom` clamp 1..8. Некорректный ввод → `ValueError` (роут → 422).
- `lighting_bucket` совпадает с границами descriptor `_time_of_day` (morning 5–12, afternoon 12–18, evening 18–22, night иначе); `weather` — `describe_weather(WeatherState дня)` или `"clear"`.
- Видимость: `location` — только текущая локация наблюдателя; `world_object` — тот же мир и (не принадлежит никому и в локации наблюдателя, либо принадлежит наблюдателю); `character` — тот же мир, жив, co-located; свой персонаж допустим; канонический референс чужого player-персонажа исключён; `region` — только из авторизованного родителя (иначе `LookupError` → 404). Недоступный target → `LookupError`.
- В snapshot и хеши **никогда** не входят: сырой `object_metadata` (только whitelisted `worn`/`slot`), traits, memories, приватные сообщения, скрытый инвентарь, request id, абсолютные timestamp'ы (только bucket освещения), queue/generation timestamp'ы, seed и настройки модели.
- `visible_state_hash = sha256(canonical_json(snapshot))`.
- `dedupe_key = sha256(canonical_json({contract, world_id, target:{kind,instance,appearance_version}, visible_state_hash, camera, area, source_frame_sha256, reference_versions, clarification}))`. Clarification меняет dedupe, но не `visible_state_hash`.
- `seed = int(sha256("visual-memory-seed-v1:" + dedupe_key)[:8], "big") & (2**63 - 1)` — воспроизводимый 63-битный seed.

### R3. Дедупликация, резервирование, повторное открытие

- Render уникален по `(world_id, scope_key, dedupe_key)`; observation уникален по `(world_id, observer_character_id, dedupe_key)`.
- `reserve_observation` — транзакционный insert-or-fetch: существующая observation возвращается с `reused=True`; существующий render в том же scope переиспользуется (новая observation для другого наблюдателя того же публичного bundle, либо та же observation); уникальные конфликты SQLite обрабатываются через `IntegrityError` + повторное чтение победителя; in-process гонки сериализуются stripe-lock'ами по `(world, scope, dedupe)`.
- Кэш проверяется **до** списания бюджета/квоты. Повторный `POST` по неизменному состоянию не запускает новый FLUX/Qwen: `ready` → 200 `reused: true`, `pending` → 202 `reused: true`, терминальный без `retry` → 200 `reused: true`.
- Одновременные идентичные запросы создают ровно одну render-строку, одну observation-строку, один prompt-attempt и один FLUX-вызов (`test_api_integration.py::test_concurrent_identical_posts_reserve_one_render_and_one_prompt`).

### R4. Устаревание

- Устаревание вычисляется лениво при чтении (GET и DTO) и никогда не удаляет наблюдение и его файл.
- Порядок причин (первое совпадение): `target_missing` (сущность удалена/мертва/чужая) → `observer_moved` (наблюдатель исчез или сменил локацию) → `target_moved` (target ушёл из локации снимка или сменил ownership/доступность) → `appearance_changed` (проекция/версия внешности отличается от сохранённой) → `historical_parent` (родитель удалён/устарел или его причина устаревания) → `scene_changed` (освещение, погода или co-located сцена изменились).
- Первый переход в stale липкий: `stale_at` и `stale_reason` сохраняются в строке; последующие вызовы возвращают их же, даже если мир вернулся к прежнему виду.

### R5. Провенанс

- `provenance` render-строки (JSON) начинается с `{contract, observer_character_id, seed, target {kind,id,instance_id,appearance_version}, parent_observation_id}` (от 3A) и дополняется worker'ом:
  - статические поля до сети: `schema: 1`, `description`, `prompt_source`, `prompt_model`, `prompt`, `negative`, `seed`, `requested_model`, `requested_size`, `started_at`;
  - `references: [{kind, version, consumed}]` (sha256 исходного файла; consumed=true только у выбранного референса);
  - итог: `effective_model`, `lora`, `workflow_kind`, `workflow_version`, `workflow_reported`, `completed_at`, `result {sha256, width, height, size_bytes}`.
- `prompt_source` — закрытый enum: `qwen`, `template_disabled`, `template_budget`, `template_timeout`, `template_invalid`, `template_transport_error`.
- `error_code` валидируется закрытым enum; `observations.py` проверяет 3A-набор, worker дополнительно пишет `reference_missing` и `interrupted` через собственный claim-fenced CAS (`_mark_unavailable_ext`).

### R6. Qwen-промпт и бюджет (отдельное пространство от FLUX)

- Шаблонный промпт — детерминированный английский текст только из committed snapshot (target, focus/area, camera, weather, lighting, action, scene context) плюс guardrail-negative из `descriptor.compose_negative(_PROFILE_CANONICAL_NEGATIVE)`.
- Qwen вызывается только когда одновременно `llm.visual_prompt_enabled` и `llm.enabled`. Модель — `llm.visual_prompt_model`, иначе `llm.model_tier2`; timeout — `visual_prompt_timeout_sec` (валидатор 15..30, дефолт 20).
- Бюджет — на UTC-сутки: глобально `visual_prompt_max_per_day` (200) и на requesting user `visual_prompt_max_per_user_per_day` (30); запрос атрибутируется через самое раннее связанное observation → observer → `user_id`. Учитываются render'ы с заполненным `prompt_attempted_at`.
- Резервирование попытки транзакционное: `prompt_attempted_at` ставится под claim-токеном **до** сетевого вызова; сеть идёт без открытой транзакции. При retry финальный промпт уже заморожен в provenance — Qwen повторно не вызывается.
- Ответ Qwen парсится строго: JSON-объект ровно с одним полем `prompt` (строка), ответ ≤ 2400 символов, промпт ≤ 1600 символов; любая ошибка/таймаут/транспорт-ошибка → шаблон + соответствующий `template_*` source (`qwen` только при успехе).

### R7. FLUX-референсы и provenance-заголовки адаптера

- Приоритет референсов: `parent_crop` (рендер родительского observation, кроп по area текущего запроса) → `legacy_source` (asset из `references[kind=legacy_source]`, кроп по area) → `canonical_portrait` (канонический портрет target-персонажа, без кропа) → none. Берётся первый кандидат; остальные только хешируются в provenance (`consumed: false`). Нечитаемый обязательный референс → `unavailable`/`reference_missing`; нет кандидатов → рендер без референса.
- Референс ограничивается по размеру: max сторона 1024, max пикселей 24 000 000; PNG результата проверяется (magic, verify, размеры, лимит `observation_max_result_bytes`).
- Адаптер `/generate` на success добавляет заголовки: `X-Lifesim-Workflow-Version: observation-graph-v1`, `X-Lifesim-Effective-Model` (Kontext UNet при reference, иначе resolved model), `X-Lifesim-Effective-Lora` (basename известной LoRA или `none`), `X-Lifesim-Workflow-Kind` (`kontext`|`txt2img`). PNG-тело не меняется.
- `transports.extract_effective_metadata` читает `X-Lifesim-Workflow-*`/`X-Lifesim-Effective-*` с ответа (прочие суффиксы нормализуются в `workflow_*`/`effective_*`, пустые значения пропускаются). Старый адаптер без заголовков даёт `{}` → worker пишет `workflow_version="unknown"`, `workflow_reported=false`; при отсутствии заголовка LoRA в provenance пишется настроенная `observation_lora` или `null`.
- `StubFluxTransport.generate_with_metadata` возвращает пустые метаданные; legacy `generate` сохраняет bytes-only контракт.

### R8. Приватность и изоляция

- Каждый роут проверяет `visual.observations_enabled` (иначе 503) и для мутирующего `POST` — наличие consumer'а (иначе 503 «observation consumer unavailable»).
- Наблюдение принадлежит владельцу observer-персонажа: чужое наблюдение (GET/file/fragment) → 404 без утечки; листинг чужого/не своего персонажа → 403; несуществующий/чужой observer при создании → 404/403.
- `scope_key = world:<world_id>` и `access_scope = public` только когда все входы публичны; иначе `character:<observer_id>` / `private`. Приватность родителя наследуется и не может ослабнуть; приватный вход (clarification, explicit refs, source frame, приватный родитель, owned world_object, свой character, любой player character, player character в сцене, player canonical ref) переводит bundle в private.
- Строка observation каждого наблюдателя изолирована даже при общем публичном render'е (чужой GET → 404; NPC-строка недоступна игрокам). Файлы наблюдений отдаются с `Cache-Control: private, no-store`.
- Имена файлов — `obs-<32hex>.png` / `fragment-<32hex>.png` (uuid4 hex, regex-проверка + traversal guard `AssetStore._resolve`); запись атомарная через временный sibling + `fsync` + `os.replace`.

### R9. Worker, лимиты, отказ генератора

- Consumer — один daemon-thread `vl1-observation-consumer`, стартует в lifespan только при `visual.observations_enabled`, останавливается на shutdown; poll 2 s, wake-event после резервирования; собственные сессии на шаг; стартовая ревизия просроченных claim'ов помечает их `unavailable`/`interrupted`.
- Claim render'а — условный UPDATE только `pending`-строки без live-claim (claim отсутствует или `claimed_at <= now - claim_window`); новый claim получает uuid-токен; `attempt` увеличивается при перехвате. `finalize_render`/`fail_render`/`mark_unavailable` фиксируют исход только при совпадении `claim_token` CAS; устаревший токен — молчаливый `False`.
- Claim window `observation_claim_window_sec` (600 s). Таймаута FLUX — `observation_timeout_sec` (240 s), размер `observation_image_size` (`512x512`), модель/LoRA — `observation_model`/`observation_lora` (копия конфига, никогда не портретный LoRA).
- Лимиты допуска нового поколения (кэш-хит их не тратит): `observation_rpm` (3/мин на пользователя, окно 60 s в процессе, иначе 429 + `Retry-After`), `observation_max_pending` (16 глобально), `observation_max_pending_per_user` (2), `observation_max_bytes_per_user` (268 435 456 = 256 MiB: размеры render'ов + fragment-файлы). Отказ допуска → 429 с `Retry-After`; «никогда не эвиктить».
- Отказ генератора: исключение транспорта → `failed` с `timeout`/`transport_error`; битый/слишком большой PNG → `failed` `invalid_output`/`too_large`; ошибка записи файла → `failed` `storage_error`; нечитаемый обязательный референс → `unavailable` `reference_missing`; просроченный claim на старте → `unavailable` `interrupted`. Наблюдение и уже записанные файлы при этом не исчезают; состояние мира и события не меняются. Для терминальных `failed`/`unavailable` клиент может попросить новое поколение `retry: true` (допуск, сброс в `pending`, `attempt += 1`, возврат 202); `retry: true` для `ready`/`pending` или без существующего наблюдения → 409; замороженный промпт переиспользуется.

### R10. Альбом, удаление и каскад

- `GET /characters/{cid}/observations` — альбом наблюдений персонажа: только владелец (иначе 403/404); `limit` 1..100 (дефолт 30), `cursor` — id-курсор вниз, ответ `{items, next_cursor}`; newest first; DTO без `generation`-деталей.
- DTO наблюдения: `id`, `observer_character_id`, `target {kind,id}`, `status`, `asset` (только `ready`: `url`, `mime=image/png`, `width`, `height`), `fragment_url`, `error_code`, `retryable` (`failed`/`unavailable`), `is_current`, `stale_reason`, `created_at`, `captured_game_ts`; на одиночных POST/GET добавляется `generation {prompt_source, completed_at}` или `null`.
- Удаление аккаунта (`_delete_user_cascade`) внутри той же транзакции удаляет наблюдения наблюдателя + зависимых потомков (child-first), затем render'ы, оставшиеся без единого наблюдения; возвращает пути fragment'ов и осиротевших render'ов для best-effort unlink после коммита. Общий render сохраняется, пока на него ссылается другой наблюдатель.
- Схема аддитивна: `SchemaMeta` остаётся `0.15.0`; счётчик таблиц `55 → 57` закреплён в `tests/db/test_bootstrap.py` и `tests/m186/test_partnership.py`; heal `ensure_world_object_visual_columns` идемпотентен (PRAGMA gating, частичный unique index, backfill только NULL-токенов).

## 6. Acceptance Evidence (mapping на `tests/visual_memory/`)

| Правило / сценарий | Тесты (`tests/visual_memory/`) |
|---|---|
| R1/R2 snapshot, NFC/JSON, геометрия, камера, освещение | `test_snapshot_hash.py`: `test_canonical_json_key_order_nfc_and_compact`, `test_canonical_json_rejects_nan`, `test_unordered_reference_lists_are_sorted_by_stable_identity`, `test_geometry_normalization_and_quantization`, `test_geometry_invalid_inputs_raise`, `test_camera_bucketing`, `test_clarification_normalization`, `test_lighting_buckets_match_descriptor_boundaries` |
| R2 видимость и приватные поля | `test_snapshot_hash.py`: `test_visibility_location_and_inaccessible_raises`, `test_visibility_world_object_rules`, `test_visibility_character_rules`, `test_region_requires_parent_lineage_and_inherits_privacy`, `test_observation_snapshot_excludes_private_and_raw_fields` |
| R1/R2 хеши и dedupe/seed, identity split | `test_snapshot_hash.py`: `test_hash_unchanged_for_irrelevant_ticks_and_events`, `test_hash_changes_on_visible_state_change`, `test_clarification_changes_dedupe_not_visible_hash_and_privacy`, `test_dedupe_formula_and_seed_determinism`, `test_scope_classification_and_foreign_player_reference_exclusion`, `test_parent_private_lineage_never_weaker`, `test_split_identity_semantics_at_snapshot_level` |
| R3 reservation/повтор/гонки | `test_observations_service.py::test_reserve_is_idempotent_and_shared_public_render`; `test_api_integration.py::test_create_ready_album_reopen_uses_one_flux_render`, `test_concurrent_identical_posts_reserve_one_render_and_one_prompt`, `test_public_bundle_shares_render_but_foreign_reads_are_404` |
| R4 staleness | `test_observations_service.py`: `test_staleness_current_and_appearance_changed_is_sticky`, `test_staleness_target_missing_then_owner_move`, `test_staleness_observer_moved_and_scene_changed`, `test_staleness_historical_parent` |
| R5/R9 claim/CAS/терминальные исходы | `test_observations_service.py`: `test_claim_expiry_and_finalize_cas`, `test_finalize_validation_keeps_claim`, `test_fail_and_unavailable_paths` |
| R8 приватность альбома/видимости | `test_api_integration.py`: `test_public_bundle_shares_render_but_foreign_reads_are_404`, `test_clarification_is_private_and_never_shared_across_observers`, `test_owned_inventory_item_is_not_reused_by_foreign_observer`; `test_snapshot_hash.py`: `test_scope_classification_and_foreign_player_reference_exclusion`, `test_observation_snapshot_excludes_private_and_raw_fields` |
| R10 удаление/каскад | `test_observations_service.py`: `test_delete_observer_observations_shared_render_and_unlink_paths`, `test_delete_observer_observations_is_child_first_and_cascades` |
| R10 схема/heal/констрейнты | `test_schema_heal.py`: `test_legacy_heal_adds_columns_backfills_once_and_is_idempotent`, `test_fresh_bootstrap_has_columns_index_and_model_defaults`, `test_visual_observation_tables_constraints`; пины `tests/db/test_bootstrap.py`, `tests/m186/test_partnership.py` |
| R11 конфиг/flags | `test_visual_config.py`: `test_visual_and_llm_config_defaults`, `test_visual_prompt_timeout_validation_bounds`, `test_visual_config_overrides_load` |
| R5/R6/R7/R9 worker-путь (Qwen бюджет, reference precedence, provenance-заголовки, retry route) | Частично: `test_api_integration.py` прогоняет реальный worker + FakeFlux/FakeQwen (один Qwen/один FLUX, provenance `workflow_version`/`workflow_reported`), `test_observations_service.py` покрывает терминальные исходы и CAS. Отдельных focused-тестов на Qwen-бюджет/`template_*`, reference precedence, `extract_effective_metadata`/adapter-заголовки и retry-маршрут в `tests/visual_memory/` нет — см. `plan.md` § Test Design и `tasks.md` follow-ups. |

Observed на ветке `feat/visual-memory-pr3` (base `2db5896b28fa46e66ea1e27e23850a351e8056ad`): `uv run pytest -q tests/visual_memory` → **59 passed**; вместе с schema-пинами (`tests/db/test_bootstrap.py`, `tests/m186/test_partnership.py`) → **77 passed**. Эти прогоны — локальное фокусное evidence; полный `bash scripts/check.sh` и CI на момент написания **не зелёные/не прогонялись**: targeted `uv run ruff check ...` даёт 7 ошибок в `tests/visual_memory/test_api_integration.py` (см. `tasks.md`).

## 7. Acceptance (Gherkin)

```gherkin
Feature: Visual memory #471/#472 (PR-3)

  Rule: Повторное открытие неизменного объекта не перерисовывает момент
    Scenario: Переоткрытие неизменного объекта
      Given наблюдение публичного объекта в его локации готово (status ready), файл доступен
      When тот же наблюдатель снова запрашивает тот же target, area, camera без clarification
      Then сервер возвращает 200 с reused=true, тем же observation id и тем же asset url
      And число FLUX-вызовов остаётся 1, число Qwen-вызовов не растёт
      And альбом персонажа содержит это наблюдение

  Rule: Одновременные идентичные наблюдения разделяют один рендер
    Scenario: Два одновременных идентичных POST
      Given два клиента одного владельца одновременно отправляют одинаковый payload
      And первый FLUX-вызов ещё выполняется (pending)
      When оба запроса доходят до сервера
      Then оба получают 202 и один и тот же observation id
      And в БД ровно одна observation-строка и одна render-строка
      And после завершения рендера ровно один FLUX-вызов и один Qwen-вызов

  Rule: Движение цели во время рендера не переписывает снимок
    Scenario: Цель сдвинулась, пока рендер выполнялся
      Given наблюдение объекта зарезервировано и worker рендерит замороженный snapshot
      When объект переносится в другую локацию до чтения результата
      Then рендер для замороженного снимка остаётся ready и исторический файл доступен
      And чтение наблюдения возвращает is_current=false и stale_reason=target_moved
      And первый stale-переход липкий: возврат объекта не сбрасывает stale_at
      And новое наблюдение строится по текущему committed-состоянию и получает новый dedupe

  Rule: Углубление исторического наблюдения наследует контекст
    Scenario: Дочернее наблюдение региона от готового родителя
      Given готовое наблюдение-родитель, принадлежащее тому же наблюдателю
      When наблюдатель запрашивает region с parent_observation_id
      Then дочерний snapshot наследует environment, scene и captured_game_ts родителя
      And lineage фиксирует parent_observation_id, parent_dedupe_key, parent_visible_state_hash и parent_access_scope
      And публичный родитель + публичные входы остаются public, приватность родителя не ослабевает
      And рендер использует parent_crop как первый референс
      And неготовый родитель даёт 409, чужой родитель — 404
      When родитель становится stale (например, appearance_changed)
      Then дочернее наблюдение получает stale_reason=historical_parent

  Rule: Недоступный генератор даёт честный терминальный исход
    Scenario: FLUX недоступен или вернул непригодный результат
      Given наблюдение зарезервировано со status pending
      When worker получает timeout/transport_error от FLUX
      Then render переходит в failed с error_code timeout/transport_error
      And DTO показывает retryable=true, asset=null
      And состояние мира и WorldEvent не меняются
      When обязательный референс не читается или файл повреждён
      Then render переходит в unavailable (reference_missing/invalid_output)
      When клиент повторяет POST с retry=true для failed/unavailable
      Then render сбрасывается в pending, attempt увеличивается, возвращается 202
      And замороженный промпт переиспользуется без повторного Qwen-вызова
      When retry=true приходит для ready или pending
      Then сервер отвечает 409 без новой генерации

  Rule: Приватный альбом изолирован от других пользователей
    Scenario: Чужой доступ к наблюдениям и приватным входам
      Given наблюдение с clarification или owned target принадлежит observer'у владельца
      When другой пользователь запрашивает observation, /file или /fragment
      Then сервер отвечает 404 без содержимого
      When другой пользователь перечисляет наблюдения чужого персонажа
      Then сервер отвечает 403
      And clarification/private bundle не разделяется между наблюдателями
      And даже при общем публичном render'е каждый наблюдатель получает свою observation-строку
      And NPC-наблюдение недоступно через аккаунт игрока

  Rule: Схема аддитивна и heal идемпотентен
    Scenario: Старая БД без visual-колонок объектов
      Given БД с legacy-таблицей world_objects без visual_instance_id и appearance_version
      When вызывается ensure_world_object_visual_columns
      Then колонки добавлены, NULL-токены заполнены уникальными uuid4, частичный unique-index создан
      And повторный вызов идемпотентен и не перегенерирует заполненные токены
      And SchemaMeta остаётся 0.15.0, общее число таблиц равно 57
```

## 8. Known gaps / Open Questions

- `ensure_world_object_visual_columns` реализован и покрыт тестами, но в текущем дереве **не вызывается** из `create_app._lifespan` (grep по репо: только определение и тесты). Свежая БД получает колонки через `create_all`, но существующая pre-#472 БД до вызова heal получит ошибку на visual-колонках. Это follow-up до включения флага на существующей БД (см. `tasks.md`).
- `tests/visual_memory/` не содержит отдельных focused-тестов на Qwen-бюджет и `template_*` fallback, reference precedence, provenance-заголовки адаптера и retry-маршрут; поведение реализовано в коде и частично покрыто интеграционным прогоном worker'а. Live Qwen/FLUX smoke — отдельный follow-up при поднятом туннеле.
- Targeted ruff по изменённым/новым файлам PR-3 даёт 7 ошибок в `tests/visual_memory/test_api_integration.py` (неиспользуемые импорты/порядок импортов); полный `bash scripts/check.sh` и CI-гейт не могут быть зелёными до их исправления. Документарная работа (этот файл) код и тесты не меняет.
- `measurement`: лимит `observation_rpm` ведётся in-process словарём; при нескольких API-процессах он действует на процесс, тогда как claim/CAS и unique-констрейнты защищают БД между процессами.

## 9. Ссылки

- Контракт и evidence: `specs/045-visual-memory/{spec,plan,tasks}.md`.
- Схема и модели: `backend/app/db/models.py` (`VisualObservationRender`, `VisualObservation`, `WorldObject`, `ensure_world_object_visual_columns`).
- Снимок/хеши: `backend/app/visual/observation_snapshot.py`.
- Сервис: `backend/app/visual/observations.py`; роуты: `backend/app/api/observation_routes.py`; worker: `backend/app/visual/observation_worker.py`; промпт: `backend/app/visual/observation_prompt.py`.
- Конфиг: `backend/app/config/config.py`; адаптер: `deploy/comfy_adapter.py`; транспорт: `backend/app/visual/transports.py`; хранилище: `backend/app/visual/store.py`.
- Тесты: `tests/visual_memory/`, `tests/db/test_bootstrap.py`, `tests/m186/test_partnership.py`.
- Стиль SDD: `specs/032-presence-authority/`, `specs/033-motivation/`, `specs/044-activity-catalog/`.
