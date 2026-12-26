# 030 — Tasks: delivery roadmap, волны 0–6

Легенда статусов: `pending` — не выполнено; `in-progress` — выполняется; `done` — выполнено и подтверждено evidence; `blocked` — внешний блокер; `deferred` — отложено владельцем. Статус волны меняется только строкой ledger, не фактом закрытия issue.

## Волна 0 — bookkeeping (done)

| ID | Задача | Статус | Evidence / verification |
|---|---|---|---|
| W0-01 | Закрыть #367 (реализован) | `done` | CLOSED + комментарий; PR #407 → `35f48026` |
| W0-02 | Закрыть #368 (реализован) | `done` | CLOSED + комментарий; PR #408 → `136137ca` |
| W0-03 | Закрыть #369 (реализован) | `done` | CLOSED + комментарий; PR #409 → `d5f2f38` |
| W0-04 | Закрыть #383 (реализован и задеплоен) | `done` | CLOSED; дизайн `f8d3066`; production PR #418 → `42ff5b5`; deploy run `46219403152`; пробы `health=ok docs=404 static=200` |
| W0-05 | Закрыть #397 (контракт смержен) | `done` | уже был CLOSED; PR #406 → `8c684bca`; `specs/026-living-personality/*` |
| W0-06 | Закрыть принятый дизайн #354 | `done` | CLOSED + комментарий; #353 evidence |
| W0-07 | Закрыть принятый дизайн #363 | `done` | CLOSED + комментарий; `unified-ui/363-ui-components.svg` |
| W0-08 | Закрыть принятый дизайн #387 | `done` | CLOSED + комментарий; `nordic-coastal/387-master-style.svg` |
| W0-09 | Закрыть принятый дизайн #356 | `done` | CLOSED + комментарий; PR #412 → `f68aabe` |
| W0-10 | Закрыть принятый дизайн #357 | `done` | CLOSED + комментарий; `unified-ui` storyboard |
| W0-11 | Закрыть принятый дизайн #359 | `done` | CLOSED + комментарий; PR #413 → `da00a583` |
| W0-12 | Закрыть принятый дизайн #364 | `done` | CLOSED + комментарий; `unified-ui/364-navigation.svg` |
| W0-13 | Закрыть принятый дизайн #365 | `done` | CLOSED + комментарий; переделанный пилот принят |
| W0-14 | Закрыть принятый дизайн #366 | `done` | CLOSED + комментарий; `unified-ui/366-items.svg` |
| W0-15 | Закрыть принятый дизайн #372 | `done` | CLOSED + комментарий; `unified-ui/372-appearance.svg` |
| W0-16 | Закрыть принятый дизайн #386 | `done` | CLOSED + комментарий; `nordic-coastal` item language |
| W0-17 | Закрыть принятый дизайн #388 | `done` | CLOSED + комментарий; PR #414 → `77f2852d` |
| W0-18 | Закрыть принятый дизайн #394 | `done` | CLOSED + комментарий; `unified-ui/394-place.svg` |
| W0-19 | Закрыть принятый дизайн #391 | `done` | CLOSED + комментарий; Living Map LOD3 |
| W0-20 | Закрыть принятый дизайн #392 | `done` | CLOSED + комментарий; Living Map LOD2 |
| W0-21 | Закрыть принятый дизайн #393 | `done` | CLOSED + комментарий; Living Map LOD1 |
| W0-22 | Оставить #370 открытым (пробел viewport/focus/screenshots) | `done` | `OPEN`; пробел в `specs/029-pilot-acceptance/tasks.md` |
| W0-23 | Закрыть устаревший PR #371 | `done` | #371 CLOSED как superseded; #407 MERGED |
| W0-24 | Обновить тело #396: #397 merged, не open | `done` | тело: #397 `[x]` merged `8c684bca`; PR #406 (merged) |
| W0-25 | Создать roadmap spec | `done` | `specs/030-delivery-roadmap/{spec,plan,tasks}.md`; readback PASS |
| W0-26 | Заполнить Wave 0 evidence ledger | `done` | таблица ниже заполнена |

## Wave 0 evidence

