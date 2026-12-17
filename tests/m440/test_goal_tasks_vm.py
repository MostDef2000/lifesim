"""Accepted Goal and Tasks journeys through the production app in the #307 VM.

The VM observes DOM and fetch behavior, not computed CSS or browser layout.
"""

import re

import pytest
from tests.m307.journey_harness import (
    FEED_EVENT_30704,
    _journey_responses,
    _resp,
    _tasks_resp,
    facts,
    run_scenarios,
    unhandled,
)

DESIRE = "/characters/1/desire"
INTERPRET = f"{DESIRE}/interpret"
OPPORTUNITIES = f"{DESIRE}/opportunities"
GOALS = "/characters/1/goals"
TASKS = "/characters/1/tasks"
EVENTS = "/world/events?since=0&limit=100"
OLD_GOAL = {"source_text": "Познакомиться с соседями", "status": "active"}
DRAFT = "Хочу чинить лодки и жить этим"
CHIP = "Хочу открыть своё дело"
TOPIC = "Дело и достаток"

DRIVER = """
    await __settle();
    const node = id => document.getElementById(id);
    const text = id => node(id)?.textContent ?? null;
    const field = () => node('desire-input')?.value ?? null;
    const calls = (from = 0) => __net.log.slice(from).map(e => [
      e.opts.method || 'GET', e.url, e.opts.body ? JSON.parse(e.opts.body) : null,
    ]);
    const writes = () => calls().filter(([method]) => !['GET', 'HEAD'].includes(method));
    const ok = body => ({ status: 200, body });
    const submit = () => node('desire-submit').click();
    async function click(label) {
      if (!__clickButton(label)) throw Error('Missing button: ' + label);
      await __settle();
    }
"""


def _run(name, driver, *, screen="desire", responses=None):
    results = run_scenarios([{
        "name": name,
        "initialHash": f"#/{screen}",
        "responses": {**_journey_responses(), **(responses or {})},
        "driver": DRIVER + driver,
    }])
    assert unhandled(results, name) == []
    return facts(results, name)


def _desire_read(desire, *opportunities):
    return _resp(200, {"desire": desire, "opportunities": list(opportunities)})


def _interpretation(**metadata):
    return {"catalog_key": "enterprise", "interpretation": {"title_ru": TOPIC, **metadata}}


def _post(url, text):
    return ["POST", url, {"text": text}]


def test_null_desire_and_empty_tasks_are_read_only():
    r = _run("empty", """
        const goal = {
          empty: text('desire-empty'), now: text('desire-now'), field: field(),
          active: text('desire-active'), preview: text('desire-confirm'),
        };
        await click('Дела');
        globalThis.__result = {
          goal, current: text('tasks-active'), nearby: text('tasks-goal'),
          next: document.querySelectorAll('.tasks-empty').map(el => el.textContent),
          opps: text('tasks-opps'), history: text('tasks-history'), writes: writes(),
        };
    """)
    assert "Ноль целей — нормально" in (r["goal"]["empty"] or "")
    assert "Сейчас нет текущего или запланированного дела" in r["goal"]["now"]
    assert r["goal"]["field"] == ""
    assert r["goal"]["active"] is r["goal"]["preview"] is None
    assert "Сейчас нет активного дела" in r["current"]
    assert "Ничего не запланировано." in r["next"]
    assert "Ближняя цель не задана" in r["nearby"]
    assert "Желание не задано" in r["opps"]
    assert "История пуста" in r["history"]
    assert r["writes"] == []


@pytest.mark.parametrize(
    ("metadata", "chip"),
    [
        pytest.param({"interpreted_by": "llm"}, "LLM", id="llm"),
        pytest.param({}, "Разбор по каталогу", id="missing-marker"),
        pytest.param({"interpreted_by": "LLM", "source": "llm"},
                     "Разбор по каталогу", id="nonmatching-marker"),
    ],
)
def test_chip_only_fills_and_interpretation_is_not_creation(metadata, chip):
    r = _run("interpret", """
        const start = __net.log.length;
        __type('desire-input', 'Мой свободный текст');
        await click('Хочу открыть своё дело');
        const filled = { field: field(), calls: calls(start) };
        submit();
        const pending = { disabled: node('desire-submit').disabled,
                          label: text('desire-submit'), preview: text('desire-confirm') };
        // The VM delivers even a direct click on a disabled button: exercise the guard.
        submit();
        await __settle();
        const released = __release('/characters/1/desire/interpret');
        await __settle();
        globalThis.__result = {
          filled, pending, released, calls: calls(start), writes: writes(),
          preview: text('desire-confirm'), active: text('desire-active'),
          attribution: document.querySelector('.desire-attr-chip')?.textContent ?? null,
        };
    """, responses={INTERPRET: _resp(200, _interpretation(**metadata), __hold=True)})
    assert r["filled"] == {"field": CHIP, "calls": []}
    assert r["pending"] == {"disabled": True, "label": "Разбираем запрос…", "preview": None}
    assert r["released"]
    assert r["calls"] == r["writes"] == [_post(INTERPRET, CHIP)]
    assert CHIP in r["preview"] and TOPIC in r["preview"]
    assert "Интерпретация · не факт" in r["preview"]
    assert r["attribution"] == chip
    assert r["active"] is None


