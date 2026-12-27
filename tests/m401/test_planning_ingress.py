"""#401 W2-D -- planning ingress, off-loop consumer, claim fence, both caps.

RED acceptance: this module pins the expected production shape and is expected
to fail until W2-D lands.  No ``skip``/``xfail``: every test either passes
against the implemented contract or fails loudly.

Pinned contract
===============

Ingress -- ``app.ai.gateway.enqueue_decide``
-------------------------------------------
* Signature unchanged: ``(session, world_id, settings, character_id,
  event_id, event_type, game_timestamp) -> int | None``; rows keep
  ``AiRequest.task == "decide"``.
* ``world.presence_authority_enabled`` OFF: legacy decision row -- no planning
  marker in ``AiRequest.context``; ``run_ai_phase`` drains it exactly as pinned
  by ``tests/m4/test_chunk_b.py``.
* Flag ON: the row is a PLANNING request.  Its persisted JSON ``context``
  carries a truthy ``"planning"`` marker.  Only
  ``app.ai.worker.run_planning_phase`` consumes it; the legacy ``run_ai_phase``
  drain leaves it untouched.
* Both caps apply per character to every planning request, whatever its
  status/outcome or event/wish key: at most one per game day AND at most one
  per rolling 360 game minutes, measured from the request's own game timestamp
  (never from when it was processed).  Exactly 360 minutes later is allowed.
  A capped call returns ``None`` and creates no row.

Consumer -- ``app.ai.worker.run_planning_phase``
-----------------------------------------------
* Signature mirrors the legacy phase:
  ``run_planning_phase(session, world_id, settings, game_timestamp,
  transport=None) -> None``.
* Claim: while a request is consumed its ``status`` is ``"claimed"`` and
  ``AiRequest.claim_token`` holds a non-empty opaque token.
* Finalization is conditional on the request id, ``status == "claimed"`` and
  the exact claim token.  A late worker whose claim was reclaimed writes
  neither result nor event -- a lost claim is a silent no-op, never an error
  that stops the sweep.
* Post-commit wakeup: committing a session that inserted a planning request
  sets ``worker.PLANNING_WAKE`` (``threading.Event``).  The hook only signals:
  the row stays pending until the consumer runs; rollback never signals.
  Startup scan: ``run_planning_phase`` consumes pending planning rows even
  when the event is clear (a lost signal loses nothing).
* Claim expiry: a planning row claimed longer than the bounded claim window
  is returned to ``pending`` by the startup scan, then claimed and finalized
  again; a claim inside the window is never stolen (spec M01-R1: "claim
  истёк и worker W2 забрал request" -- the old claim's late finalize stays
  fenced off).
* Scheduling: the API lifespan owns the off-loop consumer -- a background
  thread named ``vl1-planning-consumer`` that waits on ``PLANNING_WAKE`` and
  calls ``run_planning_phase``; the tick loop never runs planning inference.
  With the presence flag OFF no consumer thread is started; lifespan
  shutdown joins the consumer thread (bounded), nothing outlives it.
* Blocked transport: inference holds no SQLite write lock, so an actual HTTP
  presence heartbeat and a live tick both complete while it is blocked.
* Tier 0: a routine request with an unambiguous deterministic ranking is
  resolved by the ranker with ZERO transport calls (the stub included); the
  deterministic decision is persisted in the same result shape as the LLM
  path.

All fixtures are real file-backed WAL SQLite databases; nothing mocks the
fenced state away.
"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker
from tests.helpers import auth_client

from app.ai import gateway as ai_gateway
from app.ai import worker
from app.ai.transports import StubTransport
from app.api import ticker
from app.api.app import create_app
from app.db.models import (
    AiRequest,
    Character,
    CharacterNeeds,
    Location,
    User,
    WorldEvent,
    bootstrap,
    create_engine_factory,
)
from app.events.events import EventType

DAY = 1440
PLANNING_WINDOW = 360


# ---------- lazy contract seams (RED: not implemented yet) ----------

def _planning_phase(session, env, timestamp, transport=None):
    return worker.run_planning_phase(
        session, env.world_id, env.settings, timestamp, transport=transport,
    )


# ---------- settings / world fixture ----------

def _settings(default_settings, tmp_path):
    return default_settings.model_copy(update={
        "world": default_settings.world.model_copy(update={
            "presence_authority_enabled": True,
            "live_tick_enabled": False,
        }),
        "persistence": default_settings.persistence.model_copy(update={
            "db_path": str(tmp_path / "planning.db"),
            "snapshot_dir": str(tmp_path / "snapshots"),
        }),
        "llm": default_settings.llm.model_copy(
            update={"enabled": True, "transport": "stub"}),
    })


@pytest.fixture
def plan_env(tmp_path, default_settings):
    """File-backed WAL world with one owner character and two nearby NPCs."""
    settings = _settings(default_settings, tmp_path)
    settings_off = settings.model_copy(update={
        "world": settings.world.model_copy(update={
            "presence_authority_enabled": False,
        }),
    })
    engine = create_engine_factory(settings)
    bootstrap(engine, settings, seed=42)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    world_id = settings.world.world_id

    with factory() as session:
        session.add(Location(
            id=1, world_id=world_id, type="house", name="Plan house",
            capacity=10, access_level="public",
        ))
        owner = User(
            username="plan-owner",
            email="plan-owner@example.test",
            created_at=0,
            session_generation="plan-gen",
        )
        session.add(owner)
        session.flush()

        def _character(cid, *, user_id=None):
            return Character(
                id=cid, world_id=world_id,
                type="player" if user_id is not None else "npc",
                first_name="Plan", last_name=cid, birth_date="1990-01-01",
                age=30, sex="F", alive=True, location_id=1,
                home_location_id=1, user_id=user_id,
                control_mode="AUTONOMOUS", created_at=0, updated_at=0,
            )

        characters = [
            _character("hero", user_id=owner.id),
            _character("friend-b"),
            _character("friend-c"),
            _character("rival"),
        ]
        session.add_all(characters)
        session.add_all([
            CharacterNeeds(
                character_id=c.id, hunger=50.0, thirst=50.0, energy=50.0,
                hygiene=50.0, comfort=50.0, social=50.0, safety=50.0,
                entertainment=50.0, privacy=50.0, updated_at=0,
            )
            for c in characters
        ])
        session.commit()

    env = SimpleNamespace(
        settings=settings,
        settings_off=settings_off,
        engine=engine,
        factory=factory,
        world_id=world_id,
        owner=owner,
        owner_id=owner.id,
    )
    try:
        yield env
    finally:
        engine.dispose()


# ---------- helpers ----------

def _enqueue(env, timestamp, event_id=1, *, character_id="hero",
             settings=None, event_type="CONFLICT"):
    settings = settings or env.settings
    with env.factory() as session:
        request_id = ai_gateway.enqueue_decide(
            session, env.world_id, settings, character_id, event_id,
            event_type, timestamp,
        )
        session.commit()
        return request_id


def _request(env, request_id):
    with env.factory() as session:
        return session.get(AiRequest, request_id)


def _decision_payloads(env):
    with env.factory() as session:
        rows = (
            session.query(WorldEvent)
            .filter_by(world_id=env.world_id,
                       event_type=EventType.AI_DECISION.value)
            .order_by(WorldEvent.id)
            .all()
        )
        return [json.loads(row.payload) for row in rows]


class _ScriptedTransport:
    """Valid decide response; counts every call (the stub is never used)."""

    def __init__(self, *, target="friend-b", decision="socialize_with",
                 confidence=0.9, reason="scripted"):
        self.calls = 0
        self.raw = json.dumps({
            "decision": decision,
            "target_character_id": target,
            "confidence": confidence,
            "reason": reason,
        })

    def complete(self, prompt, schema_hint, *, max_chars=None):
        self.calls += 1
        return self.raw


class _FailingTransport:
    def __init__(self):
        self.calls = 0

    def complete(self, prompt, schema_hint, *, max_chars=None):
        self.calls += 1
        raise RuntimeError("transport unavailable")


class _BlockingTransport(_ScriptedTransport):
    """Blocks inside inference until the test releases it."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.entered = threading.Event()
        self.release = threading.Event()

    def complete(self, prompt, schema_hint, *, max_chars=None):
        self.calls += 1
        self.entered.set()
        if not self.release.wait(10):
            raise RuntimeError("blocking transport was never released")
        return self.raw


