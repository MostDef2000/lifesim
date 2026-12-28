"""Chromium journeys for the production common-time client."""

import json
from uuid import UUID

import pytest
from tests.m307.journey_harness import CHAR1, USER, WORLD, _base
from tests.m441 import test_thoughts_browser as browser
from tests.m481.test_common_time import _event, _ready_clock, api, arbiter_env

from app.db.models import CharacterTask, CommandReceipt

__all__ = ["api", "arbiter_env"]

SUMMARY = "/characters/1/return-summary"
CHECKPOINT = "/characters/1/return-checkpoint"
SCENE = "/scene/act"
PANEL = "document.getElementById('return-summary')"
EVENT = {"id": 9, "game_timestamp": 1480, "text": "В журнале: зажгли фонарь."}
ACTIVE = {"id": 10, "task_type": "WORK", "status": "active"}
PLANNED = {"id": 11, "task_type": "MOVE", "status": "planned"}
COMPLETED = {"id": 12, "task_type": "SLEEP", "status": "completed"}


@pytest.fixture
def open_page(monkeypatch, request):
    template = browser.PAGE_HTML
    template = template.replace(
        "window.__api = __API_DATA__;",
        """window.__api = {...__API_DATA__, ...window.__m481Overrides};
window.__wire = [];
window.__checkpoint = null;""",
    ).replace(
        "  const reply = window.__api[key]",
        """  window.__wire.push({key, body: init?.body ? JSON.parse(init.body) : null,
    token: new Headers(init?.headers).get("Idempotency-Key"),
    type: new Headers(init?.headers).get("Content-Type"),
    panel: document.getElementById("return-summary")?.textContent || null,
    cache: init?.cache || null});
  const reply = window.__api[key]""",
    ).replace(
        "  return new Response(JSON.stringify(reply.body), {",
        """  if (reply.abort) throw new DOMException("Response dropped", "AbortError");
  if (url.pathname.endsWith("/return-checkpoint")) window.__checkpoint = reply.body.event_id;
  return new Response(JSON.stringify(reply.body), {""",
    )
    assert "window.__wire.push" in template and "if (reply.abort)" in template
    monkeypatch.setattr(browser, "PAGE_HTML", template)
    monkeypatch.setattr(
        browser, "ENTRY_SUFFIX",
        b"\nexport { commonTimeFlight, doAction, navEpoch, S, presenceClient, "
        b"commandMemory, resetGameUiContext, returnRuntime };\n",
    )
    return request.getfixturevalue("thoughts_page")


thoughts_page = browser.open_page


def _entry(expression):
    return (
        "(async () => { const entry = await import('/static/app.js');"
        f" return ({expression}); }})()"
    )


def _summary(state, *, through=12, cursor=None, more=False, events=(), completed=()):
    return browser._reply({
        "state": state, "boundary": "acknowledged_snapshot",
        "through": through, "next": through if cursor is None else cursor, "has_more": more,
        "game_timestamp": 1500, "hero": {"alive": True, "location": {"id": 1, "name": "Площадь"}},
        "tasks": {"active": [ACTIVE], "planned": [PLANNED], "completed": list(completed)},
        "events": list(events),
    })


def _wire(page, key):
    return [row for row in page.js("window.__wire") if row["key"] == key]


def _no_presence(page):
    assert not browser._calls(page, "/presence/")


def _idle(page):
    page.wait_js(_entry("entry.commonTimeFlight === null"), await_promise=True)
    assert page.errors_since() == []


def _trigger(page):
    page.js("""{
      document.dispatchEvent(new Event('visibilitychange'));
      window.dispatchEvent(new Event('online'));
      window.dispatchEvent(new Event('online'));
    }""")


def _inspect_pending(page):
    return page.js("""Object.keys(localStorage)
      .filter(id => id.startsWith('vl1.command.v1:'))
      .map(id => JSON.parse(localStorage.getItem(id)))""")


