"""#439 creator/profile journeys in the real app. The VM does not compute CSS."""

import json
import re
from tempfile import TemporaryDirectory

import pytest
from tests.m307 import journey_harness
from tests.m307.journey_harness import CHAR1, USER, _journey_responses, _resp, facts, unhandled

CREATE = "/characters"
OWNER = "/characters/1"
ROSTER = "/characters/by-user/1"
PRESETS = "/personality/presets"
AI = "/characters/draft"
PORTRAIT = "/visual/characters/1/portrait"
ROLES = f"{OWNER}/roles"
DELETE = "/auth/account/delete"

NAME = "Лада Волкова"
BIO = "Училась чинить лодки у деда."
DESCRIPTION = "Любит новые маршруты и тихие вечера."
AXES = {"sociability": 20, "openness": 80, "organization": 45, "ambition": 65}
CATALOG = {
    "system": [{"id": "creator", "axes": AXES, "interests": ["creativity", "music", "learning"]}],
    "custom": [],
    "interests": [
        {"id": "music", "label": "Музыка"},
        {"id": "creativity", "label": "Творчество"},
        {"id": "learning", "label": "Саморазвитие"},
        {"id": "craft", "label": "Ремесло"},
        {"id": "sport", "label": "Спорт"},
    ],
}
NEW = {**CHAR1, "name": NAME}
PROFILE = {
    **NEW, "biography": BIO, "age": 28, "sex": "F",
    "personality": {"description": DESCRIPTION, "axes": AXES, "interests": ["craft"]},
    "needs": {"energy": 71}, "health": {"health": 83}, "balance": 12,
}
ROLE = {"id": "craft", "title": "Мастер по лодкам", "reason": "Работает в мастерской"}
DESIRE = "Построить лодку"
DOWN = _resp(503, {"detail": "unavailable"})

DRIVER = """
    await __settle();
    const node = selector => document.querySelector(selector);
    const text = selector => node(selector)?.textContent ?? null;
    const page = () => text('#app');
    const button = label => document.querySelectorAll('button')
      .find(el => el.textContent === label);
    const field = (tag, attr, value) => document.querySelectorAll(tag)
      .find(el => el.getAttribute(attr) === value);
    const name = () => field('input', 'placeholder', 'Имя Фамилия');
    const bio = () => field('textarea', 'placeholder', 'Биография (необязательно)');
    const axis = () => document.querySelectorAll('label')
      .find(el => el.textContent === 'Общительность')?.querySelector('input');
    const interest = label => document.querySelectorAll('label')
      .find(el => el.textContent.trim() === label)?.querySelector('input');
    function type(el, value) {
      // Some existing controls have no id; supply one only to use the VM input driver.
      if (!el) throw Error('Missing input for: ' + value);
      if (!el.id) el.id = 'm439-input';
      __type(el.id, value);
      if (el.id === 'm439-input') el.id = '';
    }
    function toggle(label, checked) {
      const el = interest(label);
      el.checked = checked;
      for (const change of el._listeners.change || []) change({ target: el });
    }
    const confirm = () => button('Появиться на острове');
    const submit = () => confirm().click();
    const calls = (from = 0) => __net.log.slice(from).map(e => [
      e.opts.method || 'GET', e.url, e.opts.body ? JSON.parse(e.opts.body) : null,
    ]);
    const writes = () => calls().filter(([m]) => !['GET', 'HEAD'].includes(m));
    const opts = () => document.querySelectorAll('option').map(el => el.value);
    const screen = () => ({ hash: location.hash, page: page(), options: opts() });
    const world = () => ({ hash: location.hash, mounted: !!node('.world-shell') });
    const draft = () => ({
      ...screen(), name: name()?.value, bio: bio()?.value, disabled: confirm()?.disabled,
    });
    const response = (status, body) => ({ status, body });
    async function click(label, anchor = false) {
      const found = anchor ? __clickAnchor(label) : __clickButton(label);
      if (!found) throw Error('Missing control: ' + label);
      await __settle();
    }
    // The VM does not implement a native select's implicit first-option value.
    // Mirror that browser default without dispatching a user change.
    if (name()) {
      for (const select of document.querySelectorAll('select')) {
        if (!select.value) select.value = select.querySelector('option').value;
      }
    }
"""