def _run_in_thread(fn):
    box = {}

    def _target():
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001 - surfaced by the test
            box["error"] = exc

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    return thread, box


def _start_planning_worker(env, transport, timestamp):
    def _run():
        with env.factory() as session:
            _planning_phase(session, env, timestamp, transport)
            session.commit()

    return _run_in_thread(_run)


# ---------- 1. compatibility: legacy decide rows ----------

def test_flag_off_decide_row_is_legacy_and_run_ai_phase_processes_it(plan_env):
    env = plan_env
    with env.factory() as session:
        request_id = ai_gateway.enqueue_decide(
            session, env.world_id, env.settings_off, "hero", 1,
            "CONFLICT", 100,
        )
        row = session.get(AiRequest, request_id)
        assert row.task == "decide"
        assert not (row.context or {}).get("planning")
        session.commit()

        worker.run_ai_phase(session, env.world_id, env.settings_off, 110)
        session.commit()
        row = session.get(AiRequest, request_id)
        assert row.status == "done"
        assert row.result["decision"]


# ---------- 2. compatibility: planning rows are off the legacy drain ----------

def test_flag_on_planning_row_is_marked_and_routed_only_to_run_planning_phase(
    plan_env,
):
    env = plan_env
    with env.factory() as session:
        request_id = ai_gateway.enqueue_decide(
            session, env.world_id, env.settings, "hero", 1, "CONFLICT", 100,
        )
        classify_id = ai_gateway.enqueue_classify(
            session, env.world_id, env.settings, "hero", 2, "CONFLICT", 100,
        )
        session.commit()

    row = _request(env, request_id)
    assert row.task == "decide"
    assert row.context["planning"], "planning marker was not persisted"

    with env.factory() as session:
        worker.run_ai_phase(session, env.world_id, env.settings, 110)
        session.commit()
        assert session.get(AiRequest, request_id).status == "pending"
        assert session.get(AiRequest, request_id).result is None
        assert session.get(AiRequest, classify_id).status == "done"
    assert _decision_payloads(env) == []

    with env.factory() as session:
        _planning_phase(session, env, 110, StubTransport())
        session.commit()
        assert session.get(AiRequest, request_id).status == "done"