def test_stale_interpretation_is_discarded_and_ambiguous_text_stays_editable():
    r = _run("stale-and-ambiguous", """
        const url = '/characters/1/desire/interpret';
        const snapshot = () => ({
          field: field(), disabled: node('desire-submit')?.disabled,
          preview: text('desire-confirm'),
          clarification: text('desire-clarify'), active: text('desire-active'),
          canConfirm: document.querySelectorAll('button')
            .some(b => b.textContent === 'Подтвердить'),
        });
        __type('desire-input', 'Хочу своё дело');
        submit();
        __type('desire-input', 'Хочу всего понемногу');
        const released = __release(url);
        await __settle();
        const stale = snapshot();
        __setResponse(url, ok({ catalog_key: null, clarification: 'Какой цели хотите достичь?' }));
        submit();
        await __settle();
        globalThis.__result = { released, stale, ambiguous: snapshot(), writes: writes() };
    """, responses={INTERPRET: _resp(200, _interpretation(), __hold=True)})
    assert r["released"]
    assert r["stale"]["clarification"] is None
    assert "Какой цели хотите достичь?" in r["ambiguous"]["clarification"]
    assert "цель не создана и не изменена" in r["ambiguous"]["clarification"]
    for snap in (r["stale"], r["ambiguous"]):
        assert snap["field"] == "Хочу всего понемногу"
        assert snap["preview"] is snap["active"] is None
        assert not snap["disabled"] and not snap["canConfirm"]
    assert r["writes"] == [
        _post(INTERPRET, "Хочу своё дело"), _post(INTERPRET, "Хочу всего понемногу"),
    ]


def test_edit_cancel_and_clarification_do_not_replace_the_active_goal():
    r = _run("replacement", """
        const draft = 'Хочу чинить лодки и жить этим';
        const old = text('desire-active');
        async function preview() {
          await click('Заменить цель');
          __type('desire-input', draft);
          submit();
          await __settle();
        }
        await preview();
        const start = __net.log.length;
        await click('Изменить');
        const edited = field();
        await click('Отменить');
        const cancelled = { active: text('desire-active'), field: field(), calls: calls(start) };
        await preview();
        const beforeConfirm = writes();
        const confirmStart = __net.log.length;
        await click('Подтвердить');
        globalThis.__result = {
          old, edited, cancelled, beforeConfirm, calls: calls(confirmStart), writes: writes(),
          refused: { active: text('desire-active'), field: field(), preview: text('desire-confirm'),
                     accepted: text('desire-accepted'), clarification: text('desire-clarify') },
        };
    """, responses={
        OPPORTUNITIES: _desire_read(OLD_GOAL),
        INTERPRET: _resp(200, _interpretation()),
        DESIRE: _resp(200, {
            "desire": None, "catalog_key": None, "clarification": "Уточните новую цель",
        }),
    })
    assert OLD_GOAL["source_text"] in r["old"]
    assert r["edited"] == DRAFT
    assert r["cancelled"] == {"active": r["old"], "field": None, "calls": []}
    assert r["beforeConfirm"] == [_post(INTERPRET, DRAFT)] * 2
    assert r["calls"] == [_post(DESIRE, DRAFT)]
    assert r["writes"] == [*r["beforeConfirm"], _post(DESIRE, DRAFT)]
    assert r["refused"]["active"] == r["old"]
    assert r["refused"]["field"] == DRAFT
    assert r["refused"]["preview"] is r["refused"]["accepted"] is None
    assert "Уточните новую цель" in r["refused"]["clarification"]


