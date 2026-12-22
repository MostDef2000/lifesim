"""Real API/SQLite regressions for the #396 acceptance matrix."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from queue import Queue
from random import Random
from threading import Event

import pytest
from sqlalchemy import event
from tests.helpers import auth_client, make_user
from tests.m399.test_arbiter import _Clock
from tests.m399.test_command_adapter_routes import _seed_travel_target
from tests.m399.test_direct_writes import _buy, _character_account, _market_state, _seed_market
from tests.m399.test_revoke_hooks import _admin
from tests.m399.test_takeover_b4 import _join_body, _seed_task, _tasks, _tick
from tests.m399.test_takeover_b4 import arbiter_env as arbiter_env
from tests.m399.test_takeover_b4 import tick_env as tick_env
from tests.m401.test_planning_ingress import _BlockingTransport, _enqueue, _start_planning_worker
from tests.m432.test_purchase_panel import purchase_world as purchase_world

from app.actions.lifecycle import activate, progress_tick
from app.api import ticker
from app.api.app import create_app
from app.characters.health import handle_death
from app.db.models import (
    Account,
    AiRequest,
    Character,
    CharacterGoal,
    CharacterHealth,
    CharacterNeeds,
    CharacterTask,
    DialogueMessage,
    DialogueSession,
    ExternalService,
    InteractionPermission,
    Location,
    Partnership,
    Transaction,
    User,
    WorldClock,
    WorldEvent,
)
from app.inventory import create_object
from app.presence import lease
from app.world.seed_external import seed_external_world


def test_a01_auth_only_allows_ai_until_first_game_join(tick_env):
    env = tick_env
    ticker._publish_runtime_generation(env.settings, env.factory)
    app = create_app(env.settings, env.factory)
    first = _seed_task(env, task_type="EAT", status="planned", source="ai")
    next_step = _seed_task(env, task_type="SLEEP", status="planned", source="ai")

    with closing(auth_client(app, env.settings, env.owner)) as client:
        assert client.get("/auth/me").status_code == 200
        _tick(env)
        tasks = _tasks(env)
        assert [(t.id, t.status) for t in tasks] == [(first, "active"), (next_step, "planned")]
        end = tasks[0].ends_at

        joined = client.post("/presence/join", json=_join_body())
        assert joined.status_code == 200, joined.text
        _tick(env, carry=end)

    assert [(t.id, t.status, t.started_at, t.completed_at) for t in _tasks(env)] == [
        (first, "completed", tasks[0].started_at, end),
        (next_step, "planned", None, None),
    ]


def test_e01_joined_shop_buy_retry_posts_one_ledger_debit(purchase_world, monkeypatch):
    legacy, legacy_client, factory, cid, shop_id = purchase_world
    settings = legacy.model_copy(update={
        "world": legacy.world.model_copy(update={"presence_authority_enabled": True}),
    })
    monkeypatch.setattr(lease, "_DEFAULT_CLOCK", _Clock())
    ticker._publish_runtime_generation(settings, factory)
    app = create_app(settings, factory)
    price = settings.economy.prices["food_bread"]
    with factory() as session:
        account = session.query(Account).filter_by(owner_type="character", owner_id=cid).one()
        account_id, initial_balance = account.id, account.balance
        character = session.get(Character, cid)
        owner = session.get(User, character.user_id)
        home_id = character.home_location_id

    def debit_amounts(session):
        return [
            row.amount for row in session.query(Transaction)
            .filter_by(from_account_id=account_id).order_by(Transaction.id)
        ]

    with factory() as session:
        initial_debits = debit_amounts(session)
    with closing(legacy_client), closing(auth_client(app, settings, owner)) as client:
        def bread():
            response = client.get(f"/characters/{cid}/inventory")
            assert response.status_code == 200, response.text
            return sum(o["quantity"] for o in response.json() if o["object_type"] == "food_bread")

        initial_bread = bread()
        joined = client.post("/presence/join", json={
            "character_id": cid, "client_instance_id": "shop-tab",
        })
        assert joined.status_code == 200, joined.text
        body = {
            "character_id": cid, "action_type": "BUY_ITEM",
            "expected_epoch": joined.json()["authority_epoch"], "idempotency_key": "bread-retry",
        }
        accepted = client.post("/actions", json=body)
        assert accepted.status_code == 201, accepted.text
        task_id = accepted.json()["task_id"]
        replay = client.post("/actions", json=body)
        assert replay.status_code == 201, replay.text
        assert replay.json()["task_id"] == task_id
        assert bread() == initial_bread

        with factory() as session:
            with lease.serialized(session):
                task = activate(session, session.get(Character, cid), 0, settings)
                assert (task.id, task.status) == (task_id, "active")
                end = task.ends_at
            session.commit()
        next_command = {
            **body, "action_type": "MOVE", "params": {"location_id": home_id},
            "idempotency_key": "move-while-buying",
        }
        busy = client.post("/actions", json=next_command)
        assert busy.status_code == 409, busy.text
        # #461/specs/032: active + interrupt:false on flag-on /actions returns BUSY.
        assert busy.json()["detail"] == "BUSY"
        with factory() as session:
            assert session.get(Character, cid).location_id == shop_id
            assert session.get(Account, account_id).balance == initial_balance
            assert debit_amounts(session) == initial_debits
        assert bread() == initial_bread

        for now in (end, end + 1):
            with factory() as session:
                with lease.serialized(session):
                    progress_tick(session, settings.world.world_id, now, settings)
                session.commit()
        replay = client.post("/actions", json=body)
        assert replay.status_code == 201, replay.text
        assert replay.json()["task_id"] == task_id
        assert bread() == initial_bread + 1
        after = client.post(
            "/actions", json={**next_command, "idempotency_key": "move-after-buying"},
        )
        assert after.status_code == 201, after.text
        move_id = after.json()["task_id"]
        assert move_id != task_id

    with factory() as session:
        tasks = session.query(CharacterTask).filter_by(character_id=cid, task_type="BUY_ITEM")
        assert [(t.id, t.status) for t in tasks] == [(task_id, "completed")]
        moves = session.query(CharacterTask).filter_by(character_id=cid, task_type="MOVE")
        assert [(t.id, t.status) for t in moves] == [(move_id, "planned")]
        assert session.get(Account, account_id).balance == initial_balance - price
        assert debit_amounts(session) == [*initial_debits, price]
        assert session.query(WorldEvent).filter_by(actor_id=cid, event_type="PURCHASE").count() == 1


def test_a02_two_tabs_leave_expire_and_rejoin_same_session(tick_env):
    env = tick_env
    ticker._publish_runtime_generation(env.settings, env.factory)
    app = create_app(env.settings, env.factory)
    one = _join_body()
    two = {**one, "client_instance_id": "tab-b"}

    with closing(auth_client(app, env.settings, env.owner)) as tab_a, closing(
        auth_client(app, env.settings, env.owner),
    ) as tab_b:
        first = tab_a.post("/presence/join", json=one)
        second = tab_b.post("/presence/join", json=two)
        assert first.status_code == second.status_code == 200
        old_epoch = first.json()["authority_epoch"]
        assert second.json()["authority_epoch"] == old_epoch

        left = tab_a.post("/presence/leave", json={**one, "authority_epoch": old_epoch})
        assert left.status_code == 200, left.text
        assert (left.json()["state"], left.json()["epoch"]) == ("PRESENT", old_epoch)
        assert [p["client_instance_id"] for p in left.json()["participants"]] == ["tab-b"]

        env.clock.advance(44)
        _tick(env)
        state = tab_b.get(f"/presence/{env.character_id}")
        assert state.status_code == 200, state.text
        assert (state.json()["state"], state.json()["epoch"]) == ("PRESENT", old_epoch)
        env.clock.advance(1)
        _tick(env)
        state = tab_b.get(f"/presence/{env.character_id}")
        assert state.status_code == 200, state.text
        assert (state.json()["state"], state.json()["participants"]) == ("ABSENT", [])

        rejoined = tab_b.post("/presence/join", json=two)
        assert rejoined.status_code == 200, rejoined.text
        assert rejoined.json()["authority_epoch"] > old_epoch
        stale = tab_b.post("/presence/heartbeat", json={**two, "authority_epoch": old_epoch})
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"] == lease.PRESENCE_STALE


@pytest.mark.parametrize("task_type", ["WORK", "SLEEP"])
def test_a04_join_keeps_existing_work_or_sleep_without_early_completion(tick_env, task_type):
    env = tick_env
    with env.factory.begin() as session:
        session.get(WorldClock, env.world_id).game_timestamp = 100
    task_id = _seed_task(
        env, task_type=task_type, source="ai", status="active", started_at=100, ends_at=130,
    )
    ticker._publish_runtime_generation(env.settings, env.factory)
    app = create_app(env.settings, env.factory)
    with closing(auth_client(app, env.settings, env.owner)) as client:
        response = client.post("/presence/join", json=_join_body())
        assert response.status_code == 200, response.text

    def progress_at_same_instant():
        with env.factory() as session:
            with lease.serialized(session):
                progress_tick(session, env.world_id, 105, env.settings)
            session.commit()
        with env.factory() as session:
            task = session.get(CharacterTask, task_id)
            assert (task.status, task.started_at, task.ends_at, task.completed_at) == (
                "active", 100, 130, None,
            )
            assert not session.query(WorldEvent).filter_by(
                actor_id=env.character_id, event_type="TASK_COMPLETED",
            ).count()
            return session.get(CharacterNeeds, env.character_id).energy

    # Isolate action progress from global needs decay. WORK has no recovery
    # rate in the fixture; SLEEP restores exactly five elapsed game minutes.
    energy = progress_at_same_instant()
    rate = env.settings.needs.recovery_rates.SLEEP["energy"] if task_type == "SLEEP" else 0
    assert energy == pytest.approx(50 + 5 * rate)
    assert progress_at_same_instant() == energy


@pytest.mark.parametrize("transition", ["logout", "disable", "death", "restart"])
def test_a08_revocation_fences_old_action_and_preserves_committed_facts(tick_env, transition):
    env = tick_env
    ticker._publish_runtime_generation(env.settings, env.factory)
    app = create_app(env.settings, env.factory)
    settled = _seed_task(
        env, task_type="WORK", status="completed", started_at=0, ends_at=10, completed_at=10,
    )
    with env.factory.begin() as session:
        _character_account(session, env, env.character_id, 100)
        session.get(WorldClock, env.world_id).game_timestamp = 20

    with closing(auth_client(app, env.settings, env.owner)) as client, closing(
        auth_client(app, env.settings, env.owner),
    ) as stale_client:
        joined = client.post("/presence/join", json=_join_body())
        assert joined.status_code == 200, joined.text
        old_epoch = joined.json()["authority_epoch"]
        if transition == "logout":
            response = client.post("/auth/logout")
            assert response.status_code == 200, response.text
        elif transition == "disable":
            with closing(auth_client(app, env.settings, _admin(env))) as admin:
                for action in ("disable", "enable"):
                    response = admin.post(f"/admin/users/{env.owner_id}/{action}")
                    assert response.status_code == 200, response.text
        elif transition == "death":
            with env.factory() as session:
                with lease.serialized(session):
                    char = session.get(Character, env.character_id)
                    handle_death(session, env.world_id, 20, char, "test", env.settings)
                session.commit()
        else:
            ticker._publish_runtime_generation(env.settings, env.factory)

        payload = {
            "character_id": env.character_id, "action_type": "EAT",
            "expected_epoch": old_epoch, "idempotency_key": "old-epoch-action",
        }
        rejected = stale_client.post("/actions", json=payload)
        assert rejected.status_code == (401 if transition in ("logout", "disable") else 409)
        if transition in ("death", "restart"):
            assert rejected.json()["detail"] == lease.PRESENCE_STALE

    with env.factory() as session:
        state = lease.get_state(session, env.character_id)
        assert state["state"] == ("UNAVAILABLE" if transition == "death" else "ABSENT")
        assert state["epoch"] > old_epoch
        assert state["participants"] == []
        assert session.get(Character, env.character_id).location_id == 1
        account = session.query(Account).filter_by(owner_id=env.character_id).one()
        assert account.balance == 100
        assert session.query(Transaction).filter_by(from_account_id=account.id).count() == 0
    assert [(t.id, t.status, t.completed_at) for t in _tasks(env)] == [
        (settled, "completed", 10),
    ]


def test_a09_restart_does_not_convert_wall_downtime_into_game_facts(tick_env):
    env = tick_env
    with env.factory.begin() as session:
        clock = session.get(WorldClock, env.world_id)
        clock.game_timestamp = 98
        clock.time_scale = 2.0
        clock.is_paused = False
        _character_account(session, env, env.character_id, 100)
    task_id = _seed_task(
        env, task_type="SLEEP", status="active", started_at=98, ends_at=220,
    )
    with env.factory.begin() as session:
        session.add(CharacterTask(
            character_id=env.npc_id, task_type="SLEEP", priority=0, status="active",
            source="need", parameters="{}", created_at=98, started_at=98, ends_at=220,
        ))
    ticker._publish_runtime_generation(env.settings, env.factory)
    _tick(env)  # prime the world through a real tick (including initial weather)
    with env.factory.begin() as session:
        session.get(WorldClock, env.world_id).is_paused = True
    app = create_app(env.settings, env.factory)

    def facts():
        with env.factory() as session:
            clock = session.get(WorldClock, env.world_id)
            task = session.get(CharacterTask, task_id)
            events = session.query(WorldEvent).order_by(WorldEvent.id)
            return (
                clock.game_timestamp, task.status, task.started_at, task.completed_at,
                [(e.id, e.game_timestamp, e.event_type) for e in events],
                session.query(Transaction).count(),
            )

    with closing(auth_client(app, env.settings, env.owner)) as client:
        joined = client.post("/presence/join", json=_join_body())
        assert joined.status_code == 200, joined.text
        before = facts()
        _tick(env, carry=30)
        assert facts() == before

        # No ticker is run during this UTC jump. Start a new runtime generation.
        env.clock.advance(24 * 60 * 60)
        ticker._publish_runtime_generation(env.settings, env.factory)
        assert facts() == before
        with env.factory() as session:
            state = lease.get_state(session, env.character_id)
            assert state["state"] == "ABSENT"
            assert state["epoch"] > joined.json()["authority_epoch"]
        with env.factory.begin() as session:
            session.get(WorldClock, env.world_id).is_paused = False

    _tick(env, carry=30)
    now, status, start, completed, events, ledger_count = facts()
    assert (now, status, start, completed, ledger_count) == (132, "active", 98, None, before[-1])
    assert events[:len(before[-2])] == before[-2]
    assert all(100 < timestamp <= 132 for _, timestamp, _ in events[len(before[-2]):]), events


def test_a03_tick_market_command_retry_and_stale_llm_serialize(tick_env, monkeypatch):
    env = tick_env
    env.settings = env.settings.model_copy(update={
        "llm": env.settings.llm.model_copy(update={"enabled": True}),
    })
    offer, item = _seed_market(env, price=30, balance=100)
    _seed_travel_target(env, 2, "Pier")
    ticker._publish_runtime_generation(env.settings, env.factory)
    app = create_app(env.settings, env.factory)
    with closing(auth_client(app, env.settings, env.owner)) as client:
        first = client.post("/presence/join", json=_join_body())
        assert first.status_code == 200, first.text
        old_epoch = first.json()["authority_epoch"]
        request_id = _enqueue(env, 0, character_id=env.character_id)
        late = _BlockingTransport(target=env.npc_id)
        worker, errors = _start_planning_worker(env, late, 0)
        tick_locked, release_tick = Event(), Event()
        contenders = Queue()
        real_step = ticker.step_world_live_in_session

        def held_step(*args):
            tick_locked.set()
            assert release_tick.wait(10), "tick not released"
            return real_step(*args)

        def begin_attempt(conn, cursor, statement, params, context, executemany):
            if statement.strip().upper() == "BEGIN IMMEDIATE":
                contenders.put(None)

        try:
            assert late.entered.wait(10), "LLM transport never called"
            left = client.post(
                "/presence/leave", json={**_join_body(), "authority_epoch": old_epoch},
            )
            assert left.status_code == 200, left.text
            joined = client.post("/presence/join", json=_join_body())
            assert joined.status_code == 200, joined.text
            epoch = joined.json()["authority_epoch"]
            assert epoch > old_epoch

            work = client.post("/actions", json={
                "character_id": env.character_id, "action_type": "MOVE",
                "params": {"location_id": 2}, "expected_epoch": epoch,
                "idempotency_key": "move",
            })
            assert work.status_code == 201, work.text
            task_id = work.json()["task_id"]
            payment = {"expected_epoch": epoch, "idempotency_key": "market-race"}
            monkeypatch.setattr(ticker, "step_world_live_in_session", held_step)
            with ThreadPoolExecutor(max_workers=3) as pool:
                tick = pool.submit(_tick, env)
                try:
                    assert tick_locked.wait(10), "ticker did not acquire its writer transaction"
                    event.listen(env.engine, "before_cursor_execute", begin_attempt)
                    late.release.set()
                    with closing(auth_client(app, env.settings, env.owner)) as retry_client:
                        first_buy = pool.submit(_buy, client, offer, payment)
                        retry = pool.submit(_buy, retry_client, offer, payment)
                        try:
                            for _ in range(3):
                                contenders.get(timeout=10)
                            assert not first_buy.done() and not retry.done()
                            assert worker.is_alive()
                        finally:
                            release_tick.set()
                        assert first_buy.result(timeout=10).status_code == 200
                        assert retry.result(timeout=10).status_code == 200
                    tick.result(timeout=10)
                finally:
                    release_tick.set()
                    if event.contains(env.engine, "before_cursor_execute", begin_attempt):
                        event.remove(env.engine, "before_cursor_execute", begin_attempt)
        finally:
            late.release.set()
            worker.join(10)

        assert not worker.is_alive() and not errors, errors
        stale = _buy(client, offer, {**payment, "expected_epoch": old_epoch})
        assert (stale.status_code, stale.json()["detail"]) == (409, lease.PRESENCE_STALE)
    assert late.calls == 1
    assert [(t.id, t.status) for t in _tasks(env)] == [(task_id, "active")]
    assert _market_state(env, offer, item) == ("sold", env.character_id, 70)
    with env.factory() as session:
        decision = session.get(AiRequest, request_id)
        assert (decision.status, decision.result, decision.error) == (
            "failed", None, "stale authority epoch",
        )
        assert not session.query(WorldEvent).filter_by(
            actor_id=env.character_id, event_type="AI_DECISION",
        ).count()
        account = session.query(Account).filter_by(owner_id=env.character_id).one()
        assert [row.amount for row in session.query(Transaction).filter_by(
            from_account_id=account.id,
        )] == [30]


@pytest.mark.parametrize("kind", ["MOVE", "TRAVEL_EXTERNAL", "CONSTRUCT"])
def test_a05_active_physical_task_blocks_new_move_until_completion(
    purchase_world, monkeypatch, kind,
):
    legacy, legacy_client, factory, cid, _ = purchase_world
    settings = legacy.model_copy(update={
        "world": legacy.world.model_copy(update={"presence_authority_enabled": True}),
    })
    monkeypatch.setattr(lease, "_DEFAULT_CLOCK", _Clock())
    world = settings.world.world_id
    route = "/actions"
    command = {"character_id": cid, "action_type": kind}
    with factory.begin() as session:
        char = session.get(Character, cid)
        owner = session.get(User, char.user_id)
        home, origin = char.home_location_id, char.location_id
        destination = origin
        if kind == "MOVE":
            destination = session.query(Location).filter_by(type="kitchen").one().id
            command["params"] = {"location_id": destination}
        elif kind == "TRAVEL_EXTERNAL":
            seed_external_world(session, settings, world, Random(42))
            service = session.query(ExternalService).filter_by(service_type="treatment").one()
            char.location_id = origin = destination = session.query(Location).filter_by(
                type="pier",
            ).one().id
            session.get(CharacterHealth, cid).health = 40
            command["params"] = {"service_id": service.id, "purpose": "heal"}
        else:
            route, command = "/build", {"object_type": "shed"}
            materials = settings.construction.costs["shed"]["required_items"]
            for name, quantity in materials.items():
                create_object(session, world, name, origin, quantity, owner_character_id=cid)
        account = session.query(Account).filter_by(owner_type="character", owner_id=cid).one()
        account_id, balance = account.id, account.balance

    ticker._publish_runtime_generation(settings, factory)
    app = create_app(settings, factory)

    def facts(session):
        charges = session.query(Transaction).filter_by(from_account_id=account_id)
        events = session.query(WorldEvent).filter_by(actor_id=cid)
        return (
            session.get(Character, cid).location_id, session.get(Account, account_id).balance,
            [row.amount for row in charges.order_by(Transaction.id)],
            [row.event_type for row in events.order_by(WorldEvent.id)],
        )

    with closing(legacy_client), closing(auth_client(app, settings, owner)) as client:
        joined = client.post(
            "/presence/join", json={"character_id": cid, "client_instance_id": "a05"},
        )
        assert joined.status_code == 200, joined.text
        epoch = joined.json()["authority_epoch"]
        accepted = client.post(route, json={
            **command, "expected_epoch": epoch, "idempotency_key": "first",
        })
        assert accepted.status_code == (200 if kind == "CONSTRUCT" else 201), accepted.text
        task_id = accepted.json()["task_id"]
        with factory() as session:
            with lease.serialized(session):
                task = activate(session, session.get(Character, cid), 0, settings)
                assert (task.id, task.task_type, task.status) == (task_id, kind, "active")
                end = task.ends_at
            session.commit()
        with factory() as session:
            before = facts(session)
        assert before[:2] == (origin, balance)
        move = {
            "character_id": cid, "action_type": "MOVE", "params": {"location_id": home},
            "expected_epoch": epoch, "idempotency_key": "move-while-busy",
        }
        rejected = client.post("/actions", json=move)
        # #461/specs/032: active + interrupt:false on flag-on /actions returns BUSY.
        assert (rejected.status_code, rejected.json()["detail"]) == (
            409, "BUSY",
        )
        with factory() as session:
            assert facts(session) == before
            assert [(t.id, t.status) for t in session.query(CharacterTask).filter_by(
                character_id=cid,
            )] == [(task_id, "active")]
            session.rollback()
            with lease.serialized(session):
                progress_tick(session, world, end, settings)
            session.commit()
        with factory() as session:
            assert session.get(CharacterTask, task_id).status == "completed"
            place, final_balance, charges, events = facts(session)
            assert place == destination
            if kind == "TRAVEL_EXTERNAL":
                assert charges[:-1] == before[2]
                assert 0 < charges[-1] == balance - final_balance
                assert events.count("TRAVEL_EXTERNAL_RETURNED") == 1
            else:
                assert (final_balance, charges) == (balance, before[2])
                expected_event = "CONSTRUCTED" if kind == "CONSTRUCT" else "CHARACTER_MOVED"
                assert events.count(expected_event) == 1
        after = client.post("/actions", json={**move, "idempotency_key": "move-after-completion"})
        assert after.status_code == 201, after.text


def test_m02_m04_critical_warning_conflicts_with_goal_without_taking_over(tick_env):
    env = tick_env
    assert not env.settings.llm.enabled
    _seed_travel_target(env, 2, "Pier")
    ticker._publish_runtime_generation(env.settings, env.factory)
    app = create_app(env.settings, env.factory)
    with env.factory.begin() as session:
        char = session.get(Character, env.character_id)
        char.control_mode = "GUIDED"  # legacy goals can run offline, not while PRESENT
        needs = session.get(CharacterNeeds, env.character_id)
        needs.energy = 5.0
        session.get(WorldClock, env.world_id).game_timestamp = 100
        goal = CharacterGoal(
            world_id=env.world_id, character_id=env.character_id, status="active",
            goal_type="travel_to", params={"destination_location_id": 2},
            source_text="go to Pier", created_at=100, updated_at=100,
        )
        session.add(goal)
        session.flush()
        goal_id = goal.id

    with closing(auth_client(app, env.settings, env.owner)) as client:
        joined = client.post("/presence/join", json=_join_body())
        assert joined.status_code == 200, joined.text
        epoch = joined.json()["authority_epoch"]
        url = f"/characters/{env.character_id}/wishes?authority_epoch={epoch}"
        wish_id = None
        for _ in range(2):
            _tick(env)
            response = client.get(url)
            assert response.status_code == 200, response.text
            warning, = response.json()["offers"]
            assert warning["action_type"] == "SLEEP"
            assert warning["source_text"] and warning["reason"]
            if wish_id is not None:
                assert warning["wish_id"] == wish_id
            wish_id = warning["wish_id"]

    assert _tasks(env) == []
    with env.factory() as session:
        goal = session.get(CharacterGoal, goal_id)
        assert (goal.status, goal.task_id, goal.params, goal.updated_at) == (
            "active", None, {"destination_location_id": 2}, 100,
        )
        assert session.get(Character, env.character_id).location_id == 1
        assert session.get(CharacterNeeds, env.character_id).energy < 5


def test_e02_join_does_not_grant_foreign_dialogue_consent_or_admin_rights(arbiter_env):
    env = arbiter_env
    settings = env.settings.model_copy(update={
        "romance": env.settings.romance.model_copy(update={"enabled": True}),
    })
    foreign_id = "foreign-character"
    with env.factory() as session:
        other = make_user(session, "other-owner", "other-owner@example.test")
        session.add(Character(
            id=foreign_id, world_id=env.world_id, type="player", user_id=other.id,
            first_name="Other", last_name="Owner", sex="F", age=30, alive=True,
            birth_date="1990-01-01", location_id=1, home_location_id=1,
            created_at=0, updated_at=0,
        ))
        session.commit()
    ticker._publish_runtime_generation(settings, env.factory)
    app = create_app(settings, env.factory)
    with closing(auth_client(app, settings, other)) as foreign, closing(
        auth_client(app, settings, env.owner),
    ) as player:
        started = foreign.post("/dialogue/start", json={"npc_id": env.npc_id})
        assert started.status_code == 201, started.text
        dialogue = f"/dialogue/{started.json()['session_id']}"
        assert foreign.get(dialogue).status_code == 200
        joined = player.post("/presence/join", json=_join_body())
        assert joined.status_code == 200, joined.text
        epoch = joined.json()["authority_epoch"]

        assert player.get(dialogue).status_code == 404
        denied = player.post(f"{dialogue}/message", json={
            "content": "Hello", "expected_epoch": epoch, "idempotency_key": "foreign-message",
        })
        assert denied.status_code == 404, denied.text
        romantic = player.post("/interactions/romantic", json={"npc_id": env.npc_id})
        assert romantic.status_code == 200, romantic.text
        assert romantic.json()["permission"] == "declined"
        decline = player.post(f"/characters/{env.npc_id}/partnership")
        assert decline.status_code == 200, decline.text
        assert decline.json()["accepted"] is False
        assert player.post(f"/characters/{foreign_id}/partnership").status_code == 422
        admin = player.post(f"/admin/users/{other.id}/disable")
        assert admin.status_code == 403, admin.text

    with env.factory() as session:
        assert session.query(DialogueSession).count() == 1
        assert session.query(DialogueMessage).count() == 0
        assert session.query(Partnership).count() == 0
        assert [p.permission for p in session.query(InteractionPermission)] == ["declined"]
        assert not session.get(User, other.id).disabled


@pytest.mark.parametrize("authority_on", [False, True], ids=["flag-off", "flag-on"])
def test_a05_a07_build_refuses_active_move_without_writes(
    purchase_world, monkeypatch, authority_on,
):
    from app.db.models import CharacterCommandReceipt, CharacterTaskAuthority, WorldObject

    legacy, legacy_client, factory, cid, origin = purchase_world
    settings = legacy.model_copy(update={
        "world": legacy.world.model_copy(update={"presence_authority_enabled": authority_on}),
    })
    world = settings.world.world_id
    with factory.begin() as session:
        char = session.get(Character, cid)
        owner = session.get(User, char.user_id)
        destination = session.query(Location).filter_by(type="kitchen").one().id
        materials = settings.construction.costs["shed"]["required_items"]
        for name, quantity in materials.items():
            create_object(session, world, name, origin, quantity, owner_character_id=cid)

    monkeypatch.setattr(lease, "_DEFAULT_CLOCK", _Clock())
    if authority_on:
        ticker._publish_runtime_generation(settings, factory)
    app = create_app(settings, factory)

    def facts():
        with factory() as session:
            tasks = session.query(CharacterTask).filter_by(character_id=cid)
            items = session.query(
                WorldObject.id, WorldObject.object_type,
                WorldObject.location_id, WorldObject.quantity,
            )
            balances = session.query(Account.id, Account.balance)
            return (
                session.get(Character, cid).location_id,
                [(t.id, t.status) for t in tasks.order_by(CharacterTask.id)],
                session.query(CharacterCommandReceipt).count(),
                session.query(CharacterTaskAuthority).count(),
                items.filter_by(owner_character_id=cid).order_by(WorldObject.id).all(),
                balances.order_by(Account.id).all(),
                session.execute(Transaction.__table__.select().order_by(Transaction.id)).all(),
            )

    with closing(legacy_client), closing(auth_client(app, settings, owner)) as client:
        move = {"character_id": cid, "action_type": "MOVE", "params": {"location_id": destination}}
        build = {"object_type": "shed"}
        after = build
        if authority_on:
            joined = client.post(
                "/presence/join", json={"character_id": cid, "client_instance_id": "a05-a07"},
            )
            assert joined.status_code == 200, joined.text
            epoch = joined.json()["authority_epoch"]
            move.update(expected_epoch=epoch, idempotency_key="move")
            build.update(expected_epoch=epoch, idempotency_key="build-while-busy")
            after = {**build, "idempotency_key": "build-after-move"}

        accepted = client.post("/actions", json=move)
        assert accepted.status_code == 201, accepted.text
        move_id = accepted.json()["task_id"]
        with factory() as session:
            with lease.serialized(session):
                task = activate(session, session.get(Character, cid), 0, settings)
                assert (task.id, task.task_type, task.status) == (move_id, "MOVE", "active")
                end = task.ends_at
            session.commit()

        before = facts()
        busy = client.post("/build", json=build)
        assert busy.status_code == 409, busy.text
        assert busy.json()["detail"] == "character already has an active task"
        assert facts() == before

        with factory() as session:
            with lease.serialized(session):
                progress_tick(session, world, end, settings)
            session.commit()
        with factory() as session:
            assert session.get(CharacterTask, move_id).status == "completed"
            assert session.get(Character, cid).location_id == destination

        fresh = client.post("/build", json=after)
        assert fresh.status_code == 200, fresh.text
        with factory() as session:
            constructed = session.query(CharacterTask).filter_by(
                character_id=cid, task_type="CONSTRUCT",
            ).one()
            assert (constructed.id, constructed.status) == (fresh.json()["task_id"], "planned")
