# 031 — Tasks (#398: личность, пресеты, шкалы, интересы, биография)

**Статус:** все задачи `pending` (не выполнены). База `8cd6949af051dc846936c4b8edf1b2f55fe9d6b7`, ветка `feat/398-personality`, 2026-11-29. Легенда: `pending` — не начато; `in-progress` — выполняется; `done` — подтверждено observed evidence; `blocked` — внешний блокер. Задача не становится `done` без записанной команды, base/head SHA и наблюдённого вывода (RED/GREEN отдельно). Документы не разрешают commit, merge, deploy и не закрывают #398.

## Implementation

| ID | Задача | Статус | Acceptance | Verification |
|---|---|---|---|---|
| T1 | RED: контрактные тесты P01 — системные пресеты, neutral, оси/интересы, band-описание, снимок | `pending` | P01 | `uv run pytest -q -rs tests/m398` — падает; вывод сохранён как RED |
| T2 | `characters/personality.py`: константы 6 пресетов, каталог 12 интересов, axis/interests/name-валидация, `describe_personality` | `pending` | P01 | `uv run pytest -q tests/m398/test_presets.py tests/m398/test_axes_interests.py tests/m398/test_description.py` — GREEN |
| T3 | `db/models.py`: `CharacterPersonality` + `CharacterPersonalityPreset` (аддитивно, CheckConstraint 0..100, unique `user_id,name_key`) | `pending` | P01, P03 | `uv run pytest -q -rs tests/m398`; `create_all` создаёт обе таблицы |
| T4 | Снимок + проекция: `create_snapshot`, `project_traits`; подключить `create_player_character(..., personality=None)` и `CharacterIn.personality` | `pending` | P01 | `uv run pytest -q tests/m398 tests/m67` — neutral даёт те же три нуля, custom — формулу |
| T5 | `characters/generator.py`: снимок NPC из уже вытянутых traits, интересы `[]`, без новых `rng` | `pending` | P01, P03 | `uv run pytest -q tests/characters` — детерминизм и набор traits не изменены |
| T6 | `api/app.py`: owner-only `personality` в `GET /characters/{cid}`; `PATCH /characters/{cid}/personality` с revision; CRUD `/personality/presets` с tenant-изоляцией | `pending` | P01, P02 | `uv run pytest -q tests/m398`; два PATCH с одним revision → один 200 и один 409 |
| T7 | `api/creator_routes.py`: `operation: "personality"` — строгая схема, revision-binding, существующие limiter/single-flight, ноль DB-записей; `generate`/`variant` без изменений | `pending` | P02 | `uv run pytest -q tests/m398/test_biography_draft.py tests/m120` — GREEN |
| T8 | Миграция: `derive_axes_from_traits`, `backfill_legacy_personality(apply=False/True)`, CLI `python -m app.characters.personality backfill --db ... [--dry-run]`; fixture `tests/m398/fixture_db.py` | `pending` | P03 | `uv run pytest -q tests/m398/test_migration.py` — второй прогон `inserted=0`, данные идентичны |
| T9 | Local rehearsal миграции дважды на fixture-БД, diff дампов и counts | `pending` | P03 | блок команд ниже; артефакты в `/tmp/opencode/m398/` |
| T10 | Регресс и полный quality gate на final head | `pending` | P01–P03 | `uv run pytest -q tests/m67 tests/m120 tests/characters`; `bash scripts/check.sh` |
| T11 | Независимый review, CI `gate`/`gitleaks`/`pip-audit`, protected-action validator | `pending` | P01–P03 | review findings закрыты; CI зелёный на head SHA |
| T12 | Evidence ledger (команды, SHA, RED/GREEN, CI) и честная граница: #398 не закрывается, production-миграция/deploy — отдельные lane-B/lane-A гейты | `pending` | P01–P03 | readback ledger; `git status --short` показывает только согласованный scope |

## Verification (exact commands)

Фокусные тесты:

```bash
uv run pytest -q -rs tests/m398
```

Регресс существующих контрактов (не изменять эти тесты):

```bash
uv run pytest -q tests/m67 tests/m120 tests/characters
```

Полный quality gate (ruff + весь набор без slow):

```bash
bash scripts/check.sh
```