@pytest.fixture(autouse=True)
def isolate_harness_files(monkeypatch):
    with TemporaryDirectory(prefix="m439-vm-", dir="/tmp/opencode") as scratch:
        monkeypatch.setattr(journey_harness, "SCRATCH", scratch)
        yield


def _run(driver, *, initial="#/create", existing=False, responses=None):
    result = journey_harness.run_scenarios([{
        "name": "journey",
        "initialHash": initial,
        "responses": {
            **_journey_responses(char=PROFILE),
            ROSTER: _resp(200, [PROFILE] if existing else []),
            OWNER: _resp(200, PROFILE if existing else NEW),
            CREATE: _resp(201, {"id": NEW["id"], "name": NAME, "location_id": 1}),
            PRESETS: _resp(200, CATALOG),
            ROLES: _resp(200, {"roles": [ROLE]}),
            f"{OWNER}/desire": _resp(200, {"desire": {"source_text": DESIRE}}),
            **(responses or {}),
        },
        "driver": DRIVER + driver + "\n await __settle();",
    }])
    assert unhandled(result, "journey") == []
    return facts(result, "journey")


def _get(url):
    return ["GET", url, None]


def _post(name=NAME, **fields):
    return ["POST", CREATE, {"name": name, "sex": "F", "age": 28, "outfit_mode": "auto", **fields}]


def _no_modes(*snapshots):
    for snap in snapshots:
        for token in ("AUTONOMOUS", "GUIDED", "DIRECT"):
            assert token not in " ".join([snap["page"], *snap["options"]])


def test_profile_without_character_opens_creator_and_name_only_survives_catalog_failure():
    r = _run("""
        const creator = screen();
        type(name(), '   ');
        submit();
        await __settle();
        const empty = { ...draft(), writes: writes() };
        if (name()) {
          type(name(), '  Лада Волкова  ');
          submit();
          await __settle();
        }
        globalThis.__result = { creator, empty, final: world(), calls: calls(), writes: writes() };
    """, initial="#/profile", responses={PRESETS: DOWN})
    assert r["creator"]["hash"] == "#/create"
    assert r["empty"]["writes"] == []
    assert "Введите имя персонажа" in r["empty"]["page"]
    assert "Пресеты недоступны" in r["creator"]["page"]
    _no_modes(r["creator"])
    assert _get(PRESETS) in r["calls"]
    assert r["writes"] == [_post()]
    assert r["final"] == {"hash": "#/world", "mounted": True}


@pytest.mark.parametrize("final_mode", ["manual", "preset"])
def test_creator_personality_description_limit_and_exclusive_payload(final_mode):
    r = _run("""
        await click('Творец');
        const preset = screen();
        type(axis(), '91');
        const slider = page();
        toggle('Музыка', false);
        toggle('Ремесло', true);
        const edited = page();
        toggle('Спорт', true);
        const limited = { text: page(), checked: interest('Спорт').checked };
        if (FINAL_MODE === 'preset') await click('Творец');
        const before = { ...screen(), axis: axis().value, writes: writes() };
        type(name(), 'Лада Волкова');
        submit();
        await __settle();
        globalThis.__result = { preset, slider, edited, limited, before, writes: writes() };
    """.replace("FINAL_MODE", json.dumps(final_mode)))
    assert "предпочитает уединение и редкие контакты" in r["preset"]["page"]
    assert "Интересы: Музыка, Творчество, Саморазвитие." in r["preset"]["page"]
    assert "тянется к людям и активному общению" in r["slider"]
    assert "Интересы: Творчество, Саморазвитие, Ремесло." in r["edited"]
    assert "Можно выбрать не более трёх интересов" in r["limited"]["text"]
    assert "Интересы: Творчество, Саморазвитие, Ремесло." in r["limited"]["text"]
    assert r["limited"]["checked"] is False
    assert r["before"]["writes"] == []
    _no_modes(r["preset"], r["before"])
    if final_mode == "manual":
        assert r["before"]["axis"] == "91"
        personality = {"axes": {**AXES, "sociability": 91},
                       "interests": ["creativity", "learning", "craft"]}
    else:
        assert r["before"]["axis"] == "20"
        assert "Интересы: Музыка, Творчество, Саморазвитие." in r["before"]["page"]
        personality = {"preset": "creator"}
    assert r["writes"] == [_post(personality=personality)]


