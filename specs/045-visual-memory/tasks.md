# 045 — Tasks: visual memory (#471/#472), PR-3A + PR-3B1 + PR-3B2

**Статус:** ветка `feat/visual-memory-pr3`, база `2db5896b28fa46e66ea1e27e23850a351e8056ad`; PR-3A/B1/B2 код, тесты и эта SDD-папка лежат в рабочем дереве (uncommitted). PR-3A и PR-3B1 по коду/тестам в дереве выполнены; PR-3B2 integration-тесты и документация выполнены; финальный lint/полный гейт/CI **ещё не зелёные** из-за 7 ruff-ошибок в `tests/visual_memory/test_api_integration.py` (вне allowed paths этой docs-работы). Статусы ставятся только по observed evidence (команда + вывод), записанному ниже.

Легенда: `pending` — не начато; `in-progress` — выполняется; `done` — подтверждено observed evidence; `blocked` — внешний блокер / вне разрешённых путей.

## PR-3A — schema / config / snapshot / service

| ID | Задача | Статус | Acceptance / evidence |
|---|---|---|---|
| P3A-01 | Аддитивная схема: `visual_observation_renders`, `visual_observations`, колонки `WorldObject.visual_instance_id`/`appearance_version`, partial unique-index | `done` | `backend/app/db/models.py`; `tests/visual_memory/test_schema_heal.py::test_visual_observation_tables_constraints`, `test_fresh_bootstrap_has_columns_index_and_model_defaults` |
| P3A-02 | Heal `ensure_world_object_visual_columns` (legacy ADD COLUMN, backfill uuid4 только NULL, idempotency, partial unique index) | `done` (функция+тест); wiring в lifespan — follow-up | `test_schema_heal.py::test_legacy_heal_adds_columns_backfills_once_and_is_idempotent`; вызова в `create_app._lifespan` в дереве нет (см. Follow-ups) |
| P3A-03 | Конфиг наблюдений и Qwen-промпта (дефолты OFF, validator timeout 15..30) | `done` | `backend/app/config/config.py`; `test_visual_config.py` (3 теста) |
| P3A-04 | Snapshot/канонический JSON/нормализация геометрии и камеры/видимость/scope/хеши/dedupe/seed | `done` | `backend/app/visual/observation_snapshot.py`; `tests/visual_memory/test_snapshot_hash.py` |
| P3A-05 | Сервис: reservation, claim/finalize/fail/unavailable, staleness, deletion helper | `done` | `backend/app/visual/observations.py`; `tests/visual_memory/test_observations_service.py` |
| P3A-06 | Schema-пины: 55 → 57 таблиц, `SchemaMeta` остаётся `0.15.0` | `done` | `tests/db/test_bootstrap.py`, `tests/m186/test_partnership.py`; прогон 77 passed |

## PR-3B1 — routes / worker / prompt / adapter / app wiring

| ID | Задача | Статус | Acceptance / evidence |
|---|---|---|---|
| P3B1-01 | Роуты `POST/GET /visual/observations`, `/file`, `/fragment`, `GET /characters/{cid}/observations`; gate 503, ownership, допуск/rpm/квота, retry, альбом | `done` | `backend/app/api/observation_routes.py`; `tests/visual_memory/test_api_integration.py` (5 тестов) |
| P3B1-02 | Off-loop `ObservationConsumer`: lifespan lifecycle, стартовая ревизия claim'ов, claim, freeze промпта, reference precedence, FLUX-вызов, PNG-валидация, финализация CAS | `done` | `backend/app/visual/observation_worker.py`; интеграционный worker-прогон в `test_api_integration.py`; сервисные тесты CAS |
| P3B1-03 | Prompt builder: детерминированный шаблон, guardrail-negative, опциональный Qwen с UTC-бюджетом global/user и closed `prompt_source` | `done` | `backend/app/visual/observation_prompt.py`; интеграционный прогон FakeQwen (1 вызов), дефолты конфига |
| P3B1-04 | Транспорт: `generate_with_metadata`, `extract_effective_metadata`; адаптер `/generate` — provenance-заголовки без изменения PNG | `done` | `backend/app/visual/transports.py`, `deploy/comfy_adapter.py`; поля provenance проверяются в `test_api_integration.py::test_create_ready_album_reopen_uses_one_flux_render` |
| P3B1-05 | Хранилище: атомарные `obs-<token>.png` / `fragment-<token>.png`, regex-токен и traversal guard | `done` | `backend/app/visual/store.py`; используется в интеграционных тестах и deletion |
| P3B1-06 | Wiring `app.py`: регистрация роутов, lifespan consumer + stop, account-deletion cascade + unlink после коммита | `done` | `backend/app/api/app.py`; `test_api_integration.py` (lifespan), `test_observations_service.py` (cascade) |

## PR-3B2 — integration tests + SDD

