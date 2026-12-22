"""#399 PR1 — executable writer/mutator inventory.

Static companion of ``specs/032-presence-authority/spec.md`` (§5 «Инвентарь
писателей») and ``plan.md`` PR1. It freezes every *direct* ``CharacterTask``
constructor and every task-status mutation in ``backend/app/**/*.py`` against an
explicit inventory, so a new writer cannot appear in the tree without a
deliberate inventory update and a review of the authority contract.

What this proves (and only this):

* the four frozen line patterns plus the AST-recognized bulk ORM delete find
  exactly the fourteen known sites;
* every direct constructor declares ``status=`` and ``source=`` explicitly;
* the observed status literals match the contract table, including the legacy
  ``STARTED`` wrote by ``ai/worker.py`` (normalization gap recorded in the
  spec);
* the indirect mutators named in the contract (market, wear, messages,
  romance/partnership, desire, validator, preview) contain no direct
  ``CharacterTask`` write.

Limitations (deliberate, not defects):

* text scan of four frozen line patterns plus an AST scan for the exact
  ``query(CharacterTask)...delete(...)`` ORM shape — status assignment is
  scanned on ANY variable in task-related modules, with an explicit ignore
  list for known non-task domain statuses (goal/request/offer/desire); raw SQL
  writing ``character_tasks`` in another shape, aliased/indirect bulk deletes,
  ORM ``@event.listens_for`` hooks, ``getattr``/``setattr`` writes, and modules
  outside ``backend/app`` (tests, scripts, migrations) are *not* covered;
* it does not prove transaction fencing, exactly-once behaviour, or runtime
  safety — those belong to PR2/PR3 implementation;
* it says nothing about ``CharacterGoal``/``CharacterDesire``/market/wear
  *state* writes except that they do not construct tasks directly.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BACKEND = _REPO_ROOT / "backend" / "app"

# Frozen line-pattern set. Any new shape of a task write needs a contract
# review before it is added here (PR1 plan §4, limitation note above).
_PATTERNS = {
    # A direct constructor: ``CharacterTask(`` (not the model class header).
    "CTOR": re.compile(r"(?<!\bclass )\bCharacterTask\s*\("),
    # Status assignment on ANY variable in task-related modules. Known
    # non-task domain statuses (goal/request/offer/desire) are explicitly
    # ignored below; a new variable name therefore cannot evade the scan.
    "ASSIGN": re.compile(r"\b\w+\.status\s*=\s*[\"']"),
    # Bulk ORM update (``.update({"status": ...})``).
    "BULK": re.compile(r"\.update\(\s*\{[^}]*[\"']status[\"']"),
    # Raw SQL / alternate insert shapes — empty today, kept so a new shape
    # cannot slip through silently once introduced.
    "RAW": re.compile(r"UPDATE\s+character_tasks|insert\(\s*CharacterTask\b"),
}

# kind, path (relative to backend/app), enclosing function, classification
KNOWN_SITES: tuple[tuple[str, str, str, str], ...] = (
    ("CTOR", "actions/lifecycle.py", "enqueue_task",
     "planned enqueue for player/need/goal/utility/ai sources (single gate)"),
    ("CTOR", "ai/worker.py", "_apply_decision",
     "AI worker STARTED (legacy status, bypasses enqueue — normalization gap)"),
    ("CTOR", "api/app.py", "build_construct",
     "POST /build planned CONSTRUCT (source=player, bypasses arbiter)"),
    ("CTOR", "external/npc_trips.py", "run_npc_trip_phase",
     "TRAVEL_EXTERNAL planned for NPCs (source=utility)"),
    ("ASSIGN", "actions/lifecycle.py", "activate", "planned -> active"),
    ("ASSIGN", "actions/lifecycle.py", "complete_task", "active -> completed"),
    ("ASSIGN", "actions/lifecycle.py", "fail_task",
     "active -> failed (also reached by IDLE preemption)"),
    ("ASSIGN", "actions/lifecycle.py", "_cancel_planned_task",
     "planned -> cancelled for dependency-chain settlement"),
    ("ASSIGN", "actions/lifecycle.py", "interrupt_active_task",
     "player interrupt cancels active task with prorated restore"),
    ("ASSIGN", "api/app.py", "set_control",
     "legacy POST /characters/{cid}/control DIRECT cancellation"),
    ("ASSIGN", "api/app.py", "admin_cancel_task",
     "POST /admin/tasks/{id}/cancel terminal cancellation"),
    ("ASSIGN", "characters/health.py", "handle_death",
     "death: cancel all non-completed tasks"),
    ("BULK", "api/app.py", "admin_disable_user",
     "POST /admin/users/{id}/disable cancels planned/active tasks"),
    ("BULK_DELETE", "api/app.py", "_delete_user_cascade",
     "account deletion bulk task delete; OPEN: PR2 task-authority/presence FK "
     "child cleanup must be resolved before this delete is considered safe"),
)

# Indirect mutators named in the contract matrix: they must contain no direct
# task constructor or status write (they mutate their own domain tables).
NO_DIRECT_WRITER_MODULES: tuple[str, ...] = (
    "market/marketplace.py",
    "social/clothing.py",
    "social/messages.py",
    "social/consent.py",
    "desire/llm_interpret.py",
    "actions/validators.py",
    "visual/descriptor.py",
)

# Status literals the contract table allows, plus the legacy value PR2 must
# normalize. A change here is a contract change, not a refactor.
EXPECTED_STATUSES = {"planned", "active", "completed", "failed", "cancelled", "STARTED"}
CONSTRUCTOR_STATUSES = {"planned", "STARTED"}
LEGACY_STATUSES = {"STARTED"}

_STATUS_LITERAL = re.compile(r"status\s*=\s*[\"']([A-Za-z_]+)[\"']")
_ASSIGN_LITERAL = re.compile(r"\.status\s*=\s*[\"']([A-Za-z_]+)[\"']")
_BULK_LITERAL = re.compile(r"[\"']status[\"']\s*:\s*[\"']([A-Za-z_]+)[\"']")


# Explicit non-CharacterTask status writes in modules that also touch tasks.
# Anything not listed here is treated as a potential task writer and must be
# classified before merge.
IGNORED_STATUS_SITES: frozenset[tuple[str, str, str]] = frozenset({
    ("actions/lifecycle.py", "_convert_queued_goal", "goal"),
    ("actions/lifecycle.py", "_settle_goal_for_task", "goal"),
    ("ai/worker.py", "_process_request", "req"),
    ("api/app.py", "delete_desire", "row"),
    ("api/app.py", "post_desire", "current"),
    ("market/marketplace.py", "cancel_offer", "offer"),
    ("market/marketplace.py", "buy_offer", "offer"),
    ("crime/crime.py", "_witness_and_report", "crime"),
    ("crime/crime.py", "run_police_phase", "crime"),
})

_ASSIGN_VARIABLE = re.compile(r"\b(\w+)\.status\s*=\s*[\"']")


@dataclass(frozen=True)
class Hit:
    kind: str
    path: str
    function: str
    line_no: int
    line: str
    variable: str | None = None


def _enclosing_function(lines: list[str], index: int) -> str:
    """Nearest ``def`` whose indentation is smaller than the statement's.

    Indentation-aware so a nested helper (e.g. ``get_band`` inside
    ``complete_task``) does not capture the outer task mutation.
    """
    indent = len(lines[index]) - len(lines[index].lstrip())
    for j in range(index - 1, -1, -1):
        match = re.match(r"^(\s*)(?:async\s+)?def\s+(\w+)", lines[j])
        if match and len(match.group(1)) < indent:
            return match.group(2)
    return "<module>"


def _bulk_delete_hits(relpath: str, text: str, lines: list[str]) -> list[Hit]:
    """Find exact ``query(CharacterTask)...delete(...)`` ORM call chains."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []

    hits: list[Hit] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "delete"
        ):
            continue
        query = node.func.value
        while isinstance(query, ast.Call) and isinstance(query.func, ast.Attribute):
            if (
                query.func.attr == "query"
                and len(query.args) == 1
                and isinstance(query.args[0], ast.Name)
                and query.args[0].id == "CharacterTask"
            ):
                index = node.lineno - 1
                hits.append(Hit(
                    "BULK_DELETE", relpath,
                    _enclosing_function(lines, index), node.lineno,
                    lines[index].strip(),
                ))
                break
            query = query.func.value
    return hits


