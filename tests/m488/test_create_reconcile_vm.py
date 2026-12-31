"""#488 review r2 — create reconcile classification in the real app.js.

Ambiguous create outcomes (timeout / network / 5xx / already-owns) must
reconcile via the owner-only roster GET and NEVER auto-repeat the POST:
- 5xx after server commit -> hero found -> world, exactly one POST;
- roster 401 -> session-expired path (landing), distinct from the
  unavailable-retry branch (no retry affordance, no unavailable copy);
- roster unavailable -> explicit GET-only retry, confirm stays locked;
- confirmed empty -> explicit retry with the draft preserved.
"""

from __future__ import annotations

import json
from tempfile import TemporaryDirectory

import pytest

from tests.m307 import journey_harness
from tests.m307.journey_harness import CHAR1, USER, _journey_responses, _resp, facts, unhandled

CREATE = "/characters"
ROSTER = "/characters/by-user/1"
OWNER = "/characters/1"
NAME = "Возврат Герой"
NEW = {**CHAR1, "name": NAME}

DRIVER = """
    await __settle();
    const node = selector => document.querySelector(selector);
    const all = selector => document.querySelectorAll(selector);
    const page = () => node('#app')?.textContent ?? '';
    const button = label => all('button').find(el => el.textContent === label);
    const nameField = () => all('input')
      .find(el => el.getAttribute('placeholder') === 'Имя Фамилия');
    const confirm = () => button('Появиться на острове');
    const calls = (from = 0) => __net.log.slice(from).map(e => [
      (e.opts.method || 'GET').toUpperCase(), e.url,
      e.opts.body ? JSON.parse(e.opts.body) : null,
    ]);
    const writes = () => calls().filter(([m]) => m !== 'GET' && m !== 'HEAD');
    const posts = () => calls().filter(([m, u]) => m === 'POST' && u === '/characters').length;
    if (nameField()) {
      for (const select of all('select')) {
        if (!select.value) select.value = select.querySelector('option').value;
      }
    }
    async function type(el, value) {
      if (!el) throw Error('Missing input');
      if (!el.id) el.id = 'm488-input';
      __type(el.id, value);
      if (el.id === 'm488-input') el.id = '';
    }
    await type(nameField(), __NAME__);
"""


@pytest.fixture(autouse=True)
def isolate_harness_files(monkeypatch):
    with TemporaryDirectory(prefix="m488-vm-", dir="/tmp/opencode") as scratch:
        monkeypatch.setattr(journey_harness, "SCRATCH", scratch)
        yield


def _run(driver, *, responses=None, roster_after=None):
    switch = ""
    if roster_after is not None:
        switch = (f"__setResponse({json.dumps(ROSTER)}, "
                  f"{json.dumps(roster_after)});\n")
    result = journey_harness.run_scenarios([{
        "name": "journey",
        "initialHash": "#/create",
        "responses": {
            **_journey_responses(char=CHAR1),
            ROSTER: _resp(200, []),
            OWNER: _resp(200, NEW),
            **(responses or {}),
        },
        "driver": DRIVER.replace("__NAME__", json.dumps(NAME)) + switch + driver
        + "\n await __settle();",
    }])
    assert unhandled(result, "journey") == []
    return facts(result, "journey")


def _post():
    return {"name": NAME, "sex": "F", "age": 28, "outfit_mode": "auto"}


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_5xx_after_commit_reconciles_and_never_reposts(status):
    r = _run("""
        confirm().click();
        await __settle();
        const during = { text: page(), disabled: confirm()?.disabled ?? null };
        await __settle();
        await __settle();
        globalThis.__result = {
          during, hash: location.hash, mounted: !!node('.world-shell'),
          posts: posts(), writes: writes(),
          calls: calls().map(([m, u]) => m + ' ' + u),
          text: page(),
        };
    """, responses={
        CREATE: _resp(status, {"detail": "gateway failure"}),
    }, roster_after=_resp(200, [NEW]))
    assert r["hash"] == "#/world" and r["mounted"]
    assert r["posts"] == 1, "the create POST must never be repeated"
    assert r["writes"] == [["POST", CREATE, _post()]]
    assert f"GET {ROSTER}" in r["calls"]
    assert "Проверяем" not in r["during"]["text"] or r["during"]["disabled"] is True