def test_late_catalog_and_ai_responses_leave_newer_manual_edits_alone():
    idea = "Хочу персонажа, который чинит лодки"
    r = _run("""
        type(name(), 'Лада Волкова');
        type(bio(), 'Училась чинить лодки у деда.');
        type(field('textarea', 'aria-label', 'Описание персонажа для нейропомощника'), IDEA);
        await click('Создать по описанию');
        type(axis(), '93');
        const catalogReleased = __release('/personality/presets');
        await __settle();
        const catalog = { ...draft(), slider: axis().value, offered: !!button('Творец') };
        const aiReleased = __release('/characters/draft');
        await __settle();
        const ai = { ...draft(), slider: axis().value };
        submit();
        await __settle();
        globalThis.__result = { catalogReleased, aiReleased, catalog, ai, writes: writes() };
    """.replace("IDEA", json.dumps(idea)), responses={
        PRESETS: _resp(200, CATALOG, __hold=True),
        AI: _resp(200, {"draft": {"name": "Чужое имя", "biography": "Чужая история"}}, __hold=True),
    })
    assert r["catalogReleased"] and r["aiReleased"]
    assert r["catalog"]["offered"]
    for snap in (r["catalog"], r["ai"]):
        assert (snap["name"], snap["bio"], snap["slider"]) == (NAME, BIO, "93")
        assert "тянется к людям и активному общению" in snap["page"]
    assert "предложение не применено" in r["ai"]["page"]
    ai, create = r["writes"]
    assert ai[:2] == ["POST", AI]
    assert ai[2]["operation"] == "generate" and ai[2]["idea"] == idea
    assert create == _post(biography=BIO, personality={
        "axes": dict.fromkeys(AXES, 50) | {"sociability": 93}, "interests": [],
    })


def test_double_click_name_refusal_then_corrected_retry():
    r = _run("""
        type(name(), 'Лада Волкова');
        type(bio(), 'Училась чинить лодки у деда.');
        const badge = document.querySelectorAll('div')
          .find(el => el.textContent === 'Черновик');
        submit();
        submit();  // the VM delivers even a click on a disabled button
        await __settle();
        const pending = { disabled: confirm().disabled, held: __heldCount('/characters'),
                          writes: writes() };
        const released = __release('/characters');
        await __settle();
        const refused = draft();
        type(name(), 'Лада Котова');
        __setResponse('/characters', response(201, { id: '1', name: 'Лада Котова' }));
        __setResponse('/characters/1', response(200, RETRIED));
        submit();
        await __settle();
        globalThis.__result = { pending, released, refused, final: world(), writes: writes(),
                                draftBadgeHidden: badge?.hidden ?? null };
    """.replace("RETRIED", json.dumps({**NEW, "name": "Лада Котова"})), responses={
        CREATE: _resp(409, {"detail": "name already taken in this world"}, __hold=True),
    })
    assert r["pending"] == {"disabled": True, "held": 1, "writes": [_post(biography=BIO)]}
    assert r["released"]
    refused = r["refused"]
    assert refused["hash"] == "#/create" and refused["disabled"] is False
    assert (refused["name"], refused["bio"]) == (NAME, BIO)
    assert "Это имя уже занято на острове" in refused["page"]
    assert "name already taken" not in refused["page"]
    assert r["writes"] == [_post(biography=BIO), _post("Лада Котова", biography=BIO)]
    assert r["draftBadgeHidden"] is True
    assert r["final"] == {"hash": "#/world", "mounted": True}


def test_200_clarification_is_not_creation_and_preserves_draft():
    r = _run("""
        type(name(), 'Лада Волкова');
        type(bio(), 'Училась чинить лодки у деда.');
        const start = __net.log.length;
        submit();
        await __settle();
        globalThis.__result = { ...draft(), calls: calls(start) };
    """, responses={CREATE: _resp(200, {"character": None, "clarification": "Уточните имя"})})
    assert r["hash"] == "#/create" and r["disabled"] is False
    assert (r["name"], r["bio"]) == (NAME, BIO)
    assert "Персонаж не создан" in r["page"] and "Черновик сохранён" in r["page"]
    assert r["calls"] == [_post(biography=BIO)]


