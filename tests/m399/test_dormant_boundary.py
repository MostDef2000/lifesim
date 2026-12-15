"""#399 PR2 — presence storage stays dormant outside its additive package."""

from __future__ import annotations

import ast
import re
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker
from tests.m399 import test_writer_inventory as writer_inventory

from app.api.app import create_app
from app.config.config import WorldConfig
from app.presence import backfill as backfill_module
from app.presence import lease as lease_module

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BACKEND = _REPO_ROOT / "backend" / "app"
_APP = _BACKEND / "api" / "app.py"
_TICKER = _BACKEND / "api" / "ticker.py"
_ARBITER = _BACKEND / "actions" / "arbiter.py"
_LIFECYCLE = _BACKEND / "actions" / "lifecycle.py"
_AI_WORKER = _BACKEND / "ai" / "worker.py"
_NPC_TRIPS = _BACKEND / "external" / "npc_trips.py"
_PRESENCE_ROUTES = _BACKEND / "api" / "presence_routes.py"
_HEALTH = _BACKEND / "characters" / "health.py"
_WEB_APP = _BACKEND / "web" / "app.js"
_WEB_STYLE = _BACKEND / "web" / "style.css"
_RUNTIME_WIRING_FILES = {
    _APP,
    _TICKER,
    _ARBITER,
    _LIFECYCLE,
    _AI_WORKER,
    _NPC_TRIPS,
    _PRESENCE_ROUTES,
    _HEALTH,
    _WEB_APP,
    _WEB_STYLE,
}
_PRESENCE_DIR = _BACKEND / "presence"
_MODELS = _BACKEND / "db" / "models.py"
_ADDITIVE_MODELS = {
    "CharacterPresence",
    "CharacterPresenceParticipant",
    "CharacterPresenceEvent",
    "CharacterTaskAuthority",
    "CharacterCommandReceipt",
}
_PRESENCE_TABLES = (
    "character_presence",
    "character_presence_participants",
    "character_presence_events",
    "character_task_authority",
    "character_command_receipts",
)
_REFERENCE = re.compile(
    r"app\.presence|CharacterPresence\w*|character_presence\w*|"
    r"CharacterTaskAuthority|CharacterCommandReceipt|"
    r"character_task_authority|character_command_receipts"
)
_WIRING = re.compile(r"\b(?:heartbeat|lease|authority_epoch|runtime_generation)\b")
_CONFIG_READ = re.compile(
    r"(?:settings|config)\s*\.\s*\w*(?:presence|lease|heartbeat)\w*|"
    r"getattr\([^\n]*(?:presence|lease|heartbeat)",
    re.IGNORECASE,
)
_CLIENT_WIRING = re.compile(
    r"app\.presence|CharacterPresence\w*|character_presence\w*|"
    r"/presence|/heartbeat|\blease\b|authority_epoch|runtime_generation",
    re.IGNORECASE,
)
_CONFIG_FLAG = re.compile(
    r"\b(?:presence|heartbeat|lease|authority_epoch|runtime_generation)\b",
    re.IGNORECASE,
)
_ROUTE = re.compile(r"(?:^|/)(?:presence|heartbeat|lease)(?:/|$)", re.IGNORECASE)
_STATE_WIRING = re.compile(r"presence|heartbeat|lease|authority", re.IGNORECASE)


def _additive_model_lines():
    tree = ast.parse(_MODELS.read_text(encoding="utf-8"))
    found = {
        node.name: (node.lineno, node.end_lineno)
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name in _ADDITIVE_MODELS
    }
    assert set(found) == _ADDITIVE_MODELS
    return found.values()


def _account_deletion_cleanup_spans():
    tree = ast.parse(_APP.read_text(encoding="utf-8"))
    cleanup_functions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "_delete_user_cascade"
    ]
    assert len(cleanup_functions) == 1
    spans: dict[int, set[tuple[int, int]]] = {}

    def allow(node):
        assert node.end_lineno == node.lineno
        spans.setdefault(node.lineno, set()).add((node.col_offset, node.end_col_offset))

    for node in ast.walk(cleanup_functions[0]):
        if isinstance(node, ast.ImportFrom) and node.module == "app.db.models":
            for alias in node.names:
                if alias.name in _ADDITIVE_MODELS:
                    allow(alias)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "delete"
        ):
            queried_models = {
                call.args[0].id
                for call in ast.walk(node.func.value)
                if isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "query"
                and len(call.args) == 1
                and isinstance(call.args[0], ast.Name)
                and call.args[0].id in _ADDITIVE_MODELS
            }
            for name in ast.walk(node.func.value):
                if isinstance(name, ast.Name) and name.id in queried_models:
                    allow(name)
    return spans


def _mask_cleanup_references(line, spans):
    encoded = line.encode("utf-8")
    for start, end in sorted(spans, reverse=True):
        start = len(encoded[:start].decode("utf-8"))
        end = len(encoded[:end].decode("utf-8"))
        line = line[:start] + " " * (end - start) + line[end:]
    return line


