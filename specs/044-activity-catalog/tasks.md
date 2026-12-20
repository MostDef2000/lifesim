# 044 — Tasks: activity catalog (#404), docs-only

**Статус:** docs-only ledger. Production-код, тесты, миграции и deploy не входят. Статусы обновляются только по observed evidence (команда → вывод), записанному ниже. Номера будущих issue не присвоены.

Легенда: `pending` — не начато; `in-progress` — выполняется; `done` — подтверждено observed evidence; `blocked` — внешний блокер.

## W6-A — каталог-артефакт (эта работа)

| ID | Задача | Статус | Done condition |
|---|---|---|---|
| W6A-01 | `spec.md`: матрица интересов/пресетов, правила R1–R12, шесть направлений, два пилота, Gherkin | `done` | Файл создан; ни одно будущее действие не помечено доступным |
| W6A-02 | `plan.md`: текущее поведение, дизайн, risk profile, validation plan | `done` | Файл создан; каждый факт §1 подтверждён кодом/конфигом |
| W6A-03 | `tasks.md`: этот ledger | `done` | Файл создан; нет production-задач |
| W6A-04 | Статические проверки артефакта | `done` | `git diff --check` exit 0; HEAD `f310296` неизменен; в `git status --short` только изменения `specs/044-activity-catalog/` (+ чужие untracked-файлы других воркеров); Markdown-проверка: 0 ошибок |

## W6-B — будущие пилоты (вне этой работы)

| ID | Задача | Статус | Done condition |
|---|---|---|---|
| W6B-01 | Создать bounded issue «044-P1: creativity pilot CREATIVE_WORK» | `pending` | Issue существует; scope = один action, один объект, одно событие, память отдельным решением |
| W6B-02 | Создать bounded issue «044-P2: social pilot SHARED_MEAL» | `pending` | Issue существует; scope = один task type, два участника, кухонный запас, relationship-delta |
| W6B-03 | Реализация и evidence пилотов | `pending` | Отдельные PR с командами и observed output; не в этом ledger |

## W6-C — отложенные решения (не MVP)

| ID | Задача | Статус | Done condition |
|---|---|---|---|
| W6C-01 | Решение об эффекте обучения (blueprint-факт / заметка / память) | `pending` | Решение записано в отдельном issue/спеке; до него learning = `none` |
| W6C-02 | Спека медленного изменения личности через опыт | `pending` | Отдельный SDD-артефакт; до него оси не меняются от занятий |
| W6C-03 | Решение о `social.enabled` по умолчанию | `pending` | Решение владельца; до него SOCIALIZE = `gated` |

## Verification (точные команды; заполняется наблюдаемым выводом)

```bash
cd lifesim
git diff --check        # ожидается exit 0, без вывода
git status --short      # ожидается только M specs/044-activity-catalog/{spec,plan,tasks}.md (+ чужие untracked-файлы)
git rev-parse --short HEAD  # ожидается f310296 (неизменен)
```

Observed (2026-12-21, `spec/wave6-catalog`, родитель `cd7e48a` — merge PR #455):

- `git diff --check` → без вывода, exit 0.
- `git status --short` → ` M specs/044-activity-catalog/plan.md`, ` M specs/044-activity-catalog/spec.md`, ` M specs/044-activity-catalog/tasks.md`, `?? tests/m370/test_pilot_browser.py`, `?? tests/m370/test_pilot_frame_browser.py`; последние два — untracked-файлы другого воркера, не создавались и не изменялись этой работой.
- `git rev-parse --short HEAD` → `f310296` (до и после записи, неизменен).
- Markdown-check (fence balance, один H1 на файл, относительные ссылки, ширина таблиц): `ERRORS: none`, exit 0.
- Сверка §4.1 с registry: множество действий совпадает (`MATCH: True`).

## Definition of Done (этой docs-работы)

- [x] Три файла существуют в allowed paths.
- [x] Каталог разделяет `available`/`gated`/`none`/`future`; ни одно будущее действие не выдано за доступное.
- [x] Есть матрица шести пресетов и матрица 12 интересов.
- [x] Шесть направлений с восемью полями допуска.
- [x] Ровно два pilot candidates, каждый ссылается на свой будущий issue.
- [x] Медленное изменение личности явно отложено.
- [x] Статические проверки прогнаны и записаны (W6A-04).
- [x] Нет коммита, push, PR, deploy.
