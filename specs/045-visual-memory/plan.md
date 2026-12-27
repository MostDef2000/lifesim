# 045 — Plan: visual memory (#471/#472), PR-3A + PR-3B1 + PR-3B2

**Статус:** planning/implementation map на ветке `feat/visual-memory-pr3` (база `2db5896b28fa46e66ea1e27e23850a351e8056ad`; PR-3 код и тесты в рабочем дереве без коммита). Документ описывает реализованное дерево; нормативный контракт — `spec.md` этой папки. Флаги OFF по умолчанию; production-миграция и deploy не выполнялись.

## 1. Current Behavior (наблюдено в дереве)

- **До PR-3:** визуальная подсистема M6 имеет `VisualAsset`, `AssetStore`, транспорт `FluxTransport`/`StubFluxTransport`/`HttpFluxTransport`, descriptor портретов/сцен и роуты `app/api/visual_routes.py`. В PR-3 эти файлы только расширены аддитивно: `store.py` получил observation-хелперы, `transports.py` — `generate_with_metadata`/`extract_effective_metadata` (legacy `generate` сохранён), `deploy/comfy_adapter.py` — provenance-заголовки (PNG-тело не меняется).
- **Новые модули PR-3:** `observation_snapshot.py` (снимок/хеши/видимость), `observations.py` (резервирование, claim/finalize/fail/unavailable, staleness, deletion), `observation_worker.py` (off-loop consumer), `observation_prompt.py` (шаблон + опциональный Qwen-бюджет), `observation_routes.py` (5 роутов под флагом).
- **Схема:** в `models.py` добавлены `VisualObservationRender`, `VisualObservation`, колонки `WorldObject.visual_instance_id`/`appearance_version`, partial unique-index и `ensure_world_object_visual_columns`. `SchemaMeta` остаётся `0.15.0`; счётчик таблиц `55 → 57` (пины обновлены).
- **Конфиг:** `VisualConfig` — `observations_enabled` (False), `observation_model` ("flux"), `observation_lora` (""), `observation_image_size` ("512x512"), `observation_timeout_sec` (240), `observation_rpm` (3), `observation_max_pending` (16), `observation_max_pending_per_user` (2), `observation_max_bytes_per_user` (268435456), `observation_max_result_bytes` (16777216), `observation_claim_window_sec` (600). `LlmConfig` — `visual_prompt_enabled` (False), `visual_prompt_model` (None), `visual_prompt_timeout_sec` (20, validator 15..30), `visual_prompt_max_per_day` (200), `visual_prompt_max_per_user_per_day` (30).
- **Wiring:** `create_app` регистрирует observation-роуты рядом с visual-роутами; lifespan поднимает `ObservationConsumer` только при `observations_enabled` и останавливает на shutdown; `app.state.observation_consumer` = `None` до старта (роуты отдают 503, если consumer недоступен). Account deletion (`_delete_user_cascade`) вызывает `delete_observer_observations` для каждого удаляемого персонажа внутри транзакции и unlink'ает возвращённые пути после коммита.
- **Наблюдаемая проверка кода:** `uv run pytest -q tests/visual_memory` → **59 passed**; `+ tests/db/test_bootstrap.py tests/m186/test_partnership.py` → **77 passed**; `git diff --check` → clean. Targeted ruff по PR-3 файлам → **7 ошибок только в `tests/visual_memory/test_api_integration.py`** (см. §8).

## 2. Proposed Design (реализовано)

### 2.1 Схема (2 таблицы + 2 колонки + heal)

- **`visual_observation_renders`** (общий render-результат для `(world_id, scope_key, dedupe_key)`):
  - PK `id`; FK `world_id → worlds.id` NOT NULL; `dedupe_key String(64)` NOT NULL; `scope_key String` NOT NULL; `status String` NOT NULL default `pending` CHECK `pending|ready|failed|unavailable`; `snapshot JSON` NOT NULL; `visible_state_hash String(64)` NOT NULL; `provenance JSON` NOT NULL; `storage_path String` nullable unique; `content_sha256 String(64)` nullable; `size_bytes Integer` nullable; `claim_token String` nullable; `claimed_at DateTime` nullable; `attempt Integer` NOT NULL default 1; `prompt_attempted_at DateTime` nullable; `error_code String` nullable; `created_at`/`updated_at` DateTime NOT NULL default `_utcnow`; `completed_at` nullable.
  - Constraints: `UniqueConstraint(world_id, scope_key, dedupe_key)`; CHECK статуса; CHECK `status != 'ready' OR storage_path IS NOT NULL`; indexes `ix_vor_world_status_created(world_id,status,created_at,id)`, `ix_vor_world_status_claimed(world_id,status,claimed_at)`.
