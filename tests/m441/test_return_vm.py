"""#441 PR5: return-summary journeys through the production JS and VM DOM."""

import json

import pytest
from tests.m307 import journey_harness as journey
from tests.m307.journey_harness import _resp, _tasks_resp, facts, unhandled
from tests.m441.test_thoughts_vm import HEARTBEAT, JOIN, requests, scenario

MESSAGES = {
    "first": "Это ваш первый вход в мир.",
    "returned": "Пока вас не было, произошли события.",
    "empty": "Пока вас не было, ничего значимого не произошло.",
    "incomplete": "Часть истории отсутствует",
}
EVENTS = [
    {"id": 44100 + i, "event_type": "TASK_COMPLETED", "game_timestamp": 1480 - i,
     "text": text}
    for i, text in enumerate((
        "Фар принёс воду к колодцу.",
        "Торговка открыла лавку.",
        "На площади зажгли фонарь.",
        "Мельник принёс мешок муки.",
        "У ворот остановилась повозка.",
        "Старый след на тропе.",
    ))
]
TASK = {"id": 44107, "task_type": "WORK", "status": "active", "ends_at": 1700}
TASKS = "/characters/1/tasks"
JOURNAL = "/world/events?since=0&limit=100"
NOW = "Сейчас: Площадь · работа · активна"
LINKS = [
    ["К миру", "#/world"],
    ["Журнал событий", "#/events"],
    ["Продолжить задачу", "#/tasks"],
]


def receipt(state, epoch=7):
    return {
        "state": "PRESENT", "authority_epoch": epoch,
        "return_summary": {
            "state": state, "message": MESSAGES[state],
            "events": EVENTS if state == "returned" else [],
            "location": {"id": 1, "name": "Площадь"},
            "task": TASK if state in ("returned", "incomplete") else None,
        },
    }


DRIVER = r"""
const panel = () => document.getElementById("return-summary");
const close = () => panel()?.querySelector("button");
function view() {
  const p = panel();
  return {
    count: document.querySelectorAll("#return-summary").length,
    tag: p?.tagName ?? null,
    modal: p?.getAttribute("aria-modal") ?? null,
    role: p?.getAttribute("role") ?? null,
    text: p?.textContent ?? "",
    events: Array.from(p?.querySelectorAll(".return-event-text") || [], el => el.textContent),
    links: Array.from(p?.querySelectorAll("a") || [],
                      el => [el.textContent, el.getAttribute("href")]),
    toast: document.getElementById("toast").textContent,
    app: document.getElementById("app").textContent,
    hash: location.hash,
    traffic: __net.log.map(({url, opts}) => [
      opts.method || "GET", url, opts.body ? JSON.parse(opts.body) : null,
    ]),
  };
}
"""

SCENARIOS = [
    *(scenario(state, DRIVER + """
        await __settle();
        globalThis.__result = view();
    """, responses={JOIN: _resp(200, receipt(state))}) for state in MESSAGES),
    *(scenario(method, DRIVER + """
        await __settle();
        const origin = document.querySelector(".world-pill").querySelector("a");
        origin.focus();
        const waiting = view();
        const released = __release("/presence/join");
        await __settle();
        const opened = view();
        const focusStayed = document.activeElement === origin;
        const control = close();
        control?.focus();
        if (METHOD === "escape") __fireKey("Escape");
        else control?.click();
        const restored = document.activeElement === origin;
        globalThis.__result = {waiting, released, opened, focusStayed, restored, closed: view()};
    """.replace("METHOD", json.dumps(method)), responses={
        JOIN: _resp(200, receipt("returned"), __hold=True),
    }) for method in ("close", "escape")),
    scenario("navigation", DRIVER + """
        await __settle();
        const initial = view();
        const taskLink = __clickAnchor("Продолжить задачу");
        await __settle();
        const tasks = {...view(), status: document.querySelector(".tasks-state-line")?.textContent};
        const journalLink = __clickAnchor("Журнал событий");
        await __settle();
        const journal = view();
        const worldLink = Array.from(panel()?.querySelectorAll("a") || [])
          .find(el => el.textContent === "К миру");
        worldLink?.click();
        if (worldLink) __setHash(worldLink.getAttribute("href")); // VM lacks native anchor defaults
        await __settle();
        globalThis.__result = {initial, taskLink, tasks, journalLink, journal, world: view()};
    """, responses={
        JOIN: _resp(200, receipt("returned")),
        TASKS: _tasks_resp(active=[{**TASK, "started_at": 1490}]),
        JOURNAL: _resp(200, EVENTS[:1]),
    }),
    scenario("reconnect", DRIVER + """
        await __settle();
        const initial = view();
        close()?.click();
        __wsOpen();
        const disconnected = __wsClose();
        await tick(2000);
        const reconnected = __wsOpen();
        await tick(8000);
        const one = view();
        await tick(10000);
        globalThis.__result = {initial, disconnected, reconnected, one, two: view()};
    """, responses={
        JOIN: _resp(200, receipt("returned")), HEARTBEAT: _resp(200, receipt("first")),
    }),
    scenario("authority", DRIVER + f"""
        await __settle();
        const initial = view();
        __setResponse("/presence/heartbeat", {{status: 409, body: {{detail: "presence_stale"}}}});
        await tick(10000);
        const lost = view();
        __setResponse("/presence/join", {json.dumps(_resp(200, receipt("empty", 8)))});
        await tick(10000);
        globalThis.__result = {{initial, lost, fresh: view()}};
    """, responses={
        JOIN: _resp(200, receipt("returned")),
        "/characters/1/wishes?authority_epoch=8": _resp(200, {"offers": []}),
    }),
    scenario("off", DRIVER + """
        await __settle();
        await tick(21000);
        globalThis.__result = view();
    """, flag=False, responses={JOIN: _resp(200, receipt("returned"))}),
]