def test_lost_response_after_backend_commit_recovers_on_reload(open_page, api):
    env, client = api
    _ready_clock(env)
    char = {**CHAR1, "id": env.character_id}
    user = {**USER, "id": env.owner_id}
    world = {**WORLD, "id": env.world_id, "presence_authority_enabled": False}
    prefix = f"/characters/{env.character_id}"
    summary, checkpoint = f"{prefix}/return-summary", f"{prefix}/return-checkpoint"
    first = client.get(summary).json()
    assert client.post(checkpoint, json={"event_id": first["through"]}).status_code == 200
    with env.factory.begin() as session:
        _event(session, env)
    page, _ = open_page(1440, 900, flag=False, overrides={
        **{f"GET {p}": r for p, r in _base(user=user, char=char, world=world).items()},
        f"GET /visual/characters/{env.character_id}/portrait": browser._reply({}, 404),
        f"GET {summary}": browser._reply(first, hold=True),
        "POST /actions": {**browser._reply({}, hold=True), "abort": True},
    })
    page.js(_entry("void entry.doAction('SLEEP')"), await_promise=True)
    page.wait_js("!!window.__held['POST /actions']")
    [send] = _wire(page, "POST /actions")
    key = send["token"]
    assert UUID(key).version == 4 and send["type"] == "application/json"
    assert send["body"] == {"character_id": env.character_id, "action_type": "SLEEP", "params": {}}
    [row] = _inspect_pending(page)
    assert row == {
        "key": key, "world_id": env.world_id, "owner_id": env.owner_id,
        "character_id": env.character_id, "command_kind": "action", "request_start_cursor": 0,
        "created_at": row["created_at"], "state": "sent",
    }

    # Bridge the held browser request into the real authenticated API. The
    # transaction commits before the browser gets an AbortError, not the result.
    committed = client.post("/actions", json=send["body"], headers={"Idempotency-Key": key})
    assert committed.status_code < 300, committed.text
    page.js("window.__held['POST /actions']()")
    page.wait_js(
        "document.getElementById('command-recovery')?.textContent.includes('не отправлена')",
    )
    assert _inspect_pending(page)[0]["state"] == "uncertain"
    _no_presence(page)

    receipt_path = f"{prefix}/commands/{key}"
    recovered = client.get(receipt_path)
    assert (recovered.status_code, recovered.headers["Cache-Control"]) == (200, "no-store")
    assert recovered.json()["result"] == committed.json()
    assert recovered.json()["event_cursor"] > 0
    snapshot = client.get(summary).json()
    overrides = {
        f"GET {receipt_path}": browser._reply(recovered.json()),
        f"GET {summary}": browser._reply(snapshot),
        f"POST {checkpoint}": browser._reply({
            "event_id": snapshot["through"], "game_timestamp": snapshot["game_timestamp"],
        }),
    }
    page.call("Page.enable")
    page.call("Page.addScriptToEvaluateOnNewDocument", {
        "source": f"window.__m481Overrides = {json.dumps(overrides)};",
    })
    page.call("Page.reload", {"ignoreCache": True})
    try:
        page.wait_js(f"window.__checkpoint === {snapshot['through']}", timeout=5)
    except AssertionError as error:
        details = page.js(_entry(f"""{{
          override: window.__m481Overrides?.['GET {summary}'],
          fixture: window.__api?.['GET {summary}'],
          held: Object.keys(window.__held),
          flight: entry.commonTimeFlight?.nav, current: entry.navEpoch,
          summary: entry.returnRuntime.summary,
        }}"""), await_promise=True)
        raise AssertionError((details, page.errors_since())) from error
    _idle(page)
    [lookup] = _wire(page, f"GET {receipt_path}")
    assert lookup["cache"] == "no-store"
    assert not _wire(page, "POST /actions")
    assert not _inspect_pending(page)
    assert page.js(_entry("entry.S.cursor"), await_promise=True) == 0
    _no_presence(page)
    with env.factory() as session:
        assert session.query(CommandReceipt).filter_by(idempotency_key=key).count() == 1
        assert session.query(CharacterTask).filter_by(character_id=env.character_id).count() == 1


def test_foreground_online_single_flight_and_pinned_pagination(open_page):
    page, _ = open_page(1440, 900, flag=False, overrides={
        f"GET {SUMMARY}": _summary("first", through=8),
        f"POST {CHECKPOINT}": browser._reply({"event_id": 8, "game_timestamp": 1500}),
    })
    _idle(page)
    base = len(browser._calls(page))
    first = _summary("incomplete", cursor=8, more=True)
    first["hold"] = True
    continuation = f"{SUMMARY}?since=8&through=12"
    browser._set_reply(page, f"GET {SUMMARY}", first)
    browser._set_reply(page, f"GET {continuation}",
                       _summary("returned", events=[EVENT], completed=[COMPLETED]))
    browser._set_reply(page, f"POST {CHECKPOINT}", browser._reply({"event_id": 12}))
    _trigger(page)
    page.wait_js(f"!!window.__held['GET {SUMMARY}']")
    _trigger(page)
    page.js(f"window.__held['GET {SUMMARY}']()")
    _idle(page)
    summary_traffic = [row for row in browser._calls(page)[base:]
                       if row[1].startswith("/characters/1/return-")]
    assert summary_traffic == [
        ["GET", SUMMARY, None], ["GET", continuation, None],
        ["POST", CHECKPOINT, {"event_id": 12}],
    ]
    assert [row for row in browser._calls(page)[base:] if row[0] != "GET"] == summary_traffic[-1:]
    assert EVENT["text"] in page.js(f"{PANEL}.textContent")
    assert "Завершённые задачи" in page.js(f"{PANEL}.textContent")
    _no_presence(page)