# ---------- 3. day cap: separate same-day denial + midnight rollover ----------

def test_cap_one_per_day_separate_denial_and_midnight_rollover(plan_env):
    env = plan_env
    assert _enqueue(env, 0, 1) is not None
    # 400 minutes later: rolling window is clear, the day cap alone denies.
    assert _enqueue(env, 400, 2) is None
    assert _enqueue(env, 1439, 3) is None
    # Midnight rollover resets the day cap; 1440 minutes since the first row.
    assert _enqueue(env, DAY, 4) is not None
    # Exactly 360 after the previous row: rolling allows, the day cap denies.
    assert _enqueue(env, DAY + PLANNING_WINDOW, 5) is None
    # The cap is per character, not global.
    assert _enqueue(env, 401, 6, character_id="friend-b") is not None


# ---------- 4. rolling 360: failed outcomes still count ----------

def test_cap_rolling_360_game_minutes_counts_failed_requests(plan_env):
    env = plan_env
    request_id = _enqueue(env, 1400, 1)
    assert request_id is not None
    with env.factory() as session:
        _planning_phase(session, env, 1401, _FailingTransport())
        session.commit()
        row = session.get(AiRequest, request_id)
        assert row.status not in {"pending", "claimed"}

    # Next day: the day cap is clear, the rolling window still denies.
    assert _enqueue(env, 1400 + PLANNING_WINDOW - 1, 2) is None
    # Exactly 360 game minutes after the request: allowed.
    assert _enqueue(env, 1400 + PLANNING_WINDOW, 3) is not None
    # And the day cap immediately applies to that new request.
    assert _enqueue(env, 1400 + PLANNING_WINDOW + 1, 4) is None


# ---------- 5. rolling 360: in-flight claims share the budget ----------

def test_cap_in_flight_claim_counts_in_rolling_window(plan_env):
    env = plan_env
    request_id = _enqueue(env, 1400, 1)
    assert request_id is not None
    with env.factory() as session:
        row = session.get(AiRequest, request_id)
        row.status = "claimed"
        row.claim_token = "in-flight-token"
        session.commit()

    # Next day: the day cap is clear; the still-in-flight request is inside
    # the rolling window, so the shared budget denies a second request.
    assert _enqueue(env, 1500, 2) is None


# ---------- 6. post-commit wakeup signals only ----------