def test_accepted_creation_stays_locked_and_failed_read_retries_only_with_get():
    r = _run("""
        type(name(), 'Лада Волкова');
        const start = __net.log.length;
        submit();
        await __settle();
        const accepted = { ...draft(), calls: calls(start) };
        if (!confirm() || !button('Перечитать')) {
          globalThis.__result = { accepted };
          return globalThis.__result;
        }
        submit();
        await __settle();
        const afterExtraClick = calls(start);
        const retryStart = __net.log.length;
        await click('Перечитать');
        const failedRetry = { ...draft(), calls: calls(retryStart) };
        const recoveryStart = __net.log.length;
        __setResponse('/characters/1', response(200, CREATED));
        __hold('/characters/1');
        await click('Перечитать');
        const recovery = calls(recoveryStart);
        const released = __release('/characters/1');
        await __settle();
        globalThis.__result = { accepted, afterExtraClick, failedRetry,
                                recovery, released, final: world(), writes: writes() };
    """.replace("CREATED", json.dumps(NEW)), responses={OWNER: DOWN})
    accepted = r["accepted"]
    assert accepted["hash"] == "#/create" and accepted.get("disabled") is True
    assert "Персонаж создан на острове, но загрузить его данные не удалось" in accepted["page"]
    assert accepted["calls"] == r["afterExtraClick"] == [_post(), _get(OWNER)]
    assert r["failedRetry"]["calls"] == [_get(OWNER)]
    assert r["failedRetry"]["disabled"] is True
    assert "Персонаж уже создан — повторите чтение" in r["failedRetry"]["page"]
    assert r["released"] and r["recovery"] == [_get(OWNER)]
    assert r["final"] == {"hash": "#/world", "mounted": True}
    assert r["writes"] == [_post()]


def test_existing_character_create_deep_link_opens_profile_without_writes():
    r = _run("""
        globalThis.__result = { ...screen(), owner: text('.profile-name'),
                                bio: text('.profile-biography'), writes: writes() };
    """, existing=True)
    assert r["hash"] == "#/profile"
    assert r["owner"] == NAME and r["bio"] == BIO
    assert "Появиться на острове" not in r["page"]
    _no_modes(r)
    assert r["writes"] == []


def test_fresh_character_with_location_hydrates_owner_profile_read_only():
    r = _run("""
        type(name(), 'Лада Волкова');
        submit();
        await __settle();
        const created = world();
        __setResponse('/characters/1', response(200, HYDRATED));
        const start = __net.log.length;
        await click('Профиль', true);
        const axes = node('.profile-axes');
        globalThis.__result = {
          ...screen(), created, owner: text('.profile-name'), bio: text('.profile-biography'),
          description: text('.profile-personality-desc'), interests: text('.profile-interests'),
          axes: axes?.querySelectorAll('.profile-row').map(row => row.textContent),
          editable: ['input', 'select', 'textarea', 'button']
            .flatMap(tag => axes?.querySelectorAll(tag) || []).length,
          calls: calls(start), writes: writes(),
        };
    """.replace("HYDRATED", json.dumps(PROFILE)))
    assert r["created"] == {"hash": "#/world", "mounted": True}
    assert r["hash"] == "#/profile" and r["owner"] == NAME
    assert (r["bio"], r["description"], r["interests"]) == (BIO, DESCRIPTION, "Интересы: Ремесло")
    assert r["axes"] == ["Общительность20", "Открытость80", "Организованность45", "Амбициозность65"]
    assert r["editable"] == 0
    _no_modes(r)
    assert r["calls"].count(_get(OWNER)) == 1
    assert _get(PRESETS) in r["calls"]
    assert r["writes"] == [_post()]


