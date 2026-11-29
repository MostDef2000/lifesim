"""Adversarial regressions for the #398 validator HOLD findings.

Real HTTP + real SQLite. The two-session cases deliberately keep a stale
ORM snapshot alive while another session commits, then assert the observable
winner/loser outcome rather than a specific internal branch.
"""
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app.db.models import CharacterPersonality
from tests.m398.conftest import create_character
from tests.m398.fixture_db import build_legacy_db

ROOT = Path(__file__).resolve().parents[2]
AXES = ("sociability", "openness", "organization", "ambition")


def _axes(values):
    return dict(zip(AXES, values))


def _body(revision, *, sociability=10):
    return {
        "axes": _axes((sociability, 20, 30, 40)),
        "interests": ["music"],
        "revision": revision,
    }


def _override_db(api, session):
    api.app.dependency_overrides[api.app.state.db] = lambda: session


def _clear_override(api):
    api.app.dependency_overrides.pop(api.app.state.db, None)


def test_two_stale_sessions_only_one_revision_wins(api):
    cid = create_character(api)
    with api.factory() as first, api.factory() as second:
        stale = second.get(CharacterPersonality, cid)
        assert stale is not None and stale.revision == 1

        _override_db(api, first)
        try:
            won = api.client.patch(
                f"/characters/{cid}/personality", json=_body(1, sociability=10))
            assert won.status_code == 200, won.text
            assert won.json()["revision"] == 2
        finally:
            _clear_override(api)

        _override_db(api, second)
        try:
            lost = api.client.patch(
                f"/characters/{cid}/personality", json=_body(1, sociability=90))
            assert lost.status_code == 409, lost.text
            assert "revision" in lost.json()["detail"]
        finally:
            _clear_override(api)

    view = api.client.get(f"/characters/{cid}").json()["personality"]
    assert view["revision"] == 2
    assert view["axes"]["sociability"] == 10


def test_lazy_revision_zero_insert_has_one_winner(api):
    cid = create_character(api)
    with api.factory() as setup:
        setup.query(CharacterPersonality).filter_by(character_id=cid).delete()
        setup.commit()

    with api.factory() as first, api.factory() as second:
        _override_db(api, first)
        try:
            won = api.client.patch(
                f"/characters/{cid}/personality", json=_body(0, sociability=15))
            assert won.status_code == 200, won.text
            assert won.json()["revision"] == 1
        finally:
            _clear_override(api)

        _override_db(api, second)
        try:
            lost = api.client.patch(
                f"/characters/{cid}/personality", json=_body(0, sociability=85))
            assert lost.status_code == 409, lost.text
        finally:
            _clear_override(api)

    with api.factory() as session:
        rows = session.query(CharacterPersonality).filter_by(character_id=cid).all()
        assert len(rows) == 1
        assert rows[0].revision == 1
        assert rows[0].sociability == 15


def test_backfill_cli_creates_schema_on_pre_398_database(tmp_path):
    db_path = tmp_path / "legacy-pre398.db"
    build_legacy_db(db_path)
    with sqlite3.connect(db_path) as con:
        con.execute("DROP TABLE character_personality")
        con.execute("DROP TABLE character_personality_presets")

    def run(*args):
        result = subprocess.run(
            [sys.executable, "-m", "app.characters.personality", "backfill",
             "--db", str(db_path), *args],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
        return result

    dry = run("--dry-run")
    assert "schema ready" in dry.stderr
    assert "inserted=0" in dry.stdout
    first = run("--apply")
    assert "inserted=3" in first.stdout, first.stdout
    second = run("--apply")
    assert "inserted=0" in second.stdout, second.stdout

    with sqlite3.connect(db_path) as con:
        tables = {row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert "character_personality" in tables
        assert "character_personality_presets" in tables
        assert con.execute(
            "SELECT COUNT(*) FROM character_personality").fetchone()[0] == 3


def test_duplicate_preset_create_race_returns_409(api):
    with api.factory() as first, api.factory() as second:
        payload = {"name": "Гонка", "axes": _axes((50, 50, 50, 50))}
        _override_db(api, first)
        try:
            won = api.client.post("/personality/presets", json=payload)
            assert won.status_code == 201, won.text
        finally:
            _clear_override(api)

        _override_db(api, second)
        try:
            lost = api.client.post("/personality/presets", json=payload)
            assert lost.status_code == 409, lost.text
            assert "UNIQUE constraint" not in lost.text
        finally:
            _clear_override(api)

    assert len(api.client.get("/personality/presets").json()["custom"]) == 1


def test_duplicate_preset_rename_race_returns_409(api):
    first = api.client.post("/personality/presets", json={
        "name": "Первое", "axes": _axes((10, 20, 30, 40))}).json()
    second = api.client.post("/personality/presets", json={
        "name": "Второе", "axes": _axes((50, 60, 70, 80))}).json()

    with api.factory() as session_a, api.factory() as session_b:
        _override_db(api, session_a)
        try:
            won = api.client.patch(
                f"/personality/presets/{first['id']}", json={"name": "Общее"})
            assert won.status_code == 200, won.text
        finally:
            _clear_override(api)

        _override_db(api, session_b)
        try:
            lost = api.client.patch(
                f"/personality/presets/{second['id']}", json={"name": "Общее"})
            assert lost.status_code == 409, lost.text
            assert "UNIQUE constraint" not in lost.text
        finally:
            _clear_override(api)


@pytest.mark.parametrize("method", ["patch", "delete"])
def test_oversized_preset_path_id_is_404_not_500(api, method):
    url = "/personality/presets/9223372036854775808"
    if method == "patch":
        response = api.client.patch(url, json={"name": "Слишком большое"})
    else:
        response = api.client.delete(url)
    assert response.status_code == 404, response.text


def test_oversized_source_preset_id_is_422_not_500(api):
    response = api.client.post("/personality/presets", json={
        "name": "Плохой источник",
        "axes": _axes((50, 50, 50, 50)),
        "source_preset_id": "9223372036854775808",
    })
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "unknown source preset"