def test_confirmation_receipt_survives_failed_refresh_and_retry_is_get_only():
    r = _run("confirmation", """
        const writeUrl = '/characters/1/desire';
        const readUrl = writeUrl + '/opportunities';
        __type('desire-input', 'Хочу чинить лодки и жить этим');
        submit();
        await __settle();
        const start = __net.log.length;
        const confirm = node('desire-confirm').querySelectorAll('button')
          .find(b => b.textContent === 'Подтвердить');
        confirm.click();
        const pending = { disabled: confirm.disabled, accepted: text('desire-accepted') };
        confirm.click();
        __setResponse(readUrl, { status: 503, body: { detail: 'unavailable' } });
        const desire = { source_text: 'Хочу чинить лодки и жить этим', status: 'active' };
        const released = __release(writeUrl, ok({ desire }));
        await __settle();
        const accepted = {
          text: text('desire-accepted'), active: text('desire-active'), calls: calls(start),
          preview: text('desire-confirm'),
        };
        const retryStart = __net.log.length;
        __setResponse(readUrl, ok({
          desire, opportunities: [{ title: 'Заказ в мастерской' }],
        }));
        const retried = __clickButton('Перечитать');
        await __settle();
        globalThis.__result = {
          pending, released, accepted, retried, calls: calls(retryStart), writes: writes(),
          active: text('desire-active'), receiptAfterRetry: text('desire-accepted'),
          opportunities: text('desire-opps'),
        };
    """, responses={
        INTERPRET: _resp(200, _interpretation()),
        DESIRE: _resp(200, None, __hold=True),
    })
    read = ["GET", OPPORTUNITIES, None]
    assert r["pending"] == {"disabled": True, "accepted": None}
    assert r["released"]
    assert r["accepted"]["calls"] == [_post(DESIRE, DRAFT), read]
    assert "Цель принята" in (r["accepted"]["text"] or "")
    assert DRAFT in r["accepted"]["text"]
    assert "перечитать текущее состояние не удалось" in r["accepted"]["text"]
    assert r["accepted"]["active"] is r["accepted"]["preview"] is None
    assert r["retried"] and r["calls"] == [read]
    assert DRAFT in r["active"] and "статус: Активно" in r["active"]
    assert "Заказ в мастерской" in r["opportunities"]
    assert r["receiptAfterRetry"] is None
    assert r["writes"] == [_post(INTERPRET, DRAFT), _post(DESIRE, DRAFT)]


def _task(task_id, kind, status, **fields):
    return {"id": task_id, "task_type": kind, "status": status, **fields}


ACTIVE = _task(41, "WORK", "active", source="player", ends_at=1510,
               parameters={"reason": "Починить лодку", "location_id": 2})


def test_real_active_task_precedes_queue_and_only_server_outcomes_enter_history():
    r = _run("mixed-tasks", """
        // The shared VM shim drops nullish append arguments; the browser stringifies them.
        const createElement = document.createElement.bind(document);
        document.createElement = (...args) => {
          const el = createElement(...args);
          const append = el.append.bind(el);
          el.append = (...kids) => append(...kids.map(kid => kid == null ? String(kid) : kid));
          return el;
        };
        await click('Дела');
        const snapshot = () => ({
          current: text('tasks-active'),
          state: node('tasks-active').querySelector('.tasks-state-line')?.textContent ?? null,
          stage: node('tasks-active').querySelector('.tasks-scale-step.on')?.textContent ?? null,
          queue: document.querySelectorAll('.tasks-next-item').map(el => el.textContent),
          history: node('tasks-history').querySelectorAll('li').map(el => el.textContent),
          historyPanel: text('tasks-history'),
          progressBars: document.querySelectorAll('progress').length
            + document.querySelectorAll('div')
              .filter(el => el.getAttribute('role') === 'progressbar').length,
        });
        const initial = snapshot();
        __advance(60_000);
        await __settle();
        globalThis.__result = { initial, later: snapshot(), writes: writes() };
    """, responses={TASKS: _tasks_resp(
        active=[
            _task(55, "DRINK", "queued"),
            _task(44, "SOCIALIZE", "STARTED"),
            ACTIVE,
            _task(40, "EAT", "queued"),
        ],
        planned=[_task(42, "SLEEP", "planned"), _task(39, "MOVE", "planned")],
        recent=[
            _task(38, "BUY_ITEM", "failed", completed_at=1503,
                  parameters={"reason": "Не хватает монет", "object_type": "jacket"}),
            _task(36, "CONSTRUCT", "cancelled", completed_at=1502,
                  parameters={"object_type": "shed"}),
            _task(37, "EAT", "completed", completed_at=1501),
        ],
    )})
    snap = r["initial"]
    assert "работа" in snap["current"] and snap["state"] == snap["stage"] == "Активно"
    assert "null" not in snap["current"]
    assert "Источник: игрок" in snap["current"] and "Починить лодку" in snap["current"]
    assert "Плановое окончание по оценке сервера: День 2, 01:10" in snap["current"]
    assert snap["queue"] == [
        "питьё · Принято · в очереди",
        "общение · Неизвестно · начата",
        "еда · Принято · в очереди",
        "сон · Принято · запланировано",
        "перемещение · Принято · запланировано",
    ]
    assert snap["history"] == [
        "покупка · Отказ · время сервера: День 2, 01:03 · Не хватает монет",
        "строительство · Отменено · время сервера: День 2, 01:02 · сарай",
        "еда · Завершено · время сервера: День 2, 01:01",
    ]
    assert "не лента событий" in snap["historyPanel"]
    assert snap["progressBars"] == 0
    assert not re.search(r"%|осталось|до конца|успеш", snap["current"], re.I)
    assert r["later"] == snap
    assert r["writes"] == []