@pytest.mark.parametrize("failed", [PORTRAIT, ROLES], ids=["portrait", "roles"])
def test_profile_read_failure_is_local_and_missing_stats_are_not_zero(failed):
    partial = {
        **PROFILE, "needs": {"energy": None}, "health": {}, "balance": None,
        "personality": {**PROFILE["personality"], "axes": {"sociability": 47}},
    }
    r = _run("""
        globalThis.__result = {
          ...screen(), portrait: text('.portrait-status'), img: !!node('.portrait-img'),
          roles: text('.profile-roles'), roleList: text('.profile-rolelist'),
          vector: text('.profile-lifevector'), interests: text('.profile-interests'),
          bio: text('.profile-biography'), axes: text('.profile-axes'),
          stats: document.querySelectorAll('.profile-stat').map(el => el.textContent),
          calls: calls(), writes: writes(),
        };
    """, initial="#/profile", existing=True, responses={
        ROSTER: _resp(200, [partial]),
        OWNER: _resp(200, partial),
        PORTRAIT: _resp(200, {"id": "portrait-439"}),
        "/visual/assets/portrait-439/file": _resp(200, None),
        failed: DOWN,
    })
    assert _get(PORTRAIT) in r["calls"] and _get(ROLES) in r["calls"]
    if failed == PORTRAIT:
        assert "недоступен" in r["portrait"] and not r["img"]
        assert ROLE["title"] in r["roles"] and ROLE["reason"] in r["roleList"]
    else:
        assert r["roles"] == "Роли: недоступны" and r["img"]
        assert _get("/visual/assets/portrait-439/file") in r["calls"]
    assert r["bio"] == BIO and r["interests"] == "Интересы: Ремесло"
    assert "Посёлок" in r["page"] and DESIRE in r["page"]
    assert DESCRIPTION in r["vector"] and "недоступно" not in r["vector"]
    assert "Общительность47" in r["axes"] and "Амбициозностьнедоступно" in r["axes"]
    assert r["stats"] == ["Здоровье—", "Энергия—", "Деньги—"]
    assert not re.search(r"(?:энергия|здоровье|стресс)\s+0\b", r["vector"])
    _no_modes(r)
    assert r["writes"] == []


def test_profile_danger_zone_requires_fresh_confirmation_and_returns_keep_context():
    r = _run("""
        const fieldDelete = () => field('input', 'aria-label', 'Подтверждение: имя аккаунта');
        const snapshot = () => ({
          ...screen(), confirmation: fieldDelete()?.value ?? null,
          owner: text('.profile-name'), bio: text('.profile-biography'),
        });
        await click('Удалить аккаунт');
        const empty = snapshot();
        type(fieldDelete(), 'wrong-user');
        await click('Удалить аккаунт');
        const wrong = snapshot();
        const trips = [];
        for (const link of ['Моё жильё →', 'Развитие →', 'Настройки →']) {
          type(fieldDelete(), USERNAME);
          await click(link, true);
          const active = node('.tabs')?.querySelector('.active')?.textContent;
          const away = { ...screen(), active };
          await click('Профиль');
          trips.push({ away, back: snapshot() });
          await click('Удалить аккаунт');
        }
        globalThis.__result = { empty, wrong, trips, reopened: snapshot(), writes: writes() };
    """.replace("USERNAME", json.dumps(USER["username"])), initial="#/profile", existing=True,
        responses={DELETE: _resp(409, {"detail": "confirm does not match username"})})
    assert r["empty"]["confirmation"] == ""
    assert r["wrong"]["confirmation"] == "wrong-user"
    for method, url, body in r["writes"]:
        # A rejecting server is allowed to see invalid input, but must never receive
        # the previous page's valid confirmation from a visually empty control.
        assert (method, url) == ("POST", DELETE)
        assert body["confirm"] in ("", "wrong-user")
    for trip, (route, content) in zip(r["trips"], [
        ("#/home", "Жильё не назначено"),
        ("#/career", ROLE["title"]),
        ("#/settings", "Графика"),
    ], strict=True):
        assert trip["away"]["hash"] == route and content in trip["away"]["page"]
        assert trip["away"]["active"] == "Профиль"
        assert trip["back"]["confirmation"] == ""
        _no_modes(trip["away"], trip["back"])
    for snap in [r["empty"], r["wrong"], r["reopened"], *(t["back"] for t in r["trips"])]:
        assert (snap["hash"], snap["owner"], snap["bio"]) == ("#/profile", NAME, BIO)