- **`visual_observations`** (строка наблюдателя):
  - PK `id`; FK `world_id → worlds.id` NOT NULL; FK `observer_character_id → characters.id` NOT NULL; `dedupe_key String(64)` NOT NULL; `target_kind String` NOT NULL CHECK `world_object|character|location|region`; `target_id String` nullable; `target_instance_id String` nullable; `appearance_version String` nullable; self-FK `parent_observation_id → visual_observations.id` nullable; `area JSON` NOT NULL; `camera JSON` NOT NULL; `snapshot JSON` NOT NULL; `visible_state_hash String(64)` NOT NULL; FK `asset_id → visual_observation_renders.id` NOT NULL; `access_scope String` NOT NULL default `private`; `fragment_path String` nullable unique; `captured_game_ts Integer` NOT NULL; `created_at` DateTime NOT NULL default `_utcnow`; `stale_at DateTime` nullable; `stale_reason String` nullable.
  - Constraints: `UniqueConstraint(world_id, observer_character_id, dedupe_key)`; CHECK `target_kind`; indexes `ix_visual_observations_world_observer_id_desc(world_id, observer_character_id, id DESC)`, `ix_visual_observations_asset(asset_id)`, `ix_visual_observations_parent(parent_observation_id)`.
- **`WorldObject` (аддитивно):** `visual_instance_id String(36)` nullable default `lambda: str(uuid.uuid4())`; `appearance_version Integer` NOT NULL default 1 server_default `"1"`; partial unique index `uq_world_objects_visual_instance_id` (`WHERE visual_instance_id IS NOT NULL`).
- **Heal `ensure_world_object_visual_columns(bind)`:** принимает Engine или Connection; `PRAGMA table_info(world_objects)`; если таблицы нет — no-op (create_all создаст с колонками); иначе `ALTER TABLE ADD COLUMN` только для отсутствующих колонок, backfill uuid4 только для NULL-токенов, `CREATE UNIQUE INDEX IF NOT EXISTS ... WHERE visual_instance_id IS NOT NULL`; заполненные токены никогда не перегенерируются. Вызов в `create_app._lifespan` в текущем дереве отсутствует — см. §8.
- **Migration/rollback:** alembic не используется; схема аддитивна через `create_all`/`checkfirst=True`; `SchemaMeta` остаётся `0.15.0`; data migration отсутствует; откат — flag OFF и удаление новых таблиц на фикстуре.

### 2.2 Snapshot / hash / dedupe contract (`observation_snapshot.py`)

