"""#441 thoughts journeys: real app boot, DOM clicks, and controlled fetch replies."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from tests.m307 import journey_harness as journey
from tests.m307.journey_harness import WORLD, _journey_responses, _resp, facts, unhandled

WISHES = "/characters/1/wishes"
LOAD = f"{WISHES}?authority_epoch=7"
ACCEPT = f"{WISHES}/51/accept"
DEFER = f"{WISHES}/51/defer"
JOIN = "/presence/join"
HEARTBEAT = "/presence/heartbeat"
SCENE = "/scene/act"
DETAIL = "/actions/44101"
OFFER = {
    "wish_id": 51, "status": "proposed", "source_text": "Принести воду",
    "reason": "Хочется пить", "context_revision": 23, "valid_until_game": 1700,
    "available": True, "unavailable_reason": None,
}
ACCEPTED = _resp(200, {"wish_id": 51, "status": "accepted", "task_id": 44101})
ACCEPT_COPY = {
    "accepted": "ждём выполнения",
    "expired": "Мысль устарела",
    "unavailable": "Сейчас недоступно",
}

DRIVER = r"""
const id = (name) => document.getElementById(name);
const bubble = () => id("thoughts-bubble");
function button(label) {
  return Array.from(bubble()?.querySelectorAll("button") || [])
    .find((el) => el.textContent === label);
}
function click(label) {
  const el = button(label);
  if (!el || el.disabled) return false;
  el.click();
  return true;
}
function snapshot() {
  const b = bubble(), marker = id("player-marker"), input = id("thoughts-command-input");
  return {
    count: document.querySelectorAll("#thoughts-bubble").length,
    text: b?.textContent ?? null,
    marker: !!marker,
    anchored: !!(marker && b && marker.contains(b)),
    hud: !!(b && b.classList.contains("thoughts-bubble--hud")),
    offer: b?.querySelector(".thoughts-text")?.textContent ?? null,
    acceptDisabled: button("Согласиться")?.disabled ?? null,
    deferDisabled: button("Не сейчас")?.disabled ?? null,
    presence: id("presence-status")?.textContent ?? null,
    localInput: !!(input && b && b.contains(input)),
    placeDraft: id("scene-act-input")?.value ?? null,
    traffic: __net.log.map(({url, opts}) => [
      opts.method || "GET", url, opts.body ? JSON.parse(opts.body) : null,
    ]),
  };
}
async function tick(ms) {
  __advance(ms);
  await __settle();
}
"""


def offers(*items, now=WORLD["game_timestamp"]):
    return _resp(200, {"offers": items, "game_timestamp": now})


def scenario(name, driver, *, flag=True, route="#/world", responses=None):
    return {
        "name": name,
        "initialHash": route,
        "driver": DRIVER + driver,
        "responses": {
            **_journey_responses(),
            "/world": _resp(200, {**WORLD, "presence_authority_enabled": flag}),
            JOIN: _resp(200, {"authority_epoch": 7, "state": "PRESENT"}),
            HEARTBEAT: _resp(200, {"authority_epoch": 7, "state": "PRESENT"}),
            LOAD: offers(OFFER),
            **(responses or {}),
        },
    }


SCENARIOS = [
    scenario("off", """
        await __settle();
        const idle = snapshot();
        const typed = __type("scene-act-input", "Поговорить с Фаром");
        const sent = __clickButton("Сделать");
        await __settle();
        globalThis.__result = {idle, typed, sent, final: snapshot()};
    """, flag=False, route="#/location/1"),
    scenario("join", f"""
        await __settle();
        const waiting = snapshot();
        const joined = __release({json.dumps(JOIN)});
        await __settle();
        const first = snapshot();
        click("Другая мысль");
        const second = snapshot();
        click("Другая мысль");
        const third = snapshot();
        click("Другая мысль");
        const capped = snapshot();
        globalThis.__result = {{waiting, joined, first, second, third, capped}};
    """, responses={
        JOIN: _resp(200, {"authority_epoch": 7, "state": "PRESENT"}, __hold=True),
        LOAD: offers(
            OFFER,
            {**OFFER, "wish_id": 52, "source_text": "Поработать", "available": False,
             "unavailable_reason": "busy"},
            {**OFFER, "wish_id": 53, "source_text": "Осмотреться"},
            {**OFFER, "wish_id": 54, "source_text": "Лишняя мысль"},
        ),
    }),
    *(scenario(status, f"""
        await __settle();
        const sent = click("Согласиться");
        const pending = snapshot();
        const repeated = click("Согласиться");
        const released = __release({json.dumps(ACCEPT)});
        await __settle();
        const settled = snapshot();
        const hidden = click("Скрыть");
        const afterHide = snapshot();
        await tick(20000);
        globalThis.__result = {{
          sent, pending, repeated, released, settled, hidden, afterHide, final: snapshot()
        }};
    """, responses={
        ACCEPT: {**receipt, "__hold": True},
        DETAIL: _resp(200, {"id": 44101, "status": "planned"}, __hold=True),
    }) for status, receipt in [
        ("accepted", ACCEPTED),
        ("expired", _resp(200, {"wish_id": 51, "status": "expired", "task_id": None})),
        ("unavailable", _resp(200, {"wish_id": 51, "status": "unavailable", "task_id": None})),
    ]),
    scenario("defer", f"""
        await __settle();
        const sent = click("Не сейчас");
        await __settle();
        const deferred = snapshot();
        const repeated = click("Не сейчас");
        await tick(20000);
        const quiet = snapshot();
        __setResponse("/world", {{status: 200, body: {{
          game_timestamp: 1520, day: 2, presence_authority_enabled: true
        }}}});
        __setResponse({json.dumps(LOAD)}, {json.dumps(offers(OFFER, now=1520))});
        await __call("pollEvents");
        await __settle();
        const reoffered = snapshot();
        const sentAgain = click("Не сейчас");
        await __settle();
        globalThis.__result = {{sent, deferred, repeated, quiet, reoffered,
                               sentAgain, final: snapshot()}};
    """, responses={
        DEFER: _resp(200, {"wish_id": 51, "status": "deferred", "task_id": None}),
    }),
    scenario("command", """
        await __settle();
        await tick(10000);
        const placeTyped = __type("scene-act-input", "Черновик места");
        const opened = click("Своя команда");
        const typed = __type("thoughts-command-input", "Поговорить с Иван");
        const sent = click("Отправить");
        await __settle();
        const ambiguous = snapshot();
        const options = ["Иван Кузнец", "Иван Рыбак"].map((label) => !!button(label));
        await tick(10000);
        const waiting = snapshot();
        __setResponse("/scene/act", {status: 200, body: {ok: true}});
        const chosen = click("Иван Рыбак");
        await __settle();
        globalThis.__result = {placeTyped, opened, typed, sent, ambiguous,
                              options, waiting, chosen, final: snapshot()};
    """, route="#/location/1", responses={
        SCENE: _resp(200, {
            "ok": False, "reason": "ambiguous", "detail": "Уточните, с кем поговорить",
            "options": ["Иван Кузнец", "Иван Рыбак"],
        }),
    }),
    scenario("reconnect", """
        await __settle();
        const before = snapshot();
        __wsOpen();
        const closed = __wsClose();
        await tick(2000);
        const reopened = __wsOpen();
        __setResponse("/presence/heartbeat", {__networkFail: true});
        await tick(8000);
        const lost = snapshot();
        __setResponse("/presence/heartbeat", {status: 200, body: {authority_epoch: 7}});
        await tick(10000);
        const recovered = snapshot();
        globalThis.__result = {before, closed, reopened, lost, recovered};
    """),
    scenario("authority", f"""
        await __settle();
        const sent = click("Согласиться");
        const pending = snapshot();
        __setResponse({json.dumps(HEARTBEAT)}, {{status: 409, body: {{detail: "presence_stale"}}}});
        await tick(10000);
        const lost = snapshot();
        __setResponse({json.dumps(JOIN)}, {{status: 200, body: {{authority_epoch: 8}}}});
        await tick(10000);
        const fresh = snapshot();
        const released = __release({json.dumps(ACCEPT)});
        await __settle();
        globalThis.__result = {{sent, pending, lost, fresh, released, final: snapshot()}};
    """, responses={
        ACCEPT: {**ACCEPTED, "__hold": True},
        f"{WISHES}?authority_epoch=8": offers({**OFFER, "source_text": "Новая мысль"}),
    }),
    scenario("logout", f"""
        await __settle();
        const waiting = snapshot();
        __setHash("#/profile");
        await __settle();
        __setResponse("/auth/me", {{status: 401, body: {{detail: "unauthenticated"}}}});
        const logout = __clickButton("Выйти");
        await __settle();
        const released = __release({json.dumps(LOAD)});
        await __settle();
        await tick(30000);
        globalThis.__result = {{waiting, logout, released, final: snapshot()}};
    """, responses={LOAD: {**offers(OFFER), "__hold": True}}),
]


@pytest.fixture(scope="module")
def results():
    # Give Node an event-loop turn to deliver unhandledRejection before the
    # shared harness snapshots it and moves to the next VM.
    original = "const p = await runPhase(name, spec);"
    assert journey.HARNESS_JS.count(original) == 1
    draining = journey.HARNESS_JS.replace('    search: "",', '    search: "?view3d=0",').replace(
        original,
        original + "\n  await new Promise(setImmediate);\n  p.unhandled = __unhandled.slice();",
    )
    scratch_root = Path(journey.SCRATCH).parent
    scratch_root.mkdir(parents=True, exist_ok=True)
    with (
        TemporaryDirectory(prefix="m441-", dir=scratch_root) as scratch,
        pytest.MonkeyPatch.context() as patch,
    ):
        patch.setattr(journey, "HARNESS_JS", draining)
        patch.setattr(journey, "SCRATCH", scratch)
        return journey.run_scenarios(SCENARIOS)


def result(results, name):
    data = facts(results, name)
    assert unhandled(results, name) == []
    return data


def requests(snapshot, path):
    return [row for row in snapshot["traffic"] if row[1].startswith(path)]


def mutations(snapshot):
    return [row for row in snapshot["traffic"] if row[0] == "POST"
            and not row[1].startswith("/presence/")]


def test_flag_off_legacy_and_flag_on_join_offers(results):
    off = result(results, "off")
    assert off["idle"]["count"] == off["final"]["count"] == 0
    assert not requests(off["idle"], SCENE)
    assert not requests(off["final"], WISHES)
    assert not requests(off["final"], "/presence/")
    assert off["typed"] and off["sent"]
    legacy = [["POST", SCENE, {"text": "Поговорить с Фаром"}]]
    assert requests(off["final"], SCENE) == mutations(off["final"]) == legacy

    r = result(results, "join")
    assert len(requests(r["waiting"], JOIN)) == 1
    assert requests(r["waiting"], WISHES) == [] and r["waiting"]["count"] == 0
    assert r["joined"]
    for i, stage in enumerate(("first", "second", "third", "capped")):
        snap = r[stage]
        assert requests(snap, WISHES) == [["GET", LOAD, None]]
        assert snap["count"] == 1 and snap["marker"] and snap["hud"]
        assert "Лишняя мысль" not in snap["text"]
        if i < 3:
            assert f"{i + 1} из 3" in snap["text"]
    assert r["first"]["offer"] == OFFER["source_text"]
    assert "Хочется пить" in r["first"]["text"]
    assert r["first"]["acceptDisabled"] is False
    assert r["second"]["offer"] == "Поработать"
    assert r["second"]["acceptDisabled"] is True
    assert r["second"]["deferDisabled"] in (None, True)
    assert "герой занят другим делом" in r["second"]["text"]
    assert r["third"]["offer"] == "Осмотреться"
    assert mutations(r["capped"]) == []


@pytest.mark.parametrize("status", ACCEPT_COPY)
def test_accept_receipt_is_not_completion_or_retry(results, status):
    r = result(results, status)
    assert r["sent"] and r["released"] and not r["repeated"]
    assert r["pending"]["acceptDisabled"] and "жду ответа" in r["pending"]["text"]
    [[method, url, body]] = mutations(r["final"])
    assert (method, url) == ("POST", ACCEPT)
    assert body == {
        "authority_epoch": 7, "context_revision": 23, "idempotency_key": body["idempotency_key"],
    }
    assert isinstance(body["idempotency_key"], str) and body["idempotency_key"]
    assert ACCEPT_COPY[status] in r["settled"]["text"]
    assert "выполнена" not in r["settled"]["text"].lower()
    assert r["settled"]["acceptDisabled"] is (None if status == "accepted" else True)
    assert requests(r["final"], DETAIL) == (
        [["GET", DETAIL, None]] if status == "accepted" else []
    )
    assert r["hidden"] and r["afterHide"]["count"] == 0


def test_defer_uses_same_key_on_reoffer_without_auto_retry_or_cooldown(results):
    r = result(results, "defer")
    assert r["sent"] and not r["repeated"]
    assert "Отложено" in r["deferred"]["text"]
    assert "паузу не продлевает" in r["deferred"]["text"]
    [[method, url, body]] = mutations(r["quiet"])
    assert (method, url) == ("POST", DEFER)
    assert body == {"authority_epoch": 7, "idempotency_key": body["idempotency_key"]}
    assert isinstance(body["idempotency_key"], str) and body["idempotency_key"]
    assert requests(r["quiet"], WISHES).count(["GET", LOAD, None]) == 1
    assert requests(r["reoffered"], WISHES).count(["GET", LOAD, None]) == 2
    assert mutations(r["reoffered"]) == [["POST", DEFER, body]]
    assert r["reoffered"]["deferDisabled"] is False and r["sentAgain"]
    assert mutations(r["final"]) == [["POST", DEFER, body]] * 2


def test_command_ambiguity_waits_for_grounded_choice_in_hud(results):
    r = result(results, "command")
    assert all(r[key] for key in ("placeTyped", "opened", "typed", "sent", "chosen"))
    assert r["ambiguous"]["count"] == 1 and not r["ambiguous"]["marker"]
    assert r["ambiguous"]["hud"] and r["ambiguous"]["localInput"]
    assert "Уточните, с кем поговорить" in r["ambiguous"]["text"]
    assert r["options"] == [True, True]
    [[method, url, body]] = mutations(r["waiting"])
    assert (method, url) == ("POST", SCENE)
    assert body == {"text": "Поговорить с Иван", "expected_epoch": 7,
                    "idempotency_key": body["idempotency_key"]}
    assert isinstance(body["idempotency_key"], str) and body["idempotency_key"]
    assert mutations(r["ambiguous"]) == mutations(r["waiting"])
    assert requests(r["final"], SCENE) == mutations(r["final"]) == [
        ["POST", SCENE, body], ["POST", SCENE, {**body, "text": "Поговорить с Иван Рыбак"}],
    ]
    assert "Команда отправлена" in r["final"]["text"]
    assert r["final"]["placeDraft"] == "Черновик места"


def test_reconnect_and_heartbeat_do_not_reload_or_request_summary(results):
    r = result(results, "reconnect")
    assert r["closed"] and r["reopened"]
    assert r["lost"]["presence"] == "Присутствие: нет связи"
    assert r["recovered"]["presence"] == "Присутствие: в мире"
    [[method, url, body]] = requests(r["recovered"], JOIN)
    assert (method, url) == ("POST", JOIN)
    # #441 PR5: only the acquiring join opts into the return summary.
    assert set(body) == {"character_id", "client_instance_id", "return_summary"}
    assert body["return_summary"] is True
    heartbeat_body = {key: body[key] for key in ("character_id", "client_instance_id")}
    heartbeats = requests(r["recovered"], HEARTBEAT)
    assert len(heartbeats) == 2
    assert all(row == ["POST", HEARTBEAT, {**heartbeat_body, "authority_epoch": 7}]
               for row in heartbeats)
    assert requests(r["recovered"], WISHES) == [["GET", LOAD, None]]
    assert not any("summary" in url for _, url, _ in r["recovered"]["traffic"])
    assert r["before"]["text"] == r["recovered"]["text"] and r["recovered"]["count"] == 1


def test_authority_loss_drops_late_acceptance_after_new_epoch(results):
    r = result(results, "authority")
    assert r["sent"] and r["pending"]["acceptDisabled"] and r["released"]
    assert r["lost"]["count"] == 0 and r["lost"]["presence"] == "Присутствие: нет связи"
    assert r["fresh"]["count"] == 1 and r["fresh"]["offer"] == "Новая мысль"
    assert r["final"]["text"] == r["fresh"]["text"]
    assert len(requests(r["final"], JOIN)) == 2
    assert [row for row in requests(r["final"], WISHES) if row[0] == "GET"] == [
        ["GET", LOAD, None], ["GET", f"{WISHES}?authority_epoch=8", None],
    ]
    assert [row[1] for row in mutations(r["final"])] == [ACCEPT]
    assert requests(r["final"], DETAIL) == []


def test_logout_drops_late_wish_load_and_stops_presence_traffic(results):
    r = result(results, "logout")
    assert requests(r["waiting"], WISHES) == [["GET", LOAD, None]]
    assert r["logout"] and r["released"]
    assert r["final"]["count"] == 0 and r["final"]["presence"] is None
    assert requests(r["final"], WISHES) == requests(r["waiting"], WISHES)
    assert requests(r["final"], "/presence/") == requests(r["waiting"], "/presence/")
    assert mutations(r["final"]) == [["POST", "/auth/logout", {}]]