def test_opportunities_failure_does_not_hide_tasks_and_retry_only_rereads_opportunities():
    r = _run("opportunities-retry", """
        const snapshot = () => ({
          current: text('tasks-active'), goal: text('tasks-goal'), opps: text('tasks-opps'),
        });
        const before = snapshot();
        const start = __net.log.length;
        __setResponse('/characters/1/desire/opportunities', ok({
          desire: { source_text: 'Ремонт лодок', status: 'active' },
          opportunities: [{ title: 'Заказ в мастерской', reason: 'Нужен ремонт' }],
        }));
        const retried = __clickButton('Повторить');
        await __settle();
        globalThis.__result = { before, after: snapshot(), retried,
                                calls: calls(start), writes: writes() };
    """, screen="tasks", responses={
        TASKS: _tasks_resp(active=[ACTIVE]),
        GOALS: _resp(200, [{"source_text": "Ремонт лодок", "status": "active"}]),
        OPPORTUNITIES: _resp(503, {"detail": "unavailable"}),
    })
    before, after = r["before"], r["after"]
    assert "Починить лодку" in before["current"] and "Активно" in before["current"]
    assert "Ремонт лодок" in before["goal"]
    assert "Возможности недоступны" in before["opps"]
    assert not re.search(r"нет цели|не задан|нет возможностей", before["opps"], re.I)
    assert r["retried"] and r["calls"] == [["GET", OPPORTUNITIES, None]]
    assert "Заказ в мастерской" in after["opps"] and "Нужен ремонт" in after["opps"]
    assert "недоступны" not in after["opps"]
    assert after["current"] == before["current"] and after["goal"] == before["goal"]
    assert r["writes"] == []


def test_goal_tasks_events_place_and_return_links_do_not_mutate_game():
    r = _run("navigation", """
        const stops = [];
        async function follow(label, anchor = false, selector = '#app') {
          const found = anchor ? __clickAnchor(label) : __clickButton(label);
          await __settle();
          stops.push({ found, hash: location.hash,
                       text: document.querySelector(selector)?.textContent ?? null });
        }
        await follow('Дела', false, '#tasks-active');
        await follow('Журнал событий →', true);
        await follow('Место →', true, '.place-topbar-title');
        await follow('Дела', false, '#tasks-active');
        await follow('Экран «Цель»', true, '#desire-active');
        globalThis.__result = { stops, calls: calls(), writes: writes() };
    """, responses={
        OPPORTUNITIES: _desire_read(OLD_GOAL),
        TASKS: _tasks_resp(active=[ACTIVE]),
        EVENTS: _resp(200, [FEED_EVENT_30704]),
    })
    assert [stop["hash"] for stop in r["stops"]] == [
        "#/tasks", "#/events", "#/location/2", "#/tasks", "#/desire",
    ]
    for stop, content in zip(r["stops"], [
        "Починить лодку", FEED_EVENT_30704["text"], "Магазин",
        "Починить лодку", OLD_GOAL["source_text"],
    ], strict=True):
        assert stop["found"] and content in stop["text"]
    assert ["GET", EVENTS, None] in r["calls"]
    assert r["writes"] == []