| ID | Задача | Статус | Acceptance / evidence |
|---|---|---|---|
| P3B2-01 | Integration/focused тесты `tests/visual_memory/` (snapshot, service, schema, config, API integration) | `done` | `uv run pytest -q tests/visual_memory` → **59 passed**; с пинами → **77 passed** (observed 2026-12-27) |
| P3B2-02 | SDD-артефакты `specs/045-visual-memory/{spec,plan,tasks}.md` | `done` | три файла созданы; факты сверены с кодом; `git diff --check` clean |
| P3B2-03 | Ruff по PR-3 файлам / `scripts/check.sh` | `blocked` | targeted `uv run ruff check` → **7 errors** в `tests/visual_memory/test_api_integration.py` (`I001` + `F401`: `base64`, `Session`, `AiRequest`, `WorldClock`, `WorldEvent`, `WorldObject`); тест-файл вне allowed paths docs-работы |
| P3B2-04 | Полный гейт `bash scripts/check.sh` на final head | `pending` | не прогонялся после устранения ruff; ожидается ruff clean + `pytest -m "not slow"` |
| P3B2-05 | CI на PR (`ci.yml` gate + `gitleaks.yml` + `pip-audit.yml`) | `pending` | PR ещё не создан/не запускался; merge/commit — гейт оркестратора (`commit approved`) |
| P3B2-06 | Коммит / PR / merge | `pending` | вне полномочий воркера; требует `commit approved` оркестратора |

## Verification (точные команды; observed 2026-12-27)

Наблюдаемо на ветке `feat/visual-memory-pr3` (base `2db5896b28fa46e66ea1e27e23850a351e8056ad`, uncommitted PR-3 tree):

```bash
cd lifesim
uv run pytest -q tests/visual_memory
# 59 passed, 42 warnings in 4.98s

uv run pytest -q tests/visual_memory tests/db/test_bootstrap.py tests/m186/test_partnership.py
# 77 passed, 55 warnings in 7.60s

uv run ruff check backend/app/visual/observation_snapshot.py backend/app/visual/observations.py \
  backend/app/visual/observation_worker.py backend/app/visual/observation_prompt.py \
  backend/app/api/observation_routes.py backend/app/db/models.py backend/app/config/config.py \
  backend/app/visual/store.py backend/app/visual/transports.py deploy/comfy_adapter.py tests/visual_memory
# Found 7 errors (all in tests/visual_memory/test_api_integration.py):
#   I001 import block un-sorted; F401 base64, Session, AiRequest, WorldClock, WorldEvent, WorldObject

git diff --check
# exit 0 (clean)
```

Ожидаемые гейт-команды (не зелёные/не прогонялись на момент записи):

```bash
cd lifesim
uv run ruff check .            # ожидается All checks passed; сейчас блокировано 7 ошибками выше
bash scripts/check.sh          # ruff check . && uv run pytest -m "not slow"
# CI (`.github/workflows/ci.yml`): gate job → bash scripts/check.sh; плюс gitleaks.yml и pip-audit.yml
```

Evidence-формат для `done`: `команда` → `observed output` → base/head SHA. Без этого задача остаётся `pending`/`blocked`.

## Follow-ups (вне PR-3 docs scope)

1. **Ruff cleanup:** убрать неиспользуемые импорты и отсортировать импорт-блок в `tests/visual_memory/test_api_integration.py` (код/тесты — другой воркер), затем прогнать `bash scripts/check.sh` и CI; после этого P3B2-03/04/05 можно переводить в `done` с observed output.
2. **Heal в lifespan:** подключить `ensure_world_object_visual_columns(session_factory.kw["bind"])` в `create_app._lifespan` рядом с существующими heal'ами (или эквивалентный вызов при bootstrap) до включения `visual.observations_enabled` на существующей pre-#472 БД; на свежей БД колонки уже создаёт `create_all`.
3. **Live Qwen/FLUX smoke (когда туннель поднят):** включить `visual.observations_enabled` в dev-окружении, проверить реальный FLUX-рендер, `prompt_source` (`qwen` при `llm.visual_prompt_enabled` и `llm.enabled`, иначе `template_disabled`), provenance `workflow_version`/`workflow_reported` от `comfy_adapter` и `/file` ответ. Секреты не в репо.
4. **Prod key provisioning — lane B:** ключ LLM API (`LIFESIM_LLM_API_KEY`/pointer) и доступ к FLUX-туннелю на проде — отдельный операционный гейт; в этой docs-работе не выполнялся.
5. **Тестовые пробелы (рекомендуемые focused-тесты):** Qwen-бюджет global/user и ветки `template_budget`/`template_timeout`/`template_invalid`/`template_transport_error`, reference precedence с кропами и `reference_missing`, `extract_effective_metadata`/заголовки адаптера, retry-маршрут (`retry=true`, 409 на ready/pending, `attempt += 1`), worker failure end-to-end.
6. **Вне PR-3:** lens UI (PR-5), Exila (PR-6), diary (PR-7), sharing между игроками — отдельные PR/скоупы; production-миграция и deploy не выполнялись.

## Definition of Done

- [x] Три файла существуют в allowed path `specs/045-visual-memory/`.
- [x] Имена/поля/поведение сверены с реализованным кодом (не выдуманы); отмечены реальные пробелы (heal wiring, ruff, тестовые пробелы).
- [x] Focused-тесты наблюдаемо зелёные: `tests/visual_memory` 59 passed; с schema-пинами 77 passed.
- [x] `git diff --check` clean.
- [ ] Ruff и полный `scripts/check.sh` зелёные (blocked: 7 ошибок в `tests/visual_memory/test_api_integration.py`).
- [ ] CI-гейт и merge (pending; PR/commit — вне полномочий docs-воркера).
- [x] Код и тесты этой docs-работой не изменялись; коммит/push/PR/deploy не выполнялись.