def test_reconcile_roster_401_is_session_expired_not_unavailable():
    r = _run("""
        confirm().click();
        for (let i = 0; i < 10; i++) { await __settle(); }
        globalThis.__result = {
          hash: location.hash,
          landing: !!node('.landing-shell'),
          userId: __S.user,
          recheck: !!button('Проверить снова'),
          text: page(),
          posts: posts(),
        };
    """, responses={
        CREATE: _resp(504, {"detail": "gateway failure"}),
    }, roster_after=_resp(401, None))
    # 401 = dead session -> the global fail-closed deauth lands on the login
    # screen; it is NOT the unavailable-retry branch.
    assert r["userId"] is None
    assert r["landing"] and r["hash"] == "#/login"
    assert r["recheck"] is False
    assert "недоступен" not in r["text"]
    assert r["posts"] == 1


def test_reconcile_roster_unavailable_offers_get_only_retry_then_recovers():
    r = _run("""
        confirm().click();
        for (let i = 0; i < 8; i++) { await __settle(); }
        const unavailable = {
          text: page(),
          recheck: !!button('Проверить снова'),
          disabled: confirm().disabled,
          posts: posts(),
          writes: writes(),
          hash: location.hash,
        };
        __setResponse('__ROSTER_PATH__', 'ROSSTER_OK');
        __setResponse('__OWNER_PATH__', { status: 200, body: 'OWNER_OK' });
        button('Проверить снова').click();
        for (let i = 0; i < 8; i++) { await __settle(); }
        globalThis.__result = {
          unavailable, hash: location.hash, mounted: !!node('.world-shell'),
          posts: posts(), writes: writes(),
        };
    """.replace("'ROSSTER_OK'", json.dumps(_resp(200, [NEW])))
         .replace("'OWNER_OK'", json.dumps(NEW))
         .replace("__ROSTER_PATH__", ROSTER).replace("__OWNER_PATH__", OWNER),
        responses={
            CREATE: _resp(504, {"detail": "gateway failure"}),
        }, roster_after=_resp(503, {"detail": "unavailable"}))
    unavailable = r["unavailable"]
    assert "Список героев сейчас недоступен" in unavailable["text"]
    assert unavailable["recheck"] is True
    assert unavailable["disabled"] is True  # confirm stays locked
    assert unavailable["posts"] == 1
    assert unavailable["hash"] == "#/create"
    # GET-only retry found the hero -> the existing completion path.
    assert r["hash"] == "#/world" and r["mounted"]
    assert r["posts"] == 1
    assert [w[0] for w in r["writes"]] == ["POST"]


def test_reconcile_confirmed_empty_keeps_draft_and_explicit_retry():
    r = _run("""
        confirm().click();
        for (let i = 0; i < 8; i++) { await __settle(); }
        globalThis.__result = {
          text: page(),
          disabled: confirm().disabled,
          name: nameField()?.value ?? null,
          posts: posts(), writes: writes(), hash: location.hash,
        };
    """, responses={
        CREATE: _resp(504, {"detail": "gateway failure"}),
    })
    assert "Герой не создан" in r["text"]
    assert "Черновик сохранён" in r["text"]
    assert r["disabled"] is False  # explicit retry re-arms the form
    assert r["name"] == NAME
    assert r["posts"] == 1
    assert r["hash"] == "#/create"
    assert [w[0] for w in r["writes"]] == ["POST"]


def test_already_owns_409_reconciles_into_existing_hero():
    r = _run("""
        confirm().click();
        for (let i = 0; i < 8; i++) { await __settle(); }
        globalThis.__result = {
          hash: location.hash, mounted: !!node('.world-shell'),
          posts: posts(), writes: writes(),
        };
    """, responses={
        CREATE: _resp(409, {"detail": "user already owns a living character"}),
    }, roster_after=_resp(200, [NEW]))
    assert r["hash"] == "#/world" and r["mounted"]
    assert r["posts"] == 1
    assert [w[0] for w in r["writes"]] == ["POST"]


def test_busy_name_409_stays_a_direct_refusal_not_reconcile():
    r = _run("""
        confirm().click();
        for (let i = 0; i < 8; i++) { await __settle(); }
        globalThis.__result = {
          text: page(), hash: location.hash,
          posts: posts(), writes: writes(),
        };
    """, responses={
        CREATE: _resp(409, {"detail": "name already taken in this world"}),
    })
    assert "Это имя уже занято на острове" in r["text"]
    assert "Проверяем" not in r["text"]
    assert r["hash"] == "#/create"
    assert r["posts"] == 1
    assert USER["id"] == 1