| Поле | Значение |
|---|---|
| Волна / статус | 0 / `done` |
| Дата | 2026-11-29 |
| База | `7c2fd605fe30edfc67bd74fe10b426e103c4dc5a` |
| Head | `8cd6949af051dc846936c4b8edf1b2f55fe9d6b7` (PR #420 merge) |
| Закрытые completed | #367/#368/#369/#383; ранее — #397/#355/#373/#358 |
| Закрытые принятые дизайны | #354/#363/#387/#356/#357/#359/#364/#365/#366/#372/#386/#388/#394/#391/#392/#393 |
| #370 | OPEN; real viewport/focus/screenshots gap |
| PR #371 | CLOSED; superseded by merged #407 |
| #396 | тело обновлено: #397 merged `8c684bca`, PR #406 merged |
| Снимок open issues | 25 после волны 0 (было 41); не фиксированная истина |
| Проверки | `git diff --check`; `git status --short`; readback трёх файлов |

## Волна 1 — P0 runtime foundation + видимый purchase slice

**Статус волны:** `done` по реализации (2026-12-06): #398 завершён; #399 PR1/PR2/PR3a/PR3/PR4 merged (PR #424/#426/#428/#431/#433); purchase panel #432 реализован и принят (merged в PR #433); закрытие issue #399/#432 остаётся bookkeeping-шагом (на 2026-12-06 оба OPEN); production-миграция/deploy не выполнялись.

| Order | Issue | Зависимость | Done condition |
|---|---|---|---|
| 1 | #398 — личность, пресеты, шкалы, интересы, биография, custom | параллельно с #399 | `done` — PR #422 → `f6defb24189912a4088a3ca1824c7580b661c33a`; P01–P03 evidence; issue closed completed |
| 1 | #399 — presence/lease и единый арбитр инициативы | после #398 | `done` (реализация) — PR1 контракт/inventory done (PR #424 → `d6871e2`); PR2 dormant storage/lease merged (PR #426: head `4b0c52e3248aa9b426f073f0c2f2250b980f5955` → merge `71f6e49b9d3016d588f913f7f8fd630a58ad9a0a`; 94 passed фокус: 76 `tests/m399` + 18 schema-пинов, schema 48→53; полный гейт 2155 passed / 2 skipped / 13 deselected; CI gate/gitleaks/pip-audit success; peer PASS; validator APPROVE); PR3a caller-owned tick transaction seam merged (PR #428: head `f472afd41a06e00d29c5467eb9f20ed711688126` → merge `74646a1fdcf24b62073130fb9e75f253529d12de`; focused 104 passed; полный гейт 2165 passed / 2 skipped / 13 deselected; CI gate/gitleaks/pip-audit success; peer PASS; validator APPROVE; deploy/production-миграция не выполнялись); PR3 flag-gated арбитр merged (PR #431: head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` → merge `fdea9819d9683164a14776011a7517a8f37313fe` (2026-12-06)): focused 131 passed, полный гейт 2192 passed / 2 skipped / 13 deselected, peer PASS после F1–F5, CI зелёный на head (run `47618309740`, `conclusion=success`), validator APPROVE, architect APPROVE; B1 account-wide rotation, B2 ticker-flock durable generation, B3 account-delete cleanup закрыты; B4 закрыт аддитивно; PR4 merged (PR #433: head `37ac259877ed40e57dde2dd076ee7da46c62cf30` → merge `ab780256e2fe1804734e26b537c66efa662d1edd` (2026-12-06); focused `tests/m399` 182 passed; полный гейт 2271 passed / 2 skipped / 13 deselected; CI зелёный на head (run `47677856694`); validator APPROVE; architect APPROVE после 5 итераций; peer PASS после всех фиксов); #399 OPEN до bookkeeping; production-миграция/deploy не выполнялись; A01–A09/E01/E02/R01 evidence |
| 2 | #432 — purchase panel в Place (bounded implementation issue) | после #399; принятые #373/#358; существующий API | `done` (merged PR #433, head `37ac259877ed40e57dde2dd076ee7da46c62cf30`): панель показывает price/итог/баланс/статус/журнал, состояния before→accepted→active→completed/refused; вещь и баланс меняются только после confirmed; read-only preview `GET /places/{loc_id}/purchase-preview` (owner decision comment `7455968821`); browser/VM evidence, `tests/m432` 10 passed, `tests/m370` 13 passed |

**Done condition волны:** выполнено по реализации (2026-12-06) — #398 завершён, #399 PR1–PR4 merged с acceptance evidence; purchase panel #432 реализован и принят (read-only preview, без новой игровой механики); implementation issue зафиксирован (#432). Закрытие issue #399/#432 остаётся bookkeeping-шагом.

## Wave 1 evidence

| Поле | Значение |
|---|---|
| Дата | 2026-11-29 |
| База | `8cd6949af051dc846936c4b8edf1b2f55fe9d6b7` |
| #398 | PR #422 → `f6defb24189912a4088a3ca1824c7580b661c33a`; issue closed completed |
| Проверки #398 | `tests/m398` 166 passed; `bash scripts/check.sh` 2079 passed / 2 skipped; peer PASS WITH MINOR ISSUES; validator APPROVE |
| #399 | PR1 done: PR #424 → `d6871e2ee97b56e93db38a169cfd7c7f0015ea2d`; `tests/m399` 5 passed; полный gate 2084 passed / 2 skipped; peer PASS; validator APPROVE. PR2 done/merged: PR #426, head `4b0c52e3248aa9b426f073f0c2f2250b980f5955` → merge `71f6e49b9d3016d588f913f7f8fd630a58ad9a0a`; 94 passed фокус (76 `tests/m399` + 18 schema-пинов, schema 48→53); полный гейт 2155 passed / 2 skipped / 13 deselected; CI gate/gitleaks/pip-audit success; peer PASS; validator APPROVE. PR3a done/merged: PR #428, head `f472afd41a06e00d29c5467eb9f20ed711688126` → merge `74646a1fdcf24b62073130fb9e75f253529d12de`; focused 104 passed; полный гейт 2165 passed / 2 skipped / 13 deselected; CI gate/gitleaks/pip-audit success; peer PASS; validator APPROVE; deploy/production-миграция не выполнялись. PR3 done/merged: PR #431, head `f6f9022b01e9a8b1ac6cc42c62245631690bc6eb` → merge `fdea9819d9683164a14776011a7517a8f37313fe` (2026-12-06); flag-gated арбитр; focused 131 passed; полный гейт 2192 passed / 2 skipped / 13 deselected; peer review PASS после F1–F5; CI зелёный на head (run `47618309740`, `conclusion=success`); validator APPROVE; architect APPROVE; B1/B2/B3 закрыты. PR4 done/merged: PR #433, head `37ac259877ed40e57dde2dd076ee7da46c62cf30` → merge `ab780256e2fe1804734e26b537c66efa662d1edd` (2026-12-06); focused `tests/m399` 182 passed; полный гейт 2271 passed / 2 skipped / 13 deselected; CI зелёный на head (run `47677856694`); validator APPROVE; architect APPROVE после 5 итераций; peer PASS после всех фиксов; B4 закрыт аддитивно; #399 OPEN до bookkeeping |
| Purchase slice | `done` — #432 (merged PR #433, head `37ac259877ed40e57dde2dd076ee7da46c62cf30`): read-only preview `GET /places/{loc_id}/purchase-preview` (owner decision comment `7455968821`), browser/VM evidence, `tests/m432` 10 passed, `tests/m370` 13 passed |
| Production migration / deploy | не выполнялись; отдельные lane-B/lane-A гейты; PR2/PR3a/PR3/PR4 их не выполняют |

## Волна 2 — мотивация + идентичность

**Статус волны:** track A `done` (2026-12-15): #400/#401 merged в PR #435 → `e01fd89df1123b2d801aa628a8f06e9808d1d41b`; evidence: focused `tests/m400` 17 passed + `tests/m401` 22 passed, полный гейт `bash scripts/check.sh` 2310 passed / 2 skipped / 13 deselected, CI gate pass (run 49474769613), validator APPROVE, peer PASS; #400/#401 закрыты 2026-12-15 с evidence-комментариями. Track B `done`: design handoffs `docs/design/concepts/unified-ui/378-profile.html`, `384-login.html`, `385-create.html` (+ v1 SVG остаются concept boards) в PR #437; после merge волна 2 закрыта, production implementation — отдельная bounded работа. Rolling admission волн 2–6 записан в #396 (comment 7468051203).

| Order | Issue | Зависимость | Done condition |
|---|---|---|---|
| 1 | #400 — желания персонажа и независимые цели игрока | после #398; интеграция с #399 | `done` (PR #435 → `e01fd89`): M02/M03 evidence; goals и wishes разделены |
| 2 | #401 — мотивационный планировщик и локальный ИИ | после #398–#400 | `done` (PR #435 → `e01fd89`): M01/M04 evidence; deterministic fallback; rate cap |
| 1 | #378 — Профиль (дизайн) | параллельно | `done` — design handoff `docs/design/concepts/unified-ui/378-profile.html` (v1 `378-profile.svg` остаётся concept board); PR #437 |
| 2 | #384 → #385 — Вход → Создание персонажа (дизайн) | #385 после #384 | `done` — design handoffs `docs/design/concepts/unified-ui/384-login.html`, `385-create.html` (v1 `384-login.svg`/`385-create.svg` остаются concept boards); доигровая ветка без игрового HUD; Playwright: 0 console errors, состояния, desktop/mobile, overflow; PR #437 |

**Done condition волны:** #400/#401 закрыты с evidence; #378/#384/#385 закрыты с evidence после merge PR трека B (design handoffs: `docs/design/concepts/unified-ui/378-profile.html`, `384-login.html`, `385-create.html`); будущая реализация — отдельные bounded issues.

## Волна 3 — initiative UX + реализация

**Статус волны:** `done`: design batch 3 delivered in PR #438 (branch `design/wave3-402-403-376-377`) — four interactive handoffs `402-thoughts.html`, `403-return.html`, `376-tasks.html`, `377-goal.html` (+ concept boards `402-thoughts.svg`, `403-return.svg`; v1 `376-tasks.svg`/`377-goal.svg` untouched). Все три implementation-направления доставлены: goals via #440 (PR #442 → `791968d402ffab24f9d5ad064cf954609e7b66d1`), editor/profile via #439 (PR #443), thoughts/return via #441 (PRs #444–#448, final merge `4256764e001445d5ae464dc93524e6a36d48b5c8`). Rolling admission волн 2–6 — #396 comment 7468051203.

| Order | Issue | Зависимость | Done condition |
|---|---|---|---|
| 1 | #402 — дизайн мыслей над персонажем | семантика #397/#400 | `done` (design, PR #438): один bubble, до 3 предложений, 12 состояний, атлас #390, без режимов |
| 1 | #403 — дизайн возвращения и сводки | семантика #397/#399 | `done` (design, PR #438): немодальная сводка, 3–5 подтверждённых событий, честный downtime, 6 состояний |
| 1→2 | #376 → #377 — Дела → Цель (дизайн) | после #400 | `done` (design, PR #438): `376-tasks.html` и `377-goal.html`; дела/цели без обязательных квестов, ноль целей — нормально |
| 3 | новые bounded UI issues: editor/profile | после #398 и принятых #378/#385 | `done` (#439; PR #443 → `f3acfc5207528d29e5b8fae7524ba3a2e62714e4`): редактор/профиль реализованы, browser evidence; `tests/m439` 18 passed (VM + real Chromium); focused 460 passed; полный гейт 2350 passed / 2 skipped; architect APPROVE; независимый review без CRITICAL; visual re-review APPROVE; скриншоты `shared/lifesim-w3-profile-*.png`, `shared/lifesim-w3-create-*.png`; без mode selector, без редактирования личности после создания, без backend/schema/deploy |
| 3 | новые bounded UI issues: thoughts/return | после #402/#403 и #399 | `done` (#441; PRs #444–#448, final merge `4256764e001445d5ae464dc93524e6a36d48b5c8`): мысли/возвращение реализованы, browser evidence; `tests/m399` 206 passed; `tests/m400+m399+m401` 258 passed; `tests/m441` 33 passed (VM + real Chromium); полный гейт зелёный; C1/C2a/C2b/M2 resolved; issue #441 закрыт; скриншоты `shared/lifesim-w3-thoughts-*.png`, `shared/lifesim-w3-return-*.png` |
| 3 | новые bounded UI issues: goals | после #400/#401 и #377 | `done` (#440; PR #442 → `791968d402ffab24f9d5ad064cf954609e7b66d1`): цели/желания реализованы, browser evidence; `tests/m440` 22 passed (VM + real Chromium); полный гейт 2332 passed / 2 skipped; CI зелёный; #440 закрыт; скриншоты `shared/lifesim-w3-goal-*.png`, `shared/lifesim-w3-tasks-*.png` |

**Done condition волны:** #402/#403/#376/#377 приняты и закрыты; три implementation-направления реализованы отдельными PR с evidence; дубли #367–#370 не созданы.

## Волна 4 — социальный мир + production Living Map

**Статус волны:** `done`: design PRs #449/#450/#451 and Living Map implementation PR #454 delivered with evidence; related wave-5 implementation/acceptance PRs #460/#461/#463/#464 are merged and recorded in the #405 matrix.

| Order | Issue | Зависимость | Done condition |
|---|---|---|---|
| 1→2 | #374 → #375 — Люди → Чат (дизайн) | после волны 3 | приняты люди/чат |
| 1 | #379 — Дом (дизайн) | после #378 | принят дом |
| 1 | #380 — Карьера (дизайн) | после #378 | принята карьера |
| 1→2 | #360 → #381 — визуальная история → События | после эталонов | приняты история/события |
| 1 | #382 — Внешний мир / поездки (дизайн) | после волны 3 | принят внешний мир |
| 1 | #389 — реальные Flux style frames | после эталонов | приняты frames и правила отбраковки |
| 2 | Living Map LOD1 из #393 | параллельно дизайну | реализован остров; один world coordinate space |
| 3 | Living Map LOD2 из #392 | после LOD1 | реализован район, наследует LOD1 |
| 4 | Living Map LOD3 из #391 | после LOD2 | реализовано поселение с фактическими anchors |
| 5 | Place из #394 | после LOD3 | единый экран осмотра/сцен/действий; MOVE только в конкретную локацию |

**Done condition волны:** дизайн-issues приняты и закрыты; LOD1→LOD2→LOD3→Place реализованы bounded issues с browser evidence; карта не меняет симуляцию.

## Волна 5 — интеграция и приёмка

**Статус волны:** `done`: #405 matrix closed (21 COVERED, 0 PARTIAL, 0 GAP); #390 design-only atlas delivered in PR #455 (design artifact only; not production code or implementation evidence); #370 pilot acceptance delivered in PR #456 (authority fixes) with tracked browser companions committed in PR #462 and running in the CI gate.

| Order | Issue | Зависимость | Done condition |
|---|---|---|---|
| 1 | #405 — полная матрица #396 | после реализаций волн 1–4 | все acceptance ID #397 имеют evidence; CI/browser/migration-rollback |
| 1 | #390 — полный интерактивный атлас | после дизайна волн 1–4 | 16 статических маршрутов + динамический Place + три LOD; desktop/mobile и негативные сценарии |
| 2 | #370 — реальная браузерная приёмка пилота | если не закрыт раньше | viewport 1440×900/390×844, keyboard/focus, overflow, screenshots |

**Done condition волны:** #405/#390 закрыты с evidence; #370 закрыт реальной браузерной приёмкой или явно перенесён с причиной; атлас не объявляется production-кодом.

## Волна 6 — post-MVP расширения

**Статус волны:** `done`: #404 accepted in PR #457; pilots delivered — CREATIVE_WORK #465 via PR #468, SHARED_MEAL #466 via PR #469, each with tests + peer review + green CI gate.

| Order | Issue | Зависимость | Done condition |
|---|---|---|---|
| 1 | #404 — каталог реальных занятий и план расширения песочницы | после #401 | `done` (#457): каталог реальных занятий и план расширения песочницы принят; не блокирует MVP |
| 2 | bounded creative/social pilots | после #401/#404 | `done` — #465/#468 (CREATIVE_WORK, tests/m465); #466/#469 (SHARED_MEAL, tests/m466); каждый pilot — отдельный scope/PR с evidence |
| 3 | дальнейшие implementation issues | после принятых handoff | `pending` — bounded issues без дублей; no further pilots proposed by spec 044; separate admission required |

**Done condition волны:** #404 принят; каждый pilot/implementation issue закрыт с evidence; post-MVP не смешивается с приёмкой MVP.