def test_planning_wakeup_signals_after_commit_only(plan_env):
    env = plan_env
    worker.PLANNING_WAKE.clear()
    with env.factory() as session:
        request_id = ai_gateway.enqueue_decide(
            session, env.world_id, env.settings, "hero", 1, "CONFLICT", 100,
        )
        assert not worker.PLANNING_WAKE.is_set(), "signalled before commit"
        session.commit()
    assert worker.PLANNING_WAKE.is_set()
    row = _request(env, request_id)
    assert row.status == "pending", "the hook must only signal, not consume"

    worker.PLANNING_WAKE.clear()
    with env.factory() as session:
        ai_gateway.enqueue_decide(
            session, env.world_id, env.settings, "friend-b", 2, "CONFLICT",
            101,
        )
        session.rollback()
    assert not worker.PLANNING_WAKE.is_set(), "rollback must not signal"


# ---------- 7. startup scan recovers an unsignaled committed row ----------

def test_startup_scan_recovers_unsignaled_committed_row(plan_env):
    env = plan_env
    with env.factory() as session:
        row = AiRequest(
            world_id=env.world_id,
            character_id="hero",
            task="decide",
            context={
                "planning": {"origin": "startup-scan"},
                "event_id": 7,
                "event_type": "CONFLICT",
            },
            priority="interactive",
            status="pending",
            created_at=100,
            game_timestamp=100,
        )
        session.add(row)
        session.commit()
        request_id = row.id
    # The committed row's signal is lost (e.g. crash before wakeup).
    worker.PLANNING_WAKE.clear()

    with env.factory() as session:
        _planning_phase(session, env, 110, StubTransport())
        session.commit()

    assert _request(env, request_id).status == "done"


# ---------- 8. nonblocking consumer ----------

def test_blocked_transport_does_not_block_http_heartbeat_or_tick(plan_env):
    env = plan_env
    ticker._publish_runtime_generation(env.settings, env.factory)
    app = create_app(env.settings, env.factory)
    client = auth_client(app, env.settings, env.owner)
    try:
        joined = client.post("/presence/join", json={
            "character_id": "hero", "client_instance_id": "tab-a",
        })
        assert joined.status_code == 200, joined.text
        epoch = joined.json()["authority_epoch"]

        request_id = _enqueue(env, 100)
        blocked = _BlockingTransport(target="friend-b")
        thread, box = _start_planning_worker(env, blocked, 110)
        try:
            assert blocked.entered.wait(10), "worker never reached the transport"

            started = time.monotonic()
            heartbeat = client.post("/presence/heartbeat", json={
                "character_id": "hero",
                "client_instance_id": "tab-a",
                "authority_epoch": epoch,
            })
            heartbeat_elapsed = time.monotonic() - started
            assert heartbeat.status_code == 200, heartbeat.text
            assert heartbeat_elapsed < 5.0, (
                "HTTP heartbeat waited for the planning inference"
            )

            started = time.monotonic()
            carry = ticker.step_world_live(
                env.factory, env.settings,
                60.0 - env.settings.world.live_tick_interval_s / 60.0,
            )
            tick_elapsed = time.monotonic() - started
            assert isinstance(carry, float)
            assert tick_elapsed < 5.0, "tick waited for the planning inference"
        finally:
            blocked.release.set()
            thread.join(10)
    finally:
        client.close()

    assert not thread.is_alive()
    assert "error" not in box, box
    assert _request(env, request_id).status == "done"


# ---------- 9. claim-owner fence ----------

def test_claim_fence_discards_late_worker_after_reclaim(plan_env):
    env = plan_env
    request_id = _enqueue(env, 100)
    late = _BlockingTransport(target="friend-b")
    thread, box = _start_planning_worker(env, late, 110)
    try:
        assert late.entered.wait(10), "worker never reached the transport"
        claimed = _request(env, request_id)
        assert claimed.status == "claimed"
        token_a = claimed.claim_token
        assert isinstance(token_a, str) and token_a

        # Reclaim sweep: the row returns to pending, worker B claims it.
        with env.factory() as session:
            row = session.get(AiRequest, request_id)
            row.status = "pending"
            row.claim_token = None
            session.commit()

        published = _ScriptedTransport(target="friend-c")
        with env.factory() as session:
            _planning_phase(session, env, 120, published)
            session.commit()
        assert published.calls == 1
    finally:
        late.release.set()
        thread.join(10)

    assert not thread.is_alive()
    assert "error" not in box, box
    row = _request(env, request_id)
    assert row.status == "done"
    assert row.result["target_character_id"] == "friend-c", (
        "the late worker overwrote the reclaimed result"
    )
    payloads = _decision_payloads(env)
    assert len(payloads) == 1, "the late worker published a second decision"
    assert payloads[0]["target_character_id"] == "friend-c"