- Константы `CONTRACT="visual-memory-v1"`, `SEED_PREFIX="visual-memory-seed-v1:"`, `TARGET_KINDS`, `CAMERA_VIEWS`, `AREA_KINDS`, `MAX_COORD=10000`, `QUANTUM=10`, `POINT_CROP=2000`, `MAX_CLARIFICATION_CHARS=200`.
- Нормализация: `normalize_text`/`_nfc_deep`; `normalize_clarification` (NFC, collapse whitespace, ≤200); `normalize_area` (`full`/`point`/`rect`, квантование 10, clamp, минимум 10 для положительных rect); `normalize_camera` (`view`, yaw mod360→15, pitch clamp ±90→15, zoom clamp 1..8); `canonical_json` (sort_keys, compact, ensure_ascii=False, allow_nan=False).
- Проекции: `build_location_projection`; `build_environment_state` (`location`, `lighting_bucket` по границам descriptor, `weather_bucket` из `WeatherState` на день или `"clear"`); `build_object_projection` (instance_id/appearance_version/type/subtype/condition/quantity/ownership + whitelisted visual `worn`/`slot`, без сырого metadata); `build_character_projection` (имя, sex, age, looks, anatomy, custom_clothing, outfit mode, отсортированные worn-предметы, alive, permitted canonical asset id + sha256 `appearance_version` fingerprint); `build_scene_state` (co-located живые персонажи кроме наблюдателя + публичные объекты, детерминированная сортировка).
- `permitted_canonical_asset`: канонический портрет разрешён NPC (`user_id IS NULL`) и собственному персонажу наблюдателя; чужой player-персонаж — никогда.
- Видимость и privacy: см. `spec.md` R2/R8; `scope_key = world:<world_id>` только при полностью публичных входах, иначе `character:<observer_id>`.
- Хеши: `visible_state_hash = sha256(canonical_json(snapshot))`; `dedupe_key` по формуле из `spec.md` R2; `seed_from_dedupe(dedupe_key)`.
- Parent lineage (`_parent_context`): принимает объект observation или dict; проверяет тот же мир; публичность наследуется только при явном `access_scope == "public"` и scope `world:<id>` (или отсутствующем); возвращает scope/parent_id/dedupe/visible_hash/captured_game_ts/target_meta; приватность никогда не ослабляется. `build_snapshot` наследует `environment`/`scene`/`captured_game_ts` родителя и кладёт `lineage` в snapshot; `region` без родителя → `LookupError`.

### 2.3 Сервис (`observations.py`)

- `reserve_observation(session, snapshot_bundle, observer)` — валидирует bundle (обязательные поля, world/observer match, dedupe 64, target kind, int `captured_game_ts`), захватывает stripe-lock, ищет существующую observation `(world, observer, dedupe)` → возвращает её и render с `reused=True`; иначе ищет render `(world, scope, dedupe)` или создаёт `pending` (nested savepoint + обработка `IntegrityError`), затем создаёт observation (nested savepoint + конфликт → перечитать победителя). Коммитит; возвращает `(observation, render, reused)`.
- `claim_render(session, render_id, claim_window_sec)` — условный UPDATE только `pending` с отсутствующим/просроченным claim; uuid-токен; увеличивает `attempt` при перехвате существующего claim; коммит; возвращает токен или `None`.
- `finalize_render(session, render_id, claim_token, storage_path, content_sha256, size_bytes, provenance_patch=None)` — валидирует аргументы; требует совпадения `claim_token` и `status == pending`; CAS-update в `ready` с merged provenance, очисткой claim и `completed_at`; иначе rollback + `False`.
- `fail_render` / `mark_unavailable` — те же CAS-правила; закрытые enum'ы (`RENDER_ERROR_CODES` для 3A; worker расширяет локально `WORKER_ERROR_CODES`); `mark_unavailable` принимает опциональный `claim_token` (без токена — любой pending).
- `compute_staleness(session, observation)` — если `stale_at` уже стоит, возвращает сохранённые значения; иначе `_find_stale_reason` по таблице приоритетов (см. `spec.md` R4), при причине коммитит `stale_at` (naive UTC) + `stale_reason`; возвращает `(is_current, stale_reason, stale_at)`.
- `delete_observer_observations(session, character_id)` — собирает наблюдения наблюдателя + транзитивных потомков, сортирует child-first (глубина по цепочке parent + id desc), удаляет строки, затем render'ы, на которые не осталось ссылок; возвращает список путей fragment'ов и осиротевших render'ов; **не коммитит** (коммит и unlink — у вызывающего).

### 2.4 Роуты (`observation_routes.py`)

| Метод/путь | Назначение | Ключевые правила |
|---|---|---|
| `POST /visual/observations` | создать/переоткрыть наблюдение | gate → consumer → валидация target/observer/parent/source → `build_snapshot` → кэш-lookup до допуска → `reserve_observation` → DTO `{observation, reused}`; статусы 202 (pending), 200 (ready/терминальный без retry), 409 (невалидный retry), 429 (rpm/очередь/квота с `Retry-After`), 422/404/403 |
| `GET /visual/observations/{obs_id}` | чтение одного наблюдения владельцем | 404 для чужого/несуществующего; DTO с `generation` |
| `GET /visual/observations/{obs_id}/file` | PNG рендера | только `ready` (иначе 409); `Cache-Control: private, no-store`; 404 если файл/строка отсутствует |
| `GET /visual/observations/{obs_id}/fragment` | PNG fragment (если прикреплён) | 404 если `fragment_path` пуст/файл отсутствует; `private, no-store` |
| `GET /characters/{cid}/observations` | альбом персонажа | владелец (403/404), `limit` 1..100, `cursor` по id, `{items, next_cursor}`, без `generation` |