def scan_text(relpath: str, text: str) -> list[Hit]:
    """Find every frozen-pattern hit in one file (comment lines excluded)."""
    lines = text.splitlines()
    hits: list[Hit] = []
    for index, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        for kind, pattern in _PATTERNS.items():
            if pattern.search(line):
                variable = None
                if kind == "ASSIGN":
                    match = _ASSIGN_VARIABLE.search(line)
                    variable = match.group(1) if match else None
                hits.append(Hit(kind, relpath, _enclosing_function(lines, index),
                                index + 1, line.strip(), variable))
    hits.extend(_bulk_delete_hits(relpath, text, lines))
    return sorted(hits, key=lambda hit: hit.line_no)


def is_ignored_status(hit: Hit) -> bool:
    return (
        hit.kind == "ASSIGN"
        and (hit.path, hit.function, hit.variable) in IGNORED_STATUS_SITES
    )


def scan_root(root: Path) -> list[Hit]:
    hits: list[Hit] = []
    for path in sorted(root.rglob("*.py")):
        hits.extend(scan_text(path.relative_to(root).as_posix(),
                              path.read_text(encoding="utf-8")))
    return hits


def unclassified(hits: list[Hit]) -> list[Hit]:
    known = {(kind, path, function) for kind, path, function, _ in KNOWN_SITES}
    return [
        hit for hit in hits
        if not is_ignored_status(hit)
        and (hit.kind, hit.path, hit.function) not in known
    ]


def _call_text(lines: list[str], index: int, limit: int = 16) -> str:
    """Source of a constructor call, paren-balanced with a hard line cap."""
    depth = 0
    chunk: list[str] = []
    for offset, line in enumerate(lines[index:index + limit]):
        chunk.append(line)
        depth += line.count("(") - line.count(")")
        if offset > 0 or depth <= 0:
            if depth <= 0:
                break
    return "\n".join(chunk)