def test_finalize_requires_claimed_status_and_exact_token(plan_env):
    env = plan_env
    request_id = _enqueue(env, 100)
    late = _BlockingTransport(target="friend-b")
    thread, box = _start_planning_worker(env, late, 110)
    try:
        assert late.entered.wait(10), "worker never reached the transport"
        token_a = _request(env, request_id).claim_token
        assert isinstance(token_a, str) and token_a
        # Status stays "claimed" but the token no longer belongs to A.
        with env.factory() as session:
            row = session.get(AiRequest, request_id)
            row.claim_token = "forged-token"
            session.commit()
        assert token_a != "forged-token"
    finally:
        late.release.set()
        thread.join(10)

    assert not thread.is_alive()
    assert "error" not in box, box
    row = _request(env, request_id)
    assert row.status == "claimed", "a fenced worker changed the claim status"
    assert row.claim_token == "forged-token"
    assert row.result is None
    assert _decision_payloads(env) == []


# ---------- 10. Tier 0: zero transport for routine ranking ----------

def test_tier0_routine_survival_request_makes_zero_transport_calls(plan_env):
    env = plan_env
    with env.factory() as session:
        needs = session.query(CharacterNeeds).filter_by(
            character_id="hero").one()
        needs.energy = 9.0  # critical: survival is unambiguous
        session.commit()

    request_id = _enqueue(env, 100, event_type="NEED_LOW")
    spy = _ScriptedTransport(target="friend-b")
    with env.factory() as session:
        _planning_phase(session, env, 110, spy)
        session.commit()
        row = session.get(AiRequest, request_id)
        assert spy.calls == 0, "Tier-0 routine ranking reached the transport"
        assert row.status not in {"pending", "claimed"}
        assert row.result is not None
        assert row.result["decision"] == "SLEEP"


# ---------- 11. the lifespan schedules the off-loop consumer ----------