@pytest.mark.parametrize(("state", "copy"), [
    ("first", "первый вход"),
    ("empty", "ничего значимого не произошло"),
    ("returned", "произошли события"),
    ("incomplete", "Часть истории отсутствует"),
])
def test_panel_state_and_checkpoint_after_render(open_page, state, copy):
    returned = state == "returned"
    page, _ = open_page(390, 844, flag=False, overrides={
        f"GET {SUMMARY}": _summary(
            state, cursor=5 if state == "incomplete" else None,
            events=[EVENT] if returned else [], completed=[COMPLETED] if returned else [],
        ),
        f"POST {CHECKPOINT}": browser._reply({"event_id": 12, "game_timestamp": 1500}),
    })
    _idle(page)
    text = page.js(f"{PANEL}.textContent")
    assert copy in text and "Сейчас: Площадь · работа · активна · перемещение" in text
    assert (EVENT["text"] in text) == returned
    assert ("сон · выполнена" in text) == returned
    writes = _wire(page, f"POST {CHECKPOINT}")
    if state == "incomplete":
        assert writes == [] and page.js("window.__checkpoint") is None
    else:
        [write] = writes
        assert write["body"] == {"event_id": 12}
        assert write["panel"] == text and page.js("window.__checkpoint") == 12
    _no_presence(page)


def test_failed_render_leaves_checkpoint_unchanged(open_page):
    page, _ = open_page(1440, 900, flag=False, overrides={
        f"GET {SUMMARY}": _summary("first", through=8),
        f"POST {CHECKPOINT}": browser._reply({"event_id": 8}),
    })
    page.wait_js("window.__checkpoint === 8")
    _idle(page)
    browser._set_reply(page, f"GET {SUMMARY}", _summary("returned", events=[EVENT]))
    page.js("""{
      const append = document.body.append;
      document.body.append = function(...nodes) {
        if (nodes.some(n => n.id === 'return-summary')) {
          window.__renderFailed = true;
          throw new Error('injected panel render failure');
        }
        return append.apply(this, nodes);
      };
    }""")
    _trigger(page)
    page.wait_js("window.__renderFailed === true")
    _idle(page)
    assert not page.js(f"!!{PANEL}") and page.js("window.__checkpoint") == 8
    assert [row["body"] for row in _wire(page, f"POST {CHECKPOINT}")] == [{"event_id": 8}]
    _no_presence(page)


@pytest.mark.parametrize("route", ["events", "tasks"])
def test_off_panel_links_dismiss_and_restore_focus_before_navigation(open_page, route):
    page, _ = open_page(390, 844, flag=False, overrides={
        f"GET {SUMMARY}": {**_summary("incomplete", cursor=5), "hold": True},
    })
    page.wait_js(f"!!window.__held['GET {SUMMARY}']")
    origin = "document.querySelector('.world-pill a')"
    page.js(f"{origin}.focus()")
    page.js(f"window.__held['GET {SUMMARY}']()")
    _idle(page)
    assert page.js(f"""(() => {{
      {PANEL}.querySelector('a[href="#/{route}"]').click();
      return !{PANEL} && document.activeElement === {origin};
    }})()""")
    page.wait_js(f"location.hash === '#/{route}'")


def test_off_panel_omits_task_link_for_dead_hero(open_page):
    reply = _summary("incomplete", cursor=5)
    reply["body"]["hero"]["alive"] = False
    page, _ = open_page(390, 844, flag=False, overrides={f"GET {SUMMARY}": reply})
    _idle(page)
    assert "Персонаж погиб" in page.js(f"{PANEL}.textContent")
    assert not page.js(f"""!!{PANEL}.querySelector('a[href="#/tasks"]')""")


