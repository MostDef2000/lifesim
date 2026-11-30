"""#399 PR3a — bulk CharacterTask deletes stay inside the writer inventory."""

from __future__ import annotations

from tests.m399 import test_writer_inventory as inventory


def test_account_delete_is_classified_with_open_child_cleanup_dependency():
    source = (inventory._BACKEND / "api" / "app.py").read_text(encoding="utf-8")
    hits = [
        hit
        for hit in inventory.scan_text("api/app.py", source)
        if hit.kind == "BULK_DELETE"
    ]

    assert len(hits) == 1, "account deletion must expose its task bulk delete"
    hit = hits[0]
    assert (hit.path, hit.function) == ("api/app.py", "_delete_user_cascade")
    assert inventory.unclassified([hit]) == []

    classification = next(
        note
        for kind, path, function, note in inventory.KNOWN_SITES
        if (kind, path, function) == (hit.kind, hit.path, hit.function)
    )
    assert "OPEN" in classification.upper()
    assert "PR2" in classification
    assert "child cleanup" in classification.lower()


def test_bulk_delete_classification_is_site_specific():
    source = (inventory._BACKEND / "api" / "app.py").read_text(encoding="utf-8")
    hit = next(
        hit
        for hit in inventory.scan_text("api/app.py", source)
        if hit.kind == "BULK_DELETE"
    )
    relocated = inventory.Hit(
        kind=hit.kind,
        path="api/rogue.py",
        function="rogue_bulk_delete",
        line_no=hit.line_no,
        line=hit.line,
    )

    assert inventory.unclassified([relocated]) == [relocated]


def test_synthetic_unclassified_bulk_delete_reports_path_function_and_line():
    source = (
        "def rogue_bulk_delete(session):\n"
        "    session.query(CharacterTask).filter(\n"
        "        CharacterTask.character_id == 'c1'\n"
        "    ).delete(synchronize_session=False)\n"
    )

    hits = inventory.scan_text("api/rogue.py", source)
    assert len(hits) == 1
    hit = hits[0]
    assert (hit.kind, hit.function, hit.line_no) == (
        "BULK_DELETE",
        "rogue_bulk_delete",
        2,
    )

    unknown = inventory.unclassified(hits)
    assert unknown == [hit]
    diagnostic = f"{hit.kind} {hit.path}:{hit.line_no} {hit.function} :: {hit.line}"
    assert diagnostic == (
        "BULK_DELETE api/rogue.py:2 rogue_bulk_delete :: "
        "session.query(CharacterTask).filter("
    )