Миграция дважды (после T8; fixture строит legacy-мир и не трогает рабочие данные):

```bash
mkdir -p /tmp/opencode/m398
uv run python -m tests.m398.fixture_db /tmp/opencode/m398/rehearsal.db
uv run python -m app.characters.personality backfill --db /tmp/opencode/m398/rehearsal.db --dry-run
uv run python -m app.characters.personality backfill --db /tmp/opencode/m398/rehearsal.db --apply
cat > /tmp/opencode/m398/dump.py <<'PY'
import sqlite3
import sys

db_path, out_path = sys.argv[1], sys.argv[2]
tables = [
    "character_personality", "character_traits", "characters",
    "character_profiles", "world_events",
]
con = sqlite3.connect(db_path)
with open(out_path, "w", encoding="utf-8") as out:
    for table in tables:
        out.write(f"## {table}\n")
        for row in con.execute(f"SELECT * FROM {table} ORDER BY 1"):
            out.write(repr(row) + "\n")
con.close()
PY
uv run python /tmp/opencode/m398/dump.py /tmp/opencode/m398/rehearsal.db /tmp/opencode/m398/run1.dump
uv run python -m app.characters.personality backfill --db /tmp/opencode/m398/rehearsal.db --apply
uv run python /tmp/opencode/m398/dump.py /tmp/opencode/m398/rehearsal.db /tmp/opencode/m398/run2.dump
diff -u /tmp/opencode/m398/run1.dump /tmp/opencode/m398/run2.dump
```

Ожидание: второй apply печатает `inserted=0`; `diff -u` по дампу личности и неизменяемых таблиц (traits/characters/profiles/world_events) пуст. Rollback репетиции — удалить `/tmp/opencode/m398/` (рабочая БД не использовалась).

Гигиена diff и scope:

```bash
git diff --check
git status --short
```

## RED/GREEN Discipline

- Каждый T1/T4/T6/T7/T8 начинается с теста, который падает на base и чей вывод сохранён; затем минимальная реализация до GREEN. Нельзя объявлять GREEN по памяти — только по наблюдённому выводу.
- Existing tests не ослабляются, не мокаются и не переписываются ради зелёного; `tests/m398/**` — единственные новые тесты.
- Evidence строки: `task`, `command`, `base_sha`, `head_sha`, `RED output`, `GREEN output`, дата. Для миграции — `inserted`/`skipped` из обоих прогонов и результат diff.

## Gates and Boundaries

- **Review:** значимое изменение требует независимого review; material findings закрыты до merge.
- **CI:** на final head зелёные `gate` (scripts/check.sh), `gitleaks`, `pip-audit`; protected-action validator — evidence, не замена CI.
- **Merge:** только delivery-оркестратор после `commit approved` на предъявленный scope; воркер не выполняет commit/push/PR/merge.
- **No deploy, no production migration:** PR #398 не деплоится и не запускает backfill на production; production-прогон — отдельная lane B (backup, dry-run, apply, повторный apply, rollback) после отдельного допуска. Lane-A deploy не входит в этот scope.
- **No #398 closure:** issue закрывается только после принятой реализации и evidence P01–P03 отдельным решением оркестратора/владельца.
- **No UI / no #399:** `app.js`, `style.css` и presence/арбитр не меняются; браузерная приёмка не заявляется.

## Definition of Done

- [ ] Согласованный scope совпадает с итоговым diff (только admitted paths).
- [ ] P01–P03 покрыты тестами и observed evidence, RED и GREEN записаны.
- [ ] Системные пресеты, оси, интересы, описание, снимок и tenant-изоляция доказаны тестами.
- [ ] Revision race и LLM off/timeout/invalid доказаны без записи состояния.
- [ ] Legacy-миграция идемпотентна: второй прогон `inserted=0`, дампы идентичны, биография/история/traits сохранены.
- [ ] `uv run pytest -q -rs tests/m398`, регресс-команды и `bash scripts/check.sh` зелёные на final head.
- [ ] Review, CI и protected-action validator завершены; unresolved material findings отсутствуют.
- [ ] Production-миграция и deploy явно не выполнены и вынесены в отдельные lane-гейты; #398 не закрыт этим scope.