def _wait_until(predicate, timeout):
    """Bounded poll for state produced by a background consumer."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_planning_consumer_is_scheduled_off_loop(plan_env, monkeypatch):
    env = plan_env

    def _status(request_id):
        row = _request(env, request_id)
        return None if row is None else row.status

    def _finalized(request_id):
        return _status(request_id) not in {None, "pending", "claimed"}

    # A committed planning row whose wakeup was lost BEFORE the app starts:
    # only a startup scan by a lifespan-scheduled consumer can consume it.
    startup_id = _enqueue(env, 100, 1, character_id="hero")
    assert startup_id is not None
    worker.PLANNING_WAKE.clear()

    ticker._publish_runtime_generation(env.settings, env.factory)
    app = create_app(env.settings, env.factory)
    with auth_client(app, env.settings, env.owner):
        # Startup scan: PLANNING_WAKE is clear, the committed row must run.
        assert _wait_until(lambda: _finalized(startup_id), 10.0), (
            "the lifespan scheduled no planning consumer with a startup "
            "scan: the committed pending row stayed "
            f"{_status(startup_id)!r} while PLANNING_WAKE was clear"
        )

        # Wake path: enqueued after boot, consumed with no manual call.
        wake_id = _enqueue(env, 100, 2, character_id="friend-b")
        assert wake_id is not None
        assert _wait_until(lambda: _finalized(wake_id), 10.0), (
            "the scheduled consumer never woke on PLANNING_WAKE: the row "
            f"stayed {_status(wake_id)!r}"
        )

        # Off-loop: blocked inference must not hold the ticker writer lock,
        # so a live tick still completes while the transport is pending.
        blocked = _BlockingTransport(target="friend-c")
        monkeypatch.setattr(worker, "build_transport",
                            lambda _config: blocked)
        claimed_id = _enqueue(env, 100, 3, character_id="rival")
        assert claimed_id is not None
        tick_box = {}

        def _tick():
            try:
                tick_box["carry"] = ticker.step_world_live(
                    env.factory, env.settings,
                    60.0 - env.settings.world.live_tick_interval_s / 60.0,
                )
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                tick_box["error"] = exc

        tick_thread = None
        try:
            assert blocked.entered.wait(10.0), (
                "the scheduled consumer never reached the transport"
            )
            claim = _request(env, claimed_id)
            assert claim.status == "claimed"
            assert claim.claim_token

            tick_thread = threading.Thread(target=_tick, daemon=True)
            tick_thread.start()
            tick_thread.join(10.0)
            tick_blocked = tick_thread.is_alive()
        finally:
            blocked.release.set()
            if tick_thread is not None:
                tick_thread.join(10.0)

        assert not tick_blocked, (
            "the live tick waited behind the planning inference: the "
            "consumer held the ticker's writer lock"
        )
        assert "error" not in tick_box, tick_box
        assert isinstance(tick_box.get("carry"), float)

        assert _wait_until(lambda: _finalized(claimed_id), 10.0), (
            "the consumer never finalized the claimed row after release"
        )


# ---------- 12. stale-claim reaper (M01-R1 expiry half) ----------

# The bounded claim window is a production constant this contract must not
# hardcode: any plausible window is far below this age, and an age of 0 is
# inside every window.
STALE_CLAIM_AGE = 100_000

# Persisted anchors a claim-age check may read.  This test pins the behavior,
# not the storage: every anchor that exists on the model is aged together
# with the request's own game timestamps, so it holds whether the
# implementation stamps a claim column or compares request game time.
_CLAIM_AGE_ANCHORS = ("claimed_at", "claim_started_at", "claim_timestamp")


def _seed_claimed(env, at, *, token, character_id="hero", event_id=1):
    """Seed a planning row already claimed at game time ``at``."""
    request_id = _enqueue(env, at, event_id, character_id=character_id)
    assert request_id is not None
    with env.factory() as session:
        row = session.get(AiRequest, request_id)
        row.status = "claimed"
        row.claim_token = token
        for anchor in _CLAIM_AGE_ANCHORS:
            if hasattr(AiRequest, anchor):
                setattr(row, anchor, at)
        session.commit()
    return request_id


def test_stale_claim_reaper_reclaims_expired_claim_not_fresh(plan_env):
    env = plan_env
    now = STALE_CLAIM_AGE
    stale_id = _seed_claimed(env, 0, token="stale-token", character_id="hero")
    fresh_id = _seed_claimed(
        env, now, token="fresh-token", character_id="friend-b", event_id=2,
    )

    transport = _ScriptedTransport(target="friend-c")
    with env.factory() as session:
        _planning_phase(session, env, now, transport)
        session.commit()

    stale = _request(env, stale_id)
    assert stale.status == "done", (
        "an expired claim was never reaped: the request stayed "
        f"{stale.status!r} with token {stale.claim_token!r}"
    )
    assert stale.result is not None
    assert stale.claim_token != "stale-token", (
        "the expired claim was finalized without being re-claimed"
    )
    assert transport.calls == 1
    payloads = _decision_payloads(env)
    assert len(payloads) == 1
    assert payloads[0]["target_character_id"] == "friend-c"

    fresh = _request(env, fresh_id)
    assert fresh.status == "claimed", "a claim inside the window was stolen"
    assert fresh.claim_token == "fresh-token"
    assert fresh.result is None


# ---------- 13. consumer thread lifecycle (lifespan ownership) ----------

CONSUMER_THREAD_NAME = "vl1-planning-consumer"


def _planning_consumer_threads():
    return [
        t for t in threading.enumerate()
        if t.name == CONSUMER_THREAD_NAME and t.is_alive()
    ]


def test_flag_off_starts_no_planning_consumer_thread(plan_env):
    env = plan_env
    ticker._publish_runtime_generation(env.settings_off, env.factory)
    app = create_app(env.settings_off, env.factory)
    with auth_client(app, env.settings_off, env.owner):
        assert _planning_consumer_threads() == [], (
            "presence authority OFF still started the planning consumer"
        )
    assert _planning_consumer_threads() == []


def test_lifespan_shutdown_joins_planning_consumer(plan_env):
    env = plan_env
    ticker._publish_runtime_generation(env.settings, env.factory)
    app = create_app(env.settings, env.factory)
    with auth_client(app, env.settings, env.owner):
        assert _wait_until(lambda: bool(_planning_consumer_threads()), 10.0), (
            "flag ON + llm ON started no planning consumer thread"
        )
        threads = _planning_consumer_threads()
        assert len(threads) == 1
    assert _wait_until(lambda: not threads[0].is_alive(), 5.0), (
        "lifespan shutdown left the planning consumer thread alive"
    )
    assert _planning_consumer_threads() == []