- Модели запроса — Pydantic `extra="forbid"`, `strict=True`; `parent_observation_id` и `source_asset_id` взаимоисключающие (422).
- Parent: тот же мир, тот же observer, render `ready` (иначе 404/409). Source asset: тот же мир; связанный player-персонаж — только владелец (404); допустимы только собственный canonical portrait или scene-ассет текущей локации; файл читается, sha256 → `source_frame_sha256` + `reference_versions[{kind: legacy_source, asset_id, version}]`.
- Допуск нового поколения (`_admit_new_generation`): rpm-окно 60 s в процессе (`_RPM_HITS`, lock), затем глобальный pending-лимит, per-user pending-лимит, per-user байтовая квота (уникальные render size_bytes + уникальные fragment-файлы). rpm-отметка списывается до проверки очереди; отказ по очереди/квоте всё равно 429 с `Retry-After`.
- Retry: для существующего `failed`/`unavailable` и `retry=true` — допуск, затем CAS-сброс `status=pending, error_code=None, claim_token/claimed_at/completed_at=None, attempt+=1`; 202; wake worker. Для `ready`/`pending` или без существующего наблюдения `retry=true` → 409.
- Публичный bundle без существующей observation-строки того же наблюдателя, но с существующим render в scope `world:<id>`: новая observation ссылается на существующий render (без нового допуска) — общий публичный рендер.

### 2.5 Worker lifecycle (`observation_worker.py`)

