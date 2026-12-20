# 044 — Plan: activity catalog (#404), docs-only

**Статус:** planning document, docs-only. База и HEAD сессии — `f310296` (`spec/wave6-catalog`; родитель `cd7e48a` — merge PR #455), HEAD неизменен. Контракт — [spec.md](spec.md) этой папки и [026 Living Personality](../026-living-personality/spec.md) §2/§6/§8. Реализации нет; статусы будущих работ — только в [tasks.md](tasks.md) по observed evidence.

## 1. Current Behavior (наблюдено по коду и конфигу)

- **Runtime-каталог.** `backend/app/actions/registry.py` регистрирует ровно 8 действий: SLEEP, EAT, DRINK, WORK, MOVE, BUY_ITEM, SOCIALIZE, IDLE. TRAVEL_EXTERNAL — явная команда вне registry, принимается только `POST /actions` и валидируется в `backend/app/actions/validators.py`; CONSTRUCT ставится маршрутом `POST /build` (`backend/app/api/app.py`), материалы проверяются при завершении задачи (`backend/app/actions/lifecycle.py`), а не в `validators.py`.
- **Флаги.** `social.enabled`, `org.enabled`, `romance.enabled` — OFF в `config/default.yaml` и `config/production.yaml`; `world.presence_authority_enabled` — OFF по умолчанию (`backend/app/config/config.py:26`), и только при нём регистрируются wish-маршруты (`backend/app/api/app.py:1641`).
- **Интересы.** Каталог 12 интересов — константа `backend/app/characters/personality.py:77`; интерес не регистрирует действие (031 R4).
- **Affinity.** `backend/app/actions/ranker.py:66` сопоставляет интерес с действием по подстрокам-ключевым словам; unmatched интерес не меняет score.
- **Память.** `backend/app/ai/memory.py` создаёт Memory только при `llm.enabled` и только для событий из `IMPORTANCE_MAP` (или смерти); SOCIAL_INTERACTION в карту не входит.
- **Пресеты.** Шесть системных пресетов и их интересы — `backend/app/characters/personality.py:48`; оси не ограничивают действия (026 §2).
- **Следствие.** Из 12 интересов только communication, relationships, travel и частично business/home/craft имеют реализованную опору; entertainment, music, creativity, nature, learning, sport не имеют ничего.

## 2. Proposed Design

- **Один артефакт-каталог, не код.** `spec.md` фиксирует классификацию `available`/`gated`/`none`/`future`, матрицу пресетов, правила допуска и шесть bounded-направлений; ничего не реализует.
- **Классификация по доказуемому признаку.** `available` — маршрут/валидатор и отсутствие гейта; `gated` — код есть, флаг OFF в конфиге; `none` — отсутствует в registry/маршрутах/конфиге; `future` — только кандидат с bounded issue.
- **Admission checklist для расширения** (R4): prerequisites, resources, time, verifiable effects, events, memory, visible intentions, autonomy criterion + grounding на существующие сущности + честный список «не обещать».
- **Пилоты.** Ровно два кандидата: `CREATIVE_WORK` (творчество как объект/факт) и `SHARED_MEAL` (социальная жизнь). Каждый получает собственный будущий bounded issue; этот артефакт их не реализует и не создаёт.
- **Трассировка.** Каждое утверждение о «доступно» ссылается на код/конфиг; каждое «будущее» помечено `future` и не показывается как доступное.
- **Связь с 033.** Visible intentions используют wish-поверхность 033 (proposal → accept/defer → task) и не создают обходной путь.
- **Связь с 030.** Волна 6 остаётся `pending`; этот каталог не меняет статус волны (обновление roadmap вне allowed paths).

## 3. Change Map

| Path | Change | Requirement |
|---|---|---|
| `specs/044-activity-catalog/spec.md` | Новый SDD-контракт каталога | R1–R12, §4–§7 |
| `specs/044-activity-catalog/plan.md` | Этот план | — |
| `specs/044-activity-catalog/tasks.md` | Ledger docs-only задач | — |

Других путей нет: production-код, тесты, конфиги, roadmap и UI не изменяются.

## 4. Validation Plan (этого артефакта)

1. **Markdown-разбор:** все три файла читаются как Markdown (заголовки, таблицы, code fence закрыт).
2. **Ссылки:** относительные ссылки указывают на существующие файлы (`../026-living-personality/spec.md`, `../030-delivery-roadmap/spec.md`, `../031-personality/spec.md`, `../033-motivation/spec.md`, `spec.md`, `plan.md`, `tasks.md`).
3. **Честность каталога:** каждое действие в §4 присутствует в registry/маршрутах/конфиге; ни одно `future`-действие не описано как доступное.
4. **Матрица:** у каждого из 12 интересов и 6 пресетов заполнена колонка честной границы.
5. **Git:** `git diff --check` exit 0; `git status --short` показывает только изменения файлов этой папки (плюс чужие untracked-файлы других воркеров); HEAD `f310296` не изменён.

## 5. Decision Gates

| Gate | Вопрос | Кто решает | До него |
|---|---|---|---|
| G1 | Принят ли каталог целиком | delivery-оркестратор + владелец | ничего не реализуется |
| G2 | Созданы ли два pilot issue | оркестратор | пилоты остаются `pending` |
| G3 | Эффект обучения | владелец/дизайн | learning остаётся `none` |
| G4 | Включение `SOCIALIZE` по умолчанию | владелец | SOCIALIZE остаётся `gated` |
| G5 | Спека медленного изменения личности | отдельная будущая работа | оси не меняются от занятий |

## 6. Risk Profile

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Каталог превращается в обещание механик | Средняя | Высокий | Уровни `available/gated/none/future`, правило R1, Gherkin-сценарий creator |
| Выдуманная профессия/POI/навык проникает из LLM-текста | Средняя | Высокий | R2, валидация по seed/config, сценарий «LLM предлагает художника» |
| Пилоты разрастаются до системы | Средняя | Средний | Жёсткие границы пилота и отдельные issue |
| Творчество остаётся нарративом | Средняя | Высокий | R3: объект/факт обязателен |
| Интересы воспринимаются как прокачка | Низкая | Средний | R7 + отдельная спека изменения личности |
| Память обещана без `IMPORTANCE_MAP` | Средняя | Средний | R6, поле memory в каждом эскизе |
| Дублирование с #401/033 | Низкая | Средний | Каталог ссылается на 033 и не переопределяет ranker |

## 7. Test Design (static, docs-only)

- `git diff --check` → пусто/exit 0.
- `git status --short` → только изменения `specs/044-activity-catalog/{spec,plan,tasks}.md` (плюс чужие untracked-файлы других воркеров, если появятся).
- `git rev-parse HEAD` до и после → `f310296` (неизменен).
- Проверка ссылок скриптом/вручную: каждая относительная ссылка существует.
- Ручной readback: ни одно будущее действие не помечено `available`.

## 8. Correct-Course Check

- **Почему каталог, а не сразу действия.** Шесть областей сразу дали бы неограниченный scope и скрытые обещания; каталог фиксирует честную матрицу и допускает только два ограниченных пилота.
- **Почему уровни доступа.** Без `gated` SOCIALIZE/romance/orgs выглядели бы доступными, хотя в default/production они выключены.
- **Почему объект/факт для творчества.** Текст и preview не меняют мир и не проходят Конституцию (серверная истина, event log).
- **Почему обучение без эффекта.** Skill-система не согласована; честнее оставить `none`, чем обещать прокачку.
- **Отклонённая альтернатива:** генерировать профессии/POI из описания личности LLM — нарушает R2 и Constitution Принцип 1; отклонено.
- **Отклонённая альтернатива:** менять оси личности от повторения занятий в этом же scope — R7, будущая спека.