def test_double_click_and_missing_receipt_do_not_send_again(open_page):
    page, _ = open_page(1440, 900, flag=False, route="location/1", overrides={
        f"GET {SUMMARY}": _summary("incomplete", cursor=5),
        f"POST {SCENE}": {**browser._reply({}, hold=True), "abort": True},
    })
    _idle(page)
    page.js("""{
      document.getElementById('scene-act-input').value = 'Осмотреть причал';
      const go = document.getElementById('scene-act-go');
      go.click();
      go.dispatchEvent(new MouseEvent('click'));
    }""")
    page.wait_js(f"!!window.__held['POST {SCENE}']")
    [write] = _wire(page, f"POST {SCENE}")
    assert UUID(write["token"]).version == 4
    assert write["type"] == "application/json" and write["body"] == {"text": "Осмотреть причал"}
    path = f"/characters/1/commands/{write['token']}"
    browser._set_reply(page, f"GET {path}", browser._reply({"detail": "COMMAND_NOT_FOUND"}, 404))
    page.js(f"window.__held['POST {SCENE}']()")
    page.wait_js("document.getElementById('scene-act-go').disabled === false")
    _trigger(page)
    _idle(page)
    assert len(_wire(page, f"GET {path}")) == 1
    assert _inspect_pending(page)[0]["state"] == "unresolved"
    page.js("document.getElementById('scene-act-go').click()")
    page.wait_js(f"window.__wire.filter(r => r.key === 'GET {path}').length === 2")
    _idle(page)
    assert _wire(page, f"POST {SCENE}") == [write]
    assert "Повторно она не отправлена" in page.js(
        "document.getElementById('command-recovery').textContent",
    )
    _no_presence(page)


def test_fenced_scene_key_is_opaque_and_does_not_send_a_header(open_page):
    page, _ = open_page(1440, 900, flag=True, overrides={
        f"POST {SCENE}": browser._reply({"ok": True}, hold=True),
    })
    page.wait_js(
        _entry("entry.presenceClient.joined && !!document.querySelector('#thoughts-bubble')"),
        await_promise=True,
    )
    browser._press(page, "Своя команда")
    page.call("Input.insertText", {"text": "Свой текст команды"})
    browser._press(page, "Отправить")
    page.wait_js(f"!!window.__held['POST {SCENE}']")
    [write] = _wire(page, f"POST {SCENE}")
    assert write["token"] is None
    assert write["body"]["expected_epoch"] == 7
    key = write["body"]["idempotency_key"]
    assert key.startswith("scene-act-1-7-")
    assert UUID(key.removeprefix("scene-act-1-7-")).version == 4
    [row] = _inspect_pending(page)
    assert row["key"] == key and "Свой текст команды" not in json.dumps(row, ensure_ascii=False)
    page.js(f"window.__held['POST {SCENE}']()")
    page.wait_js("document.querySelector('#thoughts-bubble').textContent.includes('отправлена')")
    _idle(page)
    assert not browser._calls(page, SUMMARY) and not browser._calls(page, CHECKPOINT)


@pytest.mark.parametrize("reset_session", [False, True], ids=["same-session", "session-reset"])
def test_storage_denied_keeps_recovery_in_the_owning_session(open_page, reset_session):
    page, _ = open_page(1440, 900, flag=False, route="location/1", overrides={
        f"GET {SUMMARY}": _summary("incomplete", cursor=5),
        f"POST {SCENE}": {**browser._reply({}, hold=True), "abort": True},
    })
    _idle(page)
    page.js("""{
      const set = Storage.prototype.setItem;
      Storage.prototype.setItem = function(id, value) {
        if (id.startsWith('vl1.command.v1:')) throw new DOMException('Denied', 'SecurityError');
        return set.call(this, id, value);
      };
      document.getElementById('scene-act-input').value = 'Осмотреть причал';
      document.getElementById('scene-act-go').click();
    }""")
    [write] = _wire(page, f"POST {SCENE}")
    assert "только в этой вкладке" in page.js(
        "document.getElementById('command-recovery').textContent",
    )
    assert _inspect_pending(page) == []
    path = f"/characters/1/commands/{write['token']}"
    browser._set_reply(page, f"GET {path}", browser._reply({
        "state": "committed", "http_status": 200, "result": {"ok": True},
    }))
    if reset_session:
        assert page.js(_entry("entry.commandMemory.size"), await_promise=True) == 1
        page.js(_entry("entry.resetGameUiContext()"), await_promise=True)
        assert page.js(_entry("entry.commandMemory.size"), await_promise=True) == 0
    page.js(f"window.__held['POST {SCENE}']()")
    page.wait_js("!document.getElementById('scene-act-go').disabled")
    if reset_session:
        # A late response from the previous session must not restore its row.
        assert page.js(_entry("entry.commandMemory.size"), await_promise=True) == 0
    _trigger(page)
    _idle(page)
    assert len(_wire(page, f"GET {path}")) == (0 if reset_session else 1)
    assert _wire(page, f"POST {SCENE}") == [write]