def test_inventory_is_exact():
    """Every hit is classified and every inventory entry is still present."""
    hits = [h for h in scan_root(_BACKEND) if not is_ignored_status(h)]
    observed = sorted((h.kind, h.path, h.function) for h in hits)
    expected = sorted((kind, path, function) for kind, path, function, _ in KNOWN_SITES)

    unknown = unclassified(hits)
    assert not unknown, (
        "new unclassified CharacterTask writer(s) found — update "
        "specs/032-presence-authority (inventory) before adding a writer:\n"
        + "\n".join(f"  {h.kind} {h.path}:{h.line_no} {h.function} :: {h.line}"
                    for h in unknown)
    )
    assert observed == expected, (
        "inventory drifted from specs/032-presence-authority/plan.md PR1:\n"
        f"  only in code: {sorted(set(observed) - set(expected))}\n"
        f"  only in inventory: {sorted(set(expected) - set(observed))}"
    )


def test_constructors_declare_status_and_source():
    """A direct constructor must state its status and source explicitly."""
    hits = [h for h in scan_root(_BACKEND) if h.kind == "CTOR"]
    assert hits, "expected CharacterTask constructors were not found"
    for hit in hits:
        source = (_BACKEND / hit.path).read_text(encoding="utf-8").splitlines()
        call = _call_text(source, hit.line_no - 1)
        assert _STATUS_LITERAL.search(call), (
            f"{hit.path}:{hit.line_no} ({hit.function}) must pass a literal "
            "status= to CharacterTask(...)"
        )
        assert re.search(r"\bsource\s*=", call), (
            f"{hit.path}:{hit.line_no} ({hit.function}) must pass source= so the "
            "writer is attributable in the authority audit"
        )


def test_status_literals_match_contract():
    """Statuses written by the tree match the contract table plus legacy STARTED."""
    constructors = [h for h in scan_root(_BACKEND) if h.kind == "CTOR"]
    ctor_statuses: dict[str, list[str]] = {}
    for hit in constructors:
        source = (_BACKEND / hit.path).read_text(encoding="utf-8").splitlines()
        match = _STATUS_LITERAL.search(_call_text(source, hit.line_no - 1))
        assert match, f"{hit.path}:{hit.line_no} has no literal status"
        ctor_statuses.setdefault(match.group(1), []).append(hit.path)

    assert set(ctor_statuses) == CONSTRUCTOR_STATUSES, (
        "constructor statuses changed; PR1 contract pins "
        f"{sorted(CONSTRUCTOR_STATUSES)}: {sorted(ctor_statuses)}"
    )

    assigned = set()
    for hit in scan_root(_BACKEND):
        if is_ignored_status(hit):
            continue
        if hit.kind == "ASSIGN":
            assigned |= set(_ASSIGN_LITERAL.findall(hit.line))
        elif hit.kind == "BULK":
            assigned |= set(_BULK_LITERAL.findall(hit.line))

    assert assigned == {"active", "completed", "failed", "cancelled"}, (
        f"task status transitions changed: {sorted(assigned)}"
    )
    assert set(ctor_statuses) | assigned == EXPECTED_STATUSES
    assert LEGACY_STATUSES <= set(ctor_statuses), (
        "legacy STARTED must stay visible until PR2 normalizes it"
    )


def test_indirect_modules_have_no_direct_writer():
    """Market/wear/messages/romance/desire/validator/preview write no task."""
    for relpath in NO_DIRECT_WRITER_MODULES:
        path = _BACKEND / relpath
        assert path.is_file(), f"inventory references missing module {relpath}"
        hits = [
            h for h in scan_text(relpath, path.read_text(encoding="utf-8"))
            if not is_ignored_status(h)
        ]
        assert not hits, (
            f"{relpath} now mutates CharacterTask directly "
            f"({[(h.kind, h.line_no) for h in hits]}); the contract matrix must "
            "be updated and the operation routed through the arbiter"
        )


def test_synthetic_unclassified_constructor_is_detected(tmp_path):
    """Self-test: the scanner itself catches a rogue writer on a temp tree."""
    rogue_root = tmp_path / "backend" / "app"
    rogue_root.mkdir(parents=True)
    (rogue_root / "rogue.py").write_text(
        "def rogue_path():\n"
        "    return CharacterTask(\n"
        "        character_id='c1', priority=0, task_type='IDLE',\n"
        "        status='active', source='player', parameters='{}', created_at=0,\n"
        "    )\n"
        "\n"
        "def rogue_status(task):\n"
        "    task.status = 'active'\n",
        encoding="utf-8",
    )

    hits = scan_root(rogue_root)
    detected = {(h.kind, h.path, h.function) for h in hits}
    assert ("CTOR", "rogue.py", "rogue_path") in detected
    assert ("ASSIGN", "rogue.py", "rogue_status") in detected
    assert len(unclassified(hits)) == 2, "synthetic rogue writers must be flagged"
