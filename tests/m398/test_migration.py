"""P03 — idempotent legacy backfill (031 R8/R9).

Uses the populated legacy fixture from ``fixture_db.py`` on a scratch SQLite
file. The oracle is the observable DB state: derived axes, unchanged original
traits/biography/history, and byte-identical dumps after a second run.
"""
import subprocess
import sys

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.characters.personality import (
    backfill_legacy_personality,
    derive_axes_from_traits,
)
from app.db.models import CharacterPersonality
from tests.m398.conftest import ROOT
from tests.m398.fixture_db import build_legacy_db

TABLES = (
    "character_personality", "character_traits", "characters",
    "character_profiles", "world_events",
)


def _session(path):
    engine = create_engine(f"sqlite:///{path}")
    return engine, sessionmaker(bind=engine)


def _dump(factory):
    with factory() as session:
        return {
            table: [tuple(row) for row in session.execute(
                text(f"SELECT * FROM {table} ORDER BY 1"))]
            for table in TABLES
        }


def _snapshot(factory, cid):
    with factory() as session:
        row = session.get(CharacterPersonality, cid)
        assert row is not None
        return {
            "axes": (row.sociability, row.openness, row.organization, row.ambition),
            "interests": list(row.interests or []),
            "source": row.source,
            "source_preset_id": row.source_preset_id,
            "revision": row.revision,
            "schema_version": row.schema_version,
            "rules_version": row.rules_version,
        }


@pytest.mark.parametrize("traits,expected", [
    ({"sociability": 30, "curiosity": -20, "discipline": 80},
     {"sociability": 65, "openness": 40, "organization": 90, "ambition": 50}),
    ({"sociability": -100, "curiosity": 100, "discipline": 0},
     {"sociability": 0, "openness": 100, "organization": 50, "ambition": 50}),
    ({"sociability": 0, "curiosity": 0, "discipline": 0},
     {"sociability": 50, "openness": 50, "organization": 50, "ambition": 50}),
    ({"sociability": 100, "curiosity": 100, "discipline": 100},
     {"sociability": 100, "openness": 100, "organization": 100, "ambition": 50}),
])
def test_derive_axes_formulas(traits, expected):
    assert derive_axes_from_traits(traits) == expected


@pytest.mark.parametrize("value", [None, True, False, 50.0, "50", -101, 101, 999])
def test_unknown_or_invalid_trait_becomes_neutral(value):
    axes = derive_axes_from_traits({
        "sociability": value, "curiosity": value, "discipline": value})
    assert axes == {"sociability": 50, "openness": 50,
                    "organization": 50, "ambition": 50}


def test_missing_trait_becomes_neutral():
    assert derive_axes_from_traits({}) == {
        "sociability": 50, "openness": 50, "organization": 50, "ambition": 50}


def test_backfill_preserves_originals_and_is_idempotent(tmp_path):
    path = build_legacy_db(tmp_path / "legacy.db")
    engine, factory = _session(path)
    try:
        before = _dump(factory)
        with factory() as session:
            report = backfill_legacy_personality(session, apply=True)
            session.commit()
        assert report == {"scanned": 3, "inserted": 3, "skipped": 0, "invalid": 1}

        assert _snapshot(factory, "leg_0001") == {
            "axes": (65, 40, 90, 50), "interests": [], "source": "import",
            "source_preset_id": None, "revision": 1,
            "schema_version": 1, "rules_version": 1,
        }
        assert _snapshot(factory, "leg_0002")["axes"] == (0, 100, 50, 50)
        assert _snapshot(factory, "leg_0003")["axes"] == (50, 50, 50, 50)

        after_first = _dump(factory)
        for table in ("character_traits", "characters", "character_profiles",
                      "world_events"):
            assert after_first[table] == before[table], table

        with factory() as session:
            second = backfill_legacy_personality(session, apply=True)
            session.commit()
        assert second == {"scanned": 0, "inserted": 0, "skipped": 3, "invalid": 0}
        assert _dump(factory) == after_first
    finally:
        engine.dispose()


def test_dry_run_writes_nothing(tmp_path):
    path = build_legacy_db(tmp_path / "dry.db")
    engine, factory = _session(path)
    try:
        before = _dump(factory)
        with factory() as session:
            report = backfill_legacy_personality(session, apply=False)
            session.commit()
        assert report["scanned"] == 3
        assert report["inserted"] == 0
        assert report["invalid"] == 1
        assert _dump(factory) == before
    finally:
        engine.dispose()


def test_empty_database(tmp_path):
    path = build_legacy_db(tmp_path / "empty.db", characters=[])
    engine, factory = _session(path)
    try:
        with factory() as session:
            report = backfill_legacy_personality(session, apply=True)
            session.commit()
        assert report == {"scanned": 0, "inserted": 0, "skipped": 0, "invalid": 0}
        with factory() as session:
            assert session.query(CharacterPersonality).count() == 0
    finally:
        engine.dispose()


def test_existing_snapshot_not_overwritten(tmp_path):
    path = build_legacy_db(tmp_path / "existing.db")
    engine, factory = _session(path)
    try:
        with factory() as session:
            session.add(CharacterPersonality(
                character_id="leg_0001", schema_version=1,
                sociability=7, openness=8, organization=9, ambition=10,
                interests=["sport"], source="custom", source_preset_id=None,
                model_version=1, rules_version=1, revision=9,
                created_at=0, updated_at=0))
            session.commit()
        before = _snapshot(factory, "leg_0001")
        with factory() as session:
            report = backfill_legacy_personality(session, apply=True)
            session.commit()
        assert report == {"scanned": 2, "inserted": 2, "skipped": 1, "invalid": 1}
        assert _snapshot(factory, "leg_0001") == before
        assert _snapshot(factory, "leg_0002")["axes"] == (0, 100, 50, 50)
    finally:
        engine.dispose()


def test_cli_backfill_twice_is_idempotent(tmp_path):
    path = build_legacy_db(tmp_path / "cli.db")

    def run(*args):
        return subprocess.run(
            [sys.executable, "-m", "app.characters.personality", "backfill",
             "--db", str(path), *args],
            cwd=ROOT, capture_output=True, text=True, check=True,
        ).stdout

    dry = run("--dry-run")
    assert "scanned=3 inserted=0 skipped=0 invalid=1" in dry
    first = run("--apply")
    assert "scanned=3 inserted=3 skipped=0 invalid=1" in first
    engine, factory = _session(path)
    try:
        after_first = _dump(factory)
    finally:
        engine.dispose()
    second = run("--apply")
    assert "scanned=0 inserted=0 skipped=3 invalid=0" in second
    engine, factory = _session(path)
    try:
        assert _dump(factory) == after_first
    finally:
        engine.dispose()