- `ObservationConsumer(settings, session_factory, *, flux_transport_factory=None, llm_transport_factory=None)`: daemon-thread `vl1-observation-consumer`; `start()`; `stop(timeout=10)` ставит stop и wake и join'ит.
- `_run`: стартовая `_recover_interrupted_claims()` (просроченные claim'ы → `unavailable`/`interrupted`), далее цикл: clear wake → `_step()` → при простое `OBSERVATION_WAKE.wait(2.0)`. Исключение шага логируется и цикл продолжается. `wake_observation_consumer()` ставит `OBSERVATION_WAKE`.
- `_claim_next`: выбирает самый ранний `pending` без live-claim в `world_id`, вызывает `claim_render` с claim window `observation_claim_window_sec`.
- `_process_claimed`:
  1. Читает render в короткой сессии; проверяет `status=pending` и `claim_token`; забирает snapshot/provenance/world_id/dedupe/visible_hash. seed — из provenance или `seed_from_dedupe`.
  2. Промпт: если в provenance уже есть замороженный `prompt` — использует его, `negative`, source, model (retry не вызывает Qwen); иначе `reserve_prompt_attempt` (под claim; коммит до сети) → `run_prompt` (шаблон или Qwen).
  3. Формирует `static_patch` (`schema`, `description`, `prompt_source`, `prompt_model`, `prompt`, `negative`, `seed`, `requested_model`, `requested_size`, `started_at`) и сохраняет через claim-fenced `_merge_provenance_under_claim` **до** reference/FLUX — retry переиспользует промпт.
  4. `_prepare_reference`: приоритет `parent_crop` → `legacy_source` → `canonical_portrait` → none; отсутствие/нечитаемость выбранного референса → `_ReferenceMissing` → `unavailable`/`reference_missing`; выбранный референс кропается по `area` (кроме canonical portrait), ограничивается 1024 px, кодируется base64; остальные кандидаты хешируются (`consumed: false`). Результат пишется в provenance `references` тем же claim-fenced merge.
  5. FLUX-вызов `_call_transport`: использует `generate_with_metadata`, если есть, иначе legacy `generate`; передаёт `negative`/`reference_b64` только если сигнатура их объявляет; если transport вернул tuple — `(body, metadata)`. Исключение → `failed`/`timeout` или `transport_error`. **Транзакция на время сети не открыта.**
  6. Валидация результата: bytes → проверка размера `observation_max_result_bytes` (`too_large`), PNG magic/verify/размеры/лимит пикселей (`invalid_output`).
  7. Атомарная запись `obs-<uuid4hex>.png` (`save_observation_png`); ошибка → `failed`/`storage_error`.
  8. `final_patch`: `effective_model` (или None), `lora` (из метаданных, иначе настроенная `observation_lora` или None), `workflow_kind`, `workflow_version` (или `"unknown"`), `workflow_reported = bool(metadata)`, `completed_at`, `result {sha256, width, height, size_bytes}`; `finalize_render` CAS. Если финализация не выиграла CAS — записанный файл удаляется.
- `observation_visual_config(visual)`: копия конфига с `model=observation_model`, `lora=observation_lora`, `image_size=observation_image_size`, `timeout_sec=float(observation_timeout_sec)` — никогда не портретный LoRA.
- Wiring в `app.py`: lifespan создаёт consumer только при `settings.visual.observations_enabled`; транспорт-фабрики уважают `app.state.flux_transport_factory` / `app.state.observation_llm_transport_factory` (тестовые seam'ы), иначе строят реальные. При shutdown consumer останавливается, `app.state.observation_consumer = None`.

### 2.6 Qwen prompt и разделение бюджетов (`observation_prompt.py`)

- `build_template_prompt(snapshot_or_bundle, action=None)` — детерминированный английский текст из target/area/camera/weather/lighting/action/location/scene context + финальная строка стиля; `compose_observation_negative()` — через `descriptor.compose_negative(_PROFILE_CANONICAL_NEGATIVE)`.
- `build_qwen_brief` — brief только с подтверждёнными фактами и JSON-схемой `{"prompt":"..."}`; `parse_qwen_prompt` — строгий разбор (ровно один ключ `prompt`, непустая строка ≤1600, ответ ≤2400).
- `chosen_prompt_model` — `llm.visual_prompt_model` или `llm.model_tier2`; `qwen_prompt_config` — копия LlmConfig с этой моделью и таймаутом `visual_prompt_timeout_sec`; транспорт — `app.ai.transports.build_transport` или `llm_transport_factory`.
- Бюджет (`reserve_prompt_attempt`): требует `llm.visual_prompt_enabled AND llm.enabled`; иначе `template_disabled`. Считает по UTC-суткам глобально (`count_prompt_attempts_global`: renders с `prompt_attempted_at` в окне) и на пользователя (`count_prompt_attempts_for_user`: distinct render id через observation → observer → user_id); лимиты `visual_prompt_max_per_day` / `visual_prompt_max_per_user_per_day`; при исчерпании → `allow_qwen=False`, `template_budget`. Иначе CAS-ставит `prompt_attempted_at` под claim-токеном (проверка `status=pending`, `claim_token`, `prompt_attempted_at IS NULL`), коммитит и разрешает Qwen. Потеря claim → `claim_lost` (worker завершает шаг без записи).
- `run_prompt`: без Qwen возвращает шаблон + source (`deny_source` из бюджета/флага, иначе `template_disabled`); с Qwen при ошибке транспорта различает `template_timeout` и `template_transport_error`, при ошибке разбора — `template_invalid`, при успехе — `qwen` + `prompt_model`.

### 2.7 FLUX reference precedence + provenance headers

- Приоритет выбора референса реализован в `ObservationConsumer._prepare_reference` (см. §2.5): `parent_crop` → `legacy_source` → `canonical_portrait` → none; `parent_crop` и `legacy_source` кропаются по `area` (10 000-система координат), `canonical_portrait` масштабируется целиком; `_open_image` проверяет verify/размеры/24M пикселей; `_bounded_png` ограничивает длинную сторону 1024; версия референса — sha256 исходных байт.
- `deploy/comfy_adapter.py`: `WORKFLOW_VERSION = "observation-graph-v1"`, `effective_metadata(model_key, lora, has_reference)` возвращает 4 заголовка; на `/generate` success заголовки добавляются к ответу (ошибки `resolve_model` → без заголовков); PNG-байты не меняются.
- `backend/app/visual/transports.py`: `extract_effective_metadata(headers)` нормализует `X-Lifesim-Workflow-*` → `workflow_*`, `X-Lifesim-Effective-*` → `effective_*` (кроме `lora`); `HttpFluxTransport.generate_with_metadata` читает заголовки до закрытия ответа и возвращает `(body, metadata)`; `StubFluxTransport` возвращает `(body, {})`; legacy `generate` делегирует и возвращает только тело.
- Worker связывает метаданные с provenance: `workflow_version`/`workflow_kind`/`effective_model`/`lora`, флаг `workflow_reported`; при отсутствии заголовков `workflow_version="unknown"`, `workflow_reported=false`, `effective_model=null`, `lora` = настроенная LoRA или null.

### 2.8 Storage / privacy / deletion cascade

- `AssetStore` (additive): `save_observation_png(token, data)` → `obs-<token>.png`; `save_observation_fragment(token, data)` → `fragment-<token>.png`; токен проверяется regex `^[0-9a-f]{32}$` (defense in depth рядом с `_resolve`: без `/`, `..`, ведущей точки); `_atomic_write` — sibling `.tmp-<uuid>` + write/flush/fsync + `os.replace`, temp убирается при ошибке; существующий `remove`/`read`/`_resolve` используются для выдачи и удаления.
- Роуты выдают только PNG-файлы наблюдений владельцу observer-персонажа с `Cache-Control: private, no-store`; чужие/несуществующие — 404; листинг чужого персонажа — 403. Публичный render может быть общим для нескольких observer-строк, но GET всегда идёт через принадлежащую пользователю observation-строку.
- Account deletion: в `_delete_user_cascade` (внутри той же транзакции) для каждого `cid` вызывается `delete_observer_observations(session, cid)`; возвращённые пути добавляются в `orphaned_assets` и удаляются `AssetStore.remove` после `session.commit()` best-effort (ошибки `ValueError`/`OSError` глотаются). `delete_observer_observations` удаляет наблюдения наблюдателя + потомков child-first, затем render'ы с нулём оставшихся наблюдений.

### 2.9 Config fields

- `VisualConfig` (все с дефолтами, см. §1): `observations_enabled=False`, `observation_model="flux"`, `observation_lora=""`, `observation_image_size="512x512"`, `observation_timeout_sec=240`, `observation_rpm=3`, `observation_max_pending=16`, `observation_max_pending_per_user=2`, `observation_max_bytes_per_user=268435456`, `observation_max_result_bytes=16777216`, `observation_claim_window_sec=600`.
- `LlmConfig`: `visual_prompt_enabled=False`, `visual_prompt_model=None`, `visual_prompt_timeout_sec=20` (validator: 15..30), `visual_prompt_max_per_day=200`, `visual_prompt_max_per_user_per_day=30`.
- `config/default.yaml` не включает флаги (проверено `test_visual_config.py::test_visual_and_llm_config_defaults`).

### 2.10 Explicit non-goals

- **Lens UI (PR-5)** — никаких экранов/компонентов; PR-3 даёт только API и worker.
- **Exila (PR-6)** — внешняя интеграция/обмен не реализуются.
- **Diary (PR-7)** — запись наблюдений в дневник не выполняется.
- **Sharing** — нет публичной галереи, ссылок или доступа других игроков к приватным или чужим наблюдениям; публичный render переиспользуется только как кэш для одинакового публичного bundle.
- **Production migration/deploy** — флаги OFF; включение и прогон на существующей БД — отдельный гейт (lane B по правилам проекта).
- **Live Qwen/FLUX smoke** — требует поднятого туннеля и ключей; вне этой docs-работы.

## 3. Change Map

| Path | PR | Change | Requirement |
|---|---|---|---|
| `specs/045-visual-memory/{spec,plan,tasks}.md` | PR-3B2 | SDD-артефакты | Контракт/план/ledger |
| `backend/app/db/models.py` | PR-3A | `VisualObservationRender`, `VisualObservation`, колонки `WorldObject`, heal | R1, R10 |
| `backend/app/config/config.py` | PR-3A | `VisualConfig.observation_*`, `LlmConfig.visual_prompt_*` | R6, R11 |
| `backend/app/visual/observation_snapshot.py` | PR-3A | Snapshot/нормализация/хеши/scope | R1, R2, R8 |
| `backend/app/visual/observations.py` | PR-3A | Reservation, claim/finalize/fail/unavailable, staleness, deletion | R3, R4, R5, R10 |
| `backend/app/visual/store.py` | PR-3B1 | Атомарные observation-файлы | R8, R10 |
| `backend/app/visual/transports.py` | PR-3B1 | `generate_with_metadata`, `extract_effective_metadata` | R5, R7 |
| `deploy/comfy_adapter.py` | PR-3B1 | Provenance-заголовки `/generate` | R5, R7 |
| `backend/app/visual/observation_prompt.py` | PR-3B1 | Шаблон + Qwen-бюджет | R6 |
| `backend/app/visual/observation_worker.py` | PR-3B1 | Off-loop consumer, reference precedence, финализация | R5, R7, R9 |
| `backend/app/api/observation_routes.py` | PR-3B1 | 5 роутов, допуск, retry, ownership | R8, R9, R10 |
| `backend/app/api/app.py` | PR-3B1 | Lifespan consumer, роуты, account-deletion cascade | R9, R10 |
| `tests/visual_memory/*` | PR-3B2 | Focused/integration/schema/config тесты | R1–R11 |
| `tests/db/test_bootstrap.py`, `tests/m186/test_partnership.py` | PR-3A | Пин 57 таблиц | R10 |

## 4. Risk Profile

| Risk | Likelihood | Impact | Mitigation / наблюдение |
|---|---|---|---|
| Повторная генерация на неизменном состоянии | Средняя | Средний | Dedupe по видимому состоянию, unique-констрейнты, кэш до бюджета; тесты reopen/concurrent |
| Двойная работа при гонке POST | Средняя | Средний | Stripe-lock + SQLite unique + nested savepoint-перечитать; integration тест concurrent |
| Утечка приватных данных в снапшот/промпт | Средняя | Высокий | Whitelisted проекции, fingerprint только презентации, foreign canonical ref исключён, тесты исключений и scope |
| Общий рендер раскрывает приватное наблюдение | Низкая | Высокий | Приватные входы → scope `character:<observer>`; GET через owned observation; тесты private/shared/foreign 404 |
| Устаревший claim перезаписывает результат | Средняя | Высокий | Claim-token CAS в claim/finalize/fail/unavailable; тесты claim expiry, stale token |
| Сеть держит DB-транзакцию / блокирует tick | Средняя | Высокий | Off-loop daemon-thread, отдельные сессии, резервирование бюджета до сети, no open tx across FLUX |
| Qwen расходует бюджет без ограничений / повторно на retry | Средняя | Средний | `visual_prompt_enabled` AND `llm.enabled`, UTC-дневные лимиты global+user, `prompt_attempted_at` под claim, freeze prompt в provenance |
| Зависший или упавший generator оставляет pending навсегда | Средняя | Средний | Claim window + startup recovery `interrupted`, transport error → failed, retry route; лимиты pending |
| Pre-#472 БД без visual-колонок | Средняя | Высокий | `ensure_world_object_visual_columns` реализован/протестирован, но **не подключён** в lifespan — см. §8; флаг OFF по умолчанию |
| Файлы-сироты при удалении аккаунта/финализации | Низкая | Средний | `delete_observer_observations` + unlink после коммита; при проигранном CAS файл удаляется |
| Path traversal в именах файлов | Низкая | Высокий | uuid4-токен regex + `_resolve` guard; тесты store через интеграцию |
| Лимит rpm не общий между процессами | Низкая | Средний | In-process окно; DB unique/claim защищают данные; отмечено в §8 |

## 5. Test Design

- **Focused (реализовано):**
  - `test_snapshot_hash.py` — канонический JSON/NFC/NaN, сортировка refs, геометрия/камера/clarification, освещение, видимость, исключение приватных/сырых полей, неизменность хеша на нерелевантных тиках, изменение на видимых изменениях (параметризация 11 случаев), clarification меняет dedupe но не hash, формула dedupe/seed, scope/foreign ref exclusion, приватность родителя, split identity.
  - `test_observations_service.py` — идемпотентность reservation и общий публичный render, claim expiry + finalize CAS, валидация finalize, fail/unavailable, липкость staleness, target_missing/target_moved, observer_moved/scene_changed, historical_parent, delete cascade/shared render/child-first.
  - `test_schema_heal.py` — legacy heal backfill/idempotency/partial unique index, свежий bootstrap/columns/defaults, constraints (status enum, ready storage, unique keys, target_kind enum, self-FK).
  - `test_visual_config.py` — дефолты, validator 15..30, override load.
- **Integration (реализовано):** `test_api_integration.py` — реальный lifespan/routes/worker/DB/files; только внешние Qwen/FLUX подменены: album + reopen одним рендером, concurrent identical posts, public bundle shared render + foreign 404, clarification private/non-shared, owned inventory not reused foreign.
- **Missing focused (follow-up):** Qwen-бюджет/`template_*` ветки, reference precedence/кропы, `extract_effective_metadata` и adapter-заголовки, retry-маршрут (`retry=true`/409) и worker failure end-to-end.
- **Regression:** полный `bash scripts/check.sh` (ruff + pytest not slow); CI `gate`/`gitleaks`/`pip-audit`. На момент написания targeted ruff падает (7 ошибок в `test_api_integration.py`), см. §8.
- **Runtime evidence:** live Qwen/FLUX smoke и prod-ключи — отдельный follow-up (туннель/ключи), вне docs-работы.

## 6. Correct-Course Check

- **Почему серверный snapshot, а не клиентский:** только сервер видит committed-состояние мира и может гарантировать воспроизводимый dedupe/seed и одинаковый результат для одинакового состояния.
- **Почему render вынесен в отдельную таблицу от observation:** публичный bundle может быть у нескольких наблюдателей; общий render-кэш даёт один FLUX-вызов, а observation-строка сохраняет ownership/приватность/историю каждого наблюдателя.
- **Почему claim-token CAS и отдельные сессии:** сеть FLUX/Qwen длинная; без CAS два worker'а/ретрая могли бы перезаписать результат, без отдельных сессий — держать транзакцию на время сети.
- **Почему Qwen за отдельным флагом и бюджетом:** Qwen — опциональный слой поверх детерминированного шаблона; при выключенной/недоступной LLM рендер не ломается, а бюджет ограничивает расходы per-user и глобально.
- **Почему staleness ленивый и липкий:** не требует фонового сканирования мира и не перерисовывает историю; первый факт изменения сохраняется, даже если мир вернулся.
- **Отклонённая альтернатива:** перерисовывать наблюдение при каждом обращении к старому моменту — нарушает смысл визуальной памяти (исторический снимок) и расходует FLUX; отклонено в пользу dedupe + отдельного нового запроса.

## 7. Deliverable state (PR-3A/B1/B2)

- PR-3A: схема/конфиг/snapshot/сервис + schema-пины готовы в дереве.
- PR-3B1: роуты/worker/промпт/адаптер/store/transport/app wiring готовы в дереве.
- PR-3B2: integration-тесты в `tests/visual_memory/` (59 passed) и эта SDD-документация готовы; финальный lint/полный гейт/CI/merge — отдельный шаг после исправления ruff-замечаний (см. `tasks.md`).

## 8. Known gaps (честно, из дерева)

1. **Heal не в lifespans:** `ensure_world_object_visual_columns` определён в `models.py` и покрыт тестами, но вызова в `create_app._lifespan` нет. Свежая БД создаётся `create_all` с колонками; существующая pre-#472 БД до подключения heal и вызова на старте не получит колонки. Нужен follow-up (вызов рядом с `ensure_ai_request_claim_token_column`) до включения флага на существующей БД.
2. **Ruff:** targeted `uv run ruff check` по PR-3 файлам даёт 7 ошибок в `tests/visual_memory/test_api_integration.py`: `I001` (сортировка импортов) и `F401` для неиспользуемых `base64`, `sqlalchemy.orm.Session`, `app.db.models.AiRequest`, `WorldClock`, `WorldEvent`, `WorldObject`. Это вне allowed paths данной docs-работы; `bash scripts/check.sh` и CI-гейт не зелёные до исправления.
3. **Тестовые пробелы:** нет отдельных focused-тестов на Qwen-бюджет/template-fallback, reference precedence, adapter-заголовки, retry-маршрут и worker failure end-to-end (см. §5).
4. **Live smoke:** Qwen/FLUX smoke и prod-ключи (lane B) не выполнялись.