def _outside_presence_files():
    for path in sorted(_BACKEND.rglob("*.py")):
        if _PRESENCE_DIR in path.parents:
            continue
        yield path


def _scan_outside_dormant(
    pattern, *, client=False, allow_runtime_wiring=False, allow_files=frozenset(),
):
    additive_lines = list(_additive_model_lines())
    cleanup_spans = _account_deletion_cleanup_spans()
    violations = []
    for path in _outside_presence_files():
        if allow_runtime_wiring and path in _RUNTIME_WIRING_FILES:
            continue
        if path in allow_files:
            continue
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if path == _MODELS and any(start <= line_no <= end for start, end in additive_lines):
                continue
            scan_line = line
            if path == _APP:
                scan_line = _mask_cleanup_references(line, cleanup_spans.get(line_no, ()))
            if pattern.search(scan_line):
                violations.append(f"{path.relative_to(_REPO_ROOT)}:{line_no}: {line.strip()}")
    if client:
        for path in sorted((_BACKEND / "web").rglob("*")):
            text_suffixes = {".css", ".html", ".js", ".jsx", ".ts", ".tsx"}
            if not path.is_file() or path.suffix not in text_suffixes:
                continue
            if allow_runtime_wiring and path in _RUNTIME_WIRING_FILES:
                continue
            for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    violations.append(
                        f"{path.relative_to(_REPO_ROOT)}:{line_no}: {line.strip()}"
                    )
    return violations


def test_presence_references_are_confined_to_package_models_and_runtime_seams():
    assert _scan_outside_dormant(_REFERENCE, allow_runtime_wiring=True) == []


def test_no_presence_wiring_exists_outside_flag_gated_runtime_seams():
    # #400 W2-A: ``CharacterWish.authority_epoch`` is a plain schema column in
    # models.py, not presence wiring. The per-file allowance is scoped to this
    # test's wiring scans only: reference confinement still covers models.py.
    assert _scan_outside_dormant(
        _WIRING, allow_runtime_wiring=True, allow_files={_MODELS},
    ) == []
    assert _scan_outside_dormant(_CONFIG_READ, allow_runtime_wiring=True) == []
    assert _scan_outside_dormant(
        _CLIENT_WIRING,
        client=True,
        allow_runtime_wiring=True,
        allow_files={_MODELS},
    ) == []


def test_create_app_registers_no_presence_routes_or_state(default_settings, db_engine):
    factory = sessionmaker(bind=db_engine, expire_on_commit=False)
    app = create_app(default_settings, factory)

    paths = [getattr(route, "path", "") for route in app.routes]
    assert not [path for path in paths if _ROUTE.search(path)]
    assert not [key for key in app.state._state if _STATE_WIRING.search(key)]

    client = TestClient(app)
    for path in ("/presence/join", "/presence/heartbeat", "/presence/leave"):
        assert client.post(path).status_code == 404


def test_config_defaults_presence_authority_off_without_yaml_override(default_settings):
    field = WorldConfig.model_fields.get("presence_authority_enabled")
    assert field is not None, "WorldConfig must declare presence_authority_enabled"
    assert field.default is False
    assert default_settings.world.presence_authority_enabled is False

    for path in sorted((_REPO_ROOT / "config").glob("*.yaml")):
        assert re.search(
            r"^\s*presence_authority_enabled\s*:", path.read_text(encoding="utf-8"), re.MULTILINE
        ) is None, f"{path.relative_to(_REPO_ROOT)} must rely on the default-off field"


def test_startup_never_invokes_backfill_or_lease(default_settings, db_engine, monkeypatch):
    settings = default_settings.model_copy(update={
        "world": default_settings.world.model_copy(update={"live_tick_enabled": False}),
    })
    factory = sessionmaker(bind=db_engine, expire_on_commit=False)
    calls = []

    def forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("dormant presence code was invoked during app startup")

    for name in (
        "join",
        "heartbeat",
        "leave",
        "expire",
        "revoke",
        "invalidate_runtime",
        "get_state",
        "put_receipt",
        "get_receipt",
        "serialized",
    ):
        monkeypatch.setattr(lease_module, name, forbidden)
    for name in ("_ensure_schema", "backfill", "main"):
        monkeypatch.setattr(backfill_module, name, forbidden)

    app = create_app(settings, factory)
    with TestClient(app):
        pass

    assert calls == []
    with factory() as session:
        assert all(
            session.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one() == 0
            for table in _PRESENCE_TABLES
        )


def test_writer_inventory_stays_exact_and_presence_adds_no_task_writer():
    hits = [
        hit
        for hit in writer_inventory.scan_root(writer_inventory._BACKEND)
        if not writer_inventory.is_ignored_status(hit)
    ]
    assert writer_inventory.unclassified(hits) == []
    observed = sorted((hit.kind, hit.path, hit.function) for hit in hits)
    expected = sorted(
        (kind, path, function) for kind, path, function, _ in writer_inventory.KNOWN_SITES
    )
    assert observed == expected
    assert not [hit for hit in hits if hit.path.startswith("presence/")]