@pytest.fixture(scope="module")
def return_results(tmp_path_factory):
    # Let Node deliver any unhandledRejection before each journey reports.
    marker = "const p = await runPhase(name, spec);"
    assert journey.HARNESS_JS.count(marker) == 1
    harness = journey.HARNESS_JS.replace('    search: "",', '    search: "?view3d=0",').replace(
        marker, marker + "\n  await new Promise(setImmediate);"
        "\n  p.unhandled = __unhandled.slice();",
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(journey, "HARNESS_JS", harness)
        patch.setattr(journey, "SCRATCH", str(tmp_path_factory.mktemp("return-vm")))
        return journey.run_scenarios(SCENARIOS)


def _view(results, name):
    assert unhandled(results, name) == []
    return facts(results, name)


def _join_body(view):
    [[method, path, body]] = requests(view, JOIN)
    assert [method, path] == ["POST", JOIN]
    assert set(body) == {"character_id", "client_instance_id", "return_summary"}
    assert body["character_id"] == journey.CHAR1["id"] and body["client_instance_id"]
    assert body["return_summary"] is True
    return body


@pytest.mark.parametrize("state", MESSAGES)
def test_acquiring_join_renders_summary_state(return_results, state):
    view = _view(return_results, state)
    _join_body(view)
    assert (view["count"], view["tag"], view["modal"]) == (1, "ASIDE", None)
    assert view["role"] not in ("dialog", "alertdialog")
    assert MESSAGES[state] in view["text"]
    assert ("Сейчас: Площадь" if state in ("first", "empty") else NOW) in view["text"]
    assert view["events"] == ([e["text"] for e in EVENTS[:5]] if state == "returned" else [])
    assert view["links"] == (LINKS if state in ("returned", "incomplete") else LINKS[:2])
    assert not any(word in view["text"].lower() for word in ("сервер", "выключен", "остановлен"))


@pytest.mark.parametrize("method", ("close", "escape"))
def test_dismissal_restores_focus_without_navigation_or_traffic(return_results, method):
    r = _view(return_results, method)
    assert r["waiting"]["count"] == 0 and r["released"]
    assert r["opened"]["count"] == 1 and r["focusStayed"]
    assert r["closed"]["count"] == 0 and r["restored"]
    assert r["closed"]["hash"] == r["opened"]["hash"] == "#/world"
    assert r["closed"]["traffic"] == r["opened"]["traffic"]


def test_links_only_navigate_without_task_mutation_or_event_replay(return_results):
    r = _view(return_results, "navigation")
    assert r["initial"]["count"] == 1 and r["initial"]["links"] == LINKS
    assert r["taskLink"] and r["journalLink"]
    assert r["tasks"]["hash"] == "#/tasks"
    assert r["tasks"]["status"] == "Активно"
    assert requests(r["tasks"], TASKS)[-1] == ["GET", TASKS, None]
    assert r["journal"]["hash"] == "#/events"
    assert requests(r["journal"], JOURNAL) == [["GET", JOURNAL, None]]
    for i, event in enumerate(EVENTS):
        assert r["initial"]["app"].count(event["text"]) == 0
        assert r["journal"]["app"].count(event["text"]) == (1 if i == 0 else 0)
        assert all(event["text"] not in r[stage]["toast"]
                   for stage in ("initial", "tasks", "journal", "world"))
    assert r["world"]["hash"] == "#/world" and r["world"]["count"] == 0
    assert [call[:2] for call in r["world"]["traffic"] if call[0] != "GET"] == [["POST", JOIN]]


def test_websocket_reconnect_and_heartbeat_do_not_represent_summary(return_results):
    r = _view(return_results, "reconnect")
    body = _join_body(r["two"])
    assert r["initial"]["count"] == 1 and r["disconnected"] and r["reconnected"]
    assert r["one"]["count"] == r["two"]["count"] == 0
    heartbeat = {k: v for k, v in body.items() if k != "return_summary"}
    assert requests(r["two"], HEARTBEAT) == [
        ["POST", HEARTBEAT, {**heartbeat, "authority_epoch": 7}],
    ] * 2
    assert not any("summary" in path for _, path, _ in r["two"]["traffic"])


def test_authority_loss_removes_summary_until_fresh_acquisition(return_results):
    r = _view(return_results, "authority")
    assert r["initial"]["count"] == 1 and r["initial"]["events"]
    assert r["lost"]["count"] == 0
    assert len(requests(r["lost"], HEARTBEAT)) == 1
    assert requests(r["fresh"], JOIN) == requests(r["initial"], JOIN) * 2
    assert r["fresh"]["count"] == 1 and MESSAGES["empty"] in r["fresh"]["text"]
    assert r["fresh"]["events"] == []


def test_flag_off_allows_summary_read_but_no_presence_or_other_writes(return_results):
    on = _view(return_results, "returned")
    off = _view(return_results, "off")
    assert on["count"] == 1 and off["count"] == 0
    assert requests(off, "/characters/1/return-summary") == [
        ["GET", "/characters/1/return-summary", None],
    ]
    assert not any(method != "GET" or "/wishes" in path
                   or path.startswith("/presence/") for method, path, _ in off["traffic"])
