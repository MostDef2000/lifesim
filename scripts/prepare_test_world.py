"""#488 demo-entry test world preparation (+ optional --serve).

A managed, scratch-only demo world for two-profile browser sessions and
manual demos. Run from the lifesim repo root:

    LIFESIM_DEMO_TEST=1 uv run python scripts/prepare_test_world.py
    LIFESIM_DEMO_TEST=1 uv run python scripts/prepare_test_world.py --serve

Refusal model (all checks BEFORE any write):
- LIFESIM_DEMO_TEST=1 is required;
- loopback only — the serve addresses are 127.0.0.1;
- the dedicated test world id (never the live world id);
- production config (config/production.yaml, require_secret, data/ db);
- DB path must stay inside the scratch root;
- an existing non-empty DB must carry the test-world identity (world id +
  fixed test seed), otherwise it is a foreign DB.

First creation: bootstrap once, seed base locations once, set the documented
morning game timestamp, ensure the entry segment / Anna / crate / Exila —
and NO player heroes. Repeat: validate + ensure missing structural facts
ONLY; the clock, heroes, inventory, positions and NPC state are never reset.

A file lock serializes concurrent preparation. The JSON summary is printed
to stdout (fields: world_id, seed, game_ts, heroes, locations, anna,
exila_state, crate_count, route_reachability, readiness); a nonzero exit
signals any incoherent fact.

--serve starts the test OIDC IdP (loopback) and the app (uvicorn, loopback),
prints the URLs and blocks. Normal OIDC links only: / -> Войти -> IdP ->
callback -> creator. Docs: docs/TEST-WORLD.md.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import socket
import sqlite3
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

# Scratch root: the default managed location; overrides must stay inside it.
SCRATCH_PARENT = Path("/tmp/opencode/lifesim-488")
DEFAULT_SCRATCH = SCRATCH_PARENT / "test-world"

# Dedicated test world identity (never the live world id).
TEST_WORLD_ID = "reineke_demo_test"
LIVE_WORLD_IDS = frozenset({"reineke_001"})
TEST_SEED = 1337
# Documented constant: 08:00 of game day 0 (Exila pier_greeting window,
# Anna help offer still available before the 18:00 cutoff).
MORNING_GAME_TS = 8 * 60
LIVE_DB_MARKER = "data/lifesim.db"

DEFAULT_PORT = 0
LOCK_NAME = "prepare.lock"
# Test-only loopback tooling: this script is gated by LIFESIM_DEMO_TEST=1,
# binds loopback only and uses the scratch DB; the OIDC/session secret values
# used by --serve are fixed test fixtures for the loopback test IdP, never
# real credentials (production configs are refused before any write).

EXIT_REFUSED = 2
EXIT_INCOHERENT = 2


class Refusal(Exception):
    """Pre-write refusal carried to the CLI as a nonzero exit."""


class Incoherent(Exception):
    """Post-prepare coherence failure carried to the CLI as a nonzero exit."""


# ---------- refusal checks (no writes yet) ----------

def _require_env_gate() -> None:
    if os.environ.get("LIFESIM_DEMO_TEST") != "1":
        raise Refusal(
            "LIFESIM_DEMO_TEST=1 is required to prepare the demo test world"
        )


def _resolve_scratch(raw: str | None) -> Path:
    scratch = Path(raw).expanduser() if raw else DEFAULT_SCRATCH
    try:
        resolved = scratch.resolve()
    except OSError as exc:
        raise Refusal(f"scratch path is unusable: {exc}") from None
    parent = SCRATCH_PARENT.resolve()
    if not resolved.is_relative_to(parent):
        raise Refusal(
            f"scratch dir must stay inside {parent} (got {resolved})"
        )
    return resolved


def _resolve_db(scratch: Path, raw: str | None) -> Path:
    if raw:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = scratch / candidate
        try:
            resolved = candidate.resolve()
        except OSError as exc:
            raise Refusal(f"db path is unusable: {exc}") from None
    else:
        resolved = (scratch / "db" / "lifesim-test.db").resolve()
    if not resolved.is_relative_to(scratch):
        raise Refusal(
            f"db path must stay inside the scratch dir {scratch} (got {resolved})"
        )
    if resolved.suffix != ".db":
        raise Refusal("db path must end with .db")
    return resolved


def _resolve_config(raw: str) -> Path:
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = ROOT / candidate
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise Refusal(f"config path is unusable: {exc}") from None
    if not resolved.is_file():
        raise Refusal(f"config file not found: {raw}")
    return resolved


def _check_not_production_config(config_path: Path, settings) -> None:
    prod = (ROOT / "config" / "production.yaml").resolve()
    if config_path == prod or config_path.name.startswith("production"):
        raise Refusal(f"production config refused: {config_path}")
    if getattr(settings.api, "require_secret", False):
        raise Refusal("production-like config refused: api.require_secret=true")
    db_raw = str(settings.persistence.db_path)
    db_norm = db_raw.replace("\\", "/")
    if "data/lifesim.db" in db_norm and not db_norm.startswith("/tmp/"):
        raise Refusal(
            f"production-like config refused: live db_path {db_raw}"
        )
    if settings.api.oidc is not None and settings.api.enabled and (
        getattr(settings.api, "cookie_secure", False)
    ):
        raise Refusal("production-like config refused: cookie_secure=true")
    live_id = settings.world.world_id
    if live_id in LIVE_WORLD_IDS:
        # Default config carries the live world id; that is expected as a
        # base template — only an *override* to a live id is refused below.
        pass


def _validate_world_id(raw: str | None, settings) -> str:
    if raw is None:
        return TEST_WORLD_ID
    if raw in LIVE_WORLD_IDS:
        raise Refusal(f"live world id refused: {raw}")
    if raw != TEST_WORLD_ID:
        raise Refusal(
            f"only the dedicated test world id {TEST_WORLD_ID!r} is allowed "
            f"(got {raw!r})"
        )
    if raw == settings.world.world_id and raw in LIVE_WORLD_IDS:
        raise Refusal(f"live world id refused: {raw}")
    return raw


def _check_db_identity(db_path: Path, world_id: str) -> bool:
    """Return True when the DB exists with the test-world identity, False when
    it is fresh/empty. A non-empty foreign DB raises Refusal (no writes)."""
    if not db_path.exists():
        return False
    if db_path.is_dir():
        raise Refusal(f"db path is a directory: {db_path}")
    if db_path.stat().st_size == 0:
        return False
    try:
        conn = sqlite3.connect(
            f"file:{db_path}?mode=ro", uri=True, timeout=2.0
        )
    except sqlite3.Error as exc:
        raise Refusal(f"existing db is unreadable (foreign): {exc}") from None
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "worlds" not in tables or "world_clock" not in tables:
            raise Refusal(
                f"existing db has no lifesim schema (foreign): {db_path}"
            )
        worlds = conn.execute("SELECT id, seed FROM worlds").fetchall()
        if len(worlds) != 1 or worlds[0][0] != world_id:
            raise Refusal(
                f"existing db carries a foreign world identity: {worlds!r}"
            )
        if int(worlds[0][1]) != TEST_SEED:
            raise Refusal(
                f"existing db seed mismatch: {worlds[0][1]!r} != {TEST_SEED}"
            )
    except sqlite3.Error as exc:
        raise Refusal(f"existing db identity check failed (foreign): {exc}") from None
    finally:
        conn.close()
    return True


# ---------- settings ----------

def _test_settings(config_path: Path, db_path: Path, scratch: Path, world_id: str):
    from app.config.config import load_config

    base = load_config(str(config_path))
    return base.model_copy(update={
        "world": base.world.model_copy(update={
            "world_id": world_id,
            "live_tick_enabled": False,
        }),
        "persistence": base.persistence.model_copy(update={
            "db_path": str(db_path),
            "snapshot_dir": str(scratch / "snapshots"),
        }),
        "visual": base.visual.model_copy(update={
            "enabled": False,
            "observations_enabled": False,
        }),
        "llm": base.llm.model_copy(update={"enabled": False}),
    })


def _serve_settings(base_settings, *, app_url: str, issuer: str, client_id: str,
                    required_group: str, secret_env: str):
    from app.config.config import OidcConfig

    port = int(app_url.rsplit(":", 1)[1])
    return base_settings.model_copy(update={
        "api": base_settings.api.model_copy(update={
            "enabled": True,
            "host": "127.0.0.1",
            "port": port,
            "cookie_secure": False,
            "docs": False,
            "require_secret": False,
            "secret_env": "LIFESIM_DEMO_SECRET",
            "oidc": OidcConfig(
                issuer=issuer,
                client_id=client_id,
                callback_url=f"{app_url}/auth/callback",
                required_group=required_group,
                client_secret_env=secret_env,
            ),
        }),
        "admin": base_settings.admin.model_copy(update={
            "max_players": 0,
            "rate_limit_enabled": True,
            "global_rpm": 6000,
            "auth_rpm": 120,
        }),
    })


# ---------- lock ----------

class _FileLock:
    def __init__(self, path: Path, timeout_s: float = 30.0) -> None:
        self.path = path
        self.timeout_s = timeout_s
        self._fd = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o644)
        deadline = time.monotonic() + self.timeout_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._fd = fd
                return self
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise Refusal(
                        f"another preparation holds the lock ({self.path})"
                    ) from None
                time.sleep(0.05)

    def __exit__(self, exc_type, exc, tb):
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        return False


# ---------- preparation ----------

def _fresh_create(settings, world_id: str, db_path: Path) -> None:
    from sqlalchemy.orm import sessionmaker

    from app.api import command_receipts
    from app.db.models import WorldClock, bootstrap, create_engine_factory
    from app.simulation.engine import (
        ensure_entry_segment,
        ensure_exila,
        ensure_offer_facts,
    )
    from app.world.seed_world import seed_world

    engine = create_engine_factory(settings)
    bootstrap(engine, settings, seed=TEST_SEED)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        with command_receipts.writer_txn(session):
            seed_world(session, settings, world_id)
            clock = (
                session.query(WorldClock)
                .filter_by(world_id=world_id)
                .first()
            )
            clock.game_timestamp = MORNING_GAME_TS
            clock.is_paused = False
            session.add(clock)
            ensure_offer_facts(session, world_id, timestamp=MORNING_GAME_TS)
            ensure_entry_segment(session, world_id)
            ensure_exila(session, world_id, timestamp=MORNING_GAME_TS)
            session.commit()
    engine.dispose()


def _validate_identity(settings, world_id: str) -> int:
    """Read-only identity validation for repeat preparation."""
    from sqlalchemy.orm import sessionmaker

    from app.db.models import (
        World,
        WorldClock,
        create_engine_factory,
    )

    engine = create_engine_factory(settings)
    try:
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        with factory() as session:
            world = session.get(World, world_id)
            if world is None:
                raise Refusal(
                    f"existing db has no test world {world_id!r}"
                )
            if int(world.seed) != TEST_SEED:
                raise Refusal(
                    f"existing db seed mismatch: {world.seed} != {TEST_SEED}"
                )
            clock = (
                session.query(WorldClock)
                .filter_by(world_id=world_id)
                .first()
            )
            if clock is None:
                raise Refusal("existing db has no world clock row")
            return int(clock.game_timestamp)
    finally:
        engine.dispose()


def _repeat_ensure(settings, world_id: str, clock_ts: int) -> None:
    """Ensure missing structural facts ONLY — never reset existing state."""
    from sqlalchemy.orm import sessionmaker

    from app.api import command_receipts
    from app.db.models import create_engine_factory
    from app.simulation.engine import (
        _find_exila,
        ensure_entry_segment,
        ensure_exila,
        ensure_offer_facts,
    )

    engine = create_engine_factory(settings)
    try:
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        with factory() as session:
            with command_receipts.writer_txn(session):
                ensure_offer_facts(session, world_id, timestamp=clock_ts)
                ensure_entry_segment(session, world_id)
                if _find_exila(session, world_id) is None:
                    ensure_exila(session, world_id, timestamp=clock_ts)
                session.commit()
    finally:
        engine.dispose()


def _summarize(settings, world_id: str) -> dict:
    from sqlalchemy.orm import sessionmaker

    from app.db.models import (
        Character,
        CharacterHealth,
        CharacterNeeds,
        Location,
        LocationLink,
        World,
        WorldClock,
        WorldCreature,
        WorldObject,
        create_engine_factory,
    )
    from app.simulation.engine import (
        EXILA_KIND,
        SCHEDULE_BOUNDARY_HOURS,
        _anna_identity_ok,
        _is_offer_crate,
        crate_day_of,
        crate_metadata,
        find_offer_anna,
        find_offer_crate,
    )
    from app.world.seed_world import find_path

    problems: list[str] = []
    engine = create_engine_factory(settings)
    try:
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        with factory() as session:
            world = session.get(World, world_id)
            clock = (
                session.query(WorldClock)
                .filter_by(world_id=world_id)
                .first()
            )
            game_ts = int(clock.game_timestamp) if clock is not None else -1
            if world is None:
                problems.append("world row missing")
            elif int(world.seed) != TEST_SEED:
                problems.append(f"world seed {world.seed} != {TEST_SEED}")

            by_type: dict[str, list] = {}
            for loc in (
                session.query(Location)
                .filter_by(world_id=world_id)
                .order_by(Location.id)
                .all()
            ):
                by_type.setdefault(loc.type, []).append(loc)
            ids: dict[str, int | None] = {}
            for loc_type in ("settlement", "pier", "garden", "trail", "station"):
                rows = by_type.get(loc_type, [])
                if len(rows) != 1:
                    problems.append(
                        f"{loc_type} locations count {len(rows)} != 1"
                    )
                    ids[loc_type] = rows[0].id if rows else None
                else:
                    ids[loc_type] = rows[0].id
            total_locations = sum(len(v) for v in by_type.values())

            def _has_link(a: int | None, b: int | None) -> bool:
                if a is None or b is None:
                    return False
                return (
                    session.query(LocationLink)
                    .filter_by(world_id=world_id, from_location_id=a,
                               to_location_id=b)
                    .first()
                    is not None
                )

            chain = ("settlement", "garden", "trail", "station", "pier")
            legs = {}
            for a, b in zip(chain, chain[1:]):
                legs[f"{a}->{b}"] = _has_link(ids[a], ids[b])
            shortcut_forward = _has_link(ids["settlement"], ids["pier"])
            shortcut_back = _has_link(ids["pier"], ids["settlement"])
            for name, ok in legs.items():
                if not ok:
                    problems.append(f"missing link {name}")
            if not shortcut_forward:
                problems.append("missing shortcut settlement->pier")
            if not shortcut_back:
                problems.append("missing shortcut pier->settlement")
            path_ids, path_minutes = (None, None)
            if ids["settlement"] is not None and ids["pier"] is not None:
                path_ids, path_minutes = find_path(
                    session, world_id, ids["settlement"], ids["pier"]
                )
            if path_ids is None:
                problems.append("settlement and pier are not connected")
            route_reachability = {
                "points": list(chain),
                "links": legs,
                "shortcut": shortcut_forward and shortcut_back,
                "bfs_reachable": path_ids is not None,
                "bfs_minutes": path_minutes,
                "complete": bool(
                    all(legs.values()) and shortcut_forward and shortcut_back
                    and path_ids is not None
                ),
            }

            anna = find_offer_anna(session, world_id)
            anna_ok = bool(
                _anna_identity_ok(anna, world_id)
                and anna is not None
                and ids["pier"] is not None
                and anna.location_id == ids["pier"]
                and session.get(CharacterNeeds, anna.id) is not None
                and session.get(CharacterHealth, anna.id) is not None
            )
            if not anna_ok:
                problems.append("anna identity/location/needs incoherent")
            anna_summary = {
                "present": anna_ok,
                "id": anna.id if anna is not None else None,
                "location_id": anna.location_id if anna is not None else None,
                "alive": bool(anna.alive) if anna is not None else False,
                "potentially_available_now": game_ts % 1440 < 1080,
                "help_cutoff_minute": 1080,
            }

            crates = [
                obj
                for obj in (
                    session.query(WorldObject)
                    .filter_by(world_id=world_id)
                    .order_by(WorldObject.id)
                    .all()
                )
                if _is_offer_crate(obj)
            ]
            # #489 D1: one crate per voyage day — historical day crates
            # legitimately accumulate; coherence counts only the live
            # crate for the prepared day (an unversioned legacy marker
            # still counts as today's cargo until adopted/stamped).
            prepared_day = game_ts // 1440 if game_ts >= 0 else -1
            crate_count = sum(
                1 for obj in crates
                if crate_day_of(obj) == prepared_day
                or "version" not in crate_metadata(obj)
            )
            crate_ok = bool(
                find_offer_crate(session, world_id, ids["pier"]) is not None
                and crate_count == 1
            )
            if not crate_ok:
                problems.append(
                    f"offer crate incoherent (count={crate_count})"
                )

            creatures = (
                session.query(WorldCreature)
                .filter_by(world_id=world_id, kind=EXILA_KIND)
                .all()
            )
            exila_state = None
            if len(creatures) != 1:
                problems.append(f"exila creatures count {len(creatures)} != 1")
            else:
                exila_state = creatures[0].state
                if creatures[0].location_id is None and \
                        exila_state != "boat_away":
                    problems.append("exila location missing outside boat_away")

            heroes = (
                session.query(Character)
                .filter(
                    Character.world_id == world_id,
                    Character.user_id.isnot(None),
                )
                .count()
            )

            now_minute = game_ts % 1440
            next_exila = None
            today = game_ts // 1440
            boundaries = sorted(
                day * 1440 + hour * 60
                for day in (today, today + 1)
                for hour in SCHEDULE_BOUNDARY_HOURS
            )
            next_exila = next((b for b in boundaries if b > game_ts), None)
            summary = {
                "world_id": world_id,
                "seed": int(world.seed) if world is not None else None,
                "game_ts": game_ts,
                "heroes": int(heroes),
                "locations": {"total": total_locations, **ids},
                "anna": anna_summary,
                "exila_state": exila_state,
                "crate_count": int(crate_count),
                "route_reachability": route_reachability,
                "readiness": False,
                "problems": problems,
                "help_cutoff_passed": now_minute >= 1080,
                "next_exila_boundary": next_exila,
            }
            if problems:
                raise Incoherent("; ".join(problems))
            summary["readiness"] = True
            return summary
    finally:
        engine.dispose()


def prepare(
    *,
    config_path: str = "config/default.yaml",
    scratch_dir: str | None = None,
    db_path: str | None = None,
    world_id: str | None = None,
    lock_timeout_s: float = 30.0,
) -> dict:
    """Validate + prepare the demo test world; returns the JSON summary."""
    _require_env_gate()
    resolved_config = _resolve_config(config_path)
    from app.config.config import load_config

    raw_settings = load_config(str(resolved_config))
    _check_not_production_config(resolved_config, raw_settings)
    effective_world = _validate_world_id(world_id, raw_settings)
    scratch = _resolve_scratch(scratch_dir)
    resolved_db = _resolve_db(scratch, db_path)
    exists = _check_db_identity(resolved_db, effective_world)

    scratch.mkdir(parents=True, exist_ok=True)
    settings = _test_settings(
        resolved_config, resolved_db, scratch, effective_world
    )
    with _FileLock(scratch / LOCK_NAME, lock_timeout_s) as _lock:
        # Re-check identity under the lock (a concurrent writer may have
        # created the DB while we waited).
        exists = _check_db_identity(resolved_db, effective_world)
        if not exists:
            resolved_db.parent.mkdir(parents=True, exist_ok=True)
            _fresh_create(settings, effective_world, resolved_db)
            mode = "created"
        else:
            clock_ts = _validate_identity(settings, effective_world)
            _repeat_ensure(settings, effective_world, clock_ts)
            mode = "verified"
        summary = _summarize(settings, effective_world)
        summary["mode"] = mode
        summary["db_path"] = str(resolved_db)
        summary["scratch_dir"] = str(scratch)
        return summary


# ---------- --serve ----------

def _bind_loopback(port: int) -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", int(port)))
    sock.listen(64)
    bound = sock.getsockname()[1]
    return sock, bound


def serve(
    *,
    config_path: str = "config/default.yaml",
    scratch_dir: str | None = None,
    db_path: str | None = None,
    world_id: str | None = None,
    port: int = DEFAULT_PORT,
    lock_timeout_s: float = 30.0,
) -> dict:
    """Prepare, then serve app + test IdP on loopback; blocks until stopped."""
    summary = prepare(
        config_path=config_path, scratch_dir=scratch_dir, db_path=db_path,
        world_id=world_id, lock_timeout_s=lock_timeout_s,
    )
    resolved_config = _resolve_config(config_path)
    scratch = Path(summary["scratch_dir"])
    resolved_db = Path(summary["db_path"])
    effective_world = summary["world_id"]

    from test_idp import (
        DEFAULT_CLIENT_ID,
        DEFAULT_CLIENT_SECRET,
        DEFAULT_REQUIRED_GROUP,
        TestIdp,
    )

    listener, app_port = _bind_loopback(port)
    app_url = f"http://127.0.0.1:{app_port}"
    secret_env = "LIFESIM_DEMO_OIDC_CLIENT_SECRET"
    idp = TestIdp(
        client_id=DEFAULT_CLIENT_ID,
        client_secret=DEFAULT_CLIENT_SECRET,
        callback_url=f"{app_url}/auth/callback",
        required_group=DEFAULT_REQUIRED_GROUP,
    ).start()

    from sqlalchemy.orm import sessionmaker

    from app.api.app import create_app
    from app.db.models import create_engine_factory

    base = _test_settings(
        resolved_config, resolved_db, scratch, effective_world
    )
    settings = _serve_settings(
        base, app_url=app_url, issuer=idp.issuer,
        client_id=DEFAULT_CLIENT_ID, required_group=DEFAULT_REQUIRED_GROUP,
        secret_env=secret_env,
    )
    os.environ[secret_env] = idp.client_secret
    os.environ["LIFESIM_DEMO_SECRET"] = "lifesim-488-demo-session-secret"

    engine = create_engine_factory(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    app = create_app(settings, factory)

    import uvicorn

    server = uvicorn.Server(uvicorn.Config(
        app, lifespan="on", log_level="warning",
        timeout_graceful_shutdown=2, access_log=False,
    ))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [listener]}, daemon=True,
        name="lifesim-488-app",
    )
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    if not server.started:
        idp.stop()
        listener.close()
        raise RuntimeError("test app did not start")

    ready = {
        "app_url": app_url,
        "idp_url": idp.issuer,
        "world_id": summary["world_id"],
        "summary": summary,
    }
    (scratch / "serve.json").write_text(
        json.dumps(ready, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("LIFESIM_488_READY " + json.dumps(ready, ensure_ascii=False), flush=True)
    print(f"App: {app_url}", flush=True)
    print(f"IdP: {idp.issuer}", flush=True)
    print(
        "Normal OIDC link flow: open the App URL, press «Войти», pick "
        "alice or bob on the IdP page.", flush=True,
    )

    stop_event = threading.Event()

    def _handle(signum, frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)
    try:
        while not stop_event.wait(0.25):
            if not thread.is_alive():
                break
    except KeyboardInterrupt:
        pass
    finally:
        server.should_exit = True
        thread.join(timeout=8)
        idp.stop()
        try:
            listener.close()
        except OSError:
            pass
        engine.dispose()
    return ready


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="#488 demo-entry test world preparation"
    )
    parser.add_argument("--config", default="config/default.yaml")
    parser.add_argument("--scratch-dir", default=None)
    parser.add_argument("--db", default=None)
    parser.add_argument("--world-id", default=None)
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--lock-timeout", type=float, default=30.0)
    args = parser.parse_args(argv)
    try:
        if args.serve:
            serve(
                config_path=args.config, scratch_dir=args.scratch_dir,
                db_path=args.db, world_id=args.world_id, port=args.port,
                lock_timeout_s=args.lock_timeout,
            )
            return 0
        summary = prepare(
            config_path=args.config, scratch_dir=args.scratch_dir,
            db_path=args.db, world_id=args.world_id,
            lock_timeout_s=args.lock_timeout,
        )
        print(json.dumps(summary, ensure_ascii=False), flush=True)
        return 0 if summary.get("readiness") else EXIT_INCOHERENT
    except (Refusal, Incoherent) as exc:
        print(json.dumps({"readiness": False, "refused": str(exc)},
                         ensure_ascii=False), flush=True)
        print(f"prepare_test_world refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(json.dumps({"readiness": False, "error": str(exc)},
                         ensure_ascii=False), flush=True)
        print(f"prepare_test_world failed: {exc}", file=sys.stderr)
        return EXIT_INCOHERENT


if __name__ == "__main__":
    raise SystemExit(main())
