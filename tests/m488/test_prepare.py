"""#488 demo entry — prepare_test_world.py contract: fresh/repeat/concurrent
preparation + refusals BEFORE writes (zero mutations)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "prepare_test_world.py"
SCRATCH_PARENT = Path("/tmp/opencode/lifesim-488")


def _scratch(name):
    SCRATCH_PARENT.mkdir(parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(prefix=f"m488-{name}-", dir=SCRATCH_PARENT))
    return path


def _run(scratch, *args, env=None, timeout=120):
    full_env = dict(os.environ)
    if env:
        for key, value in env.items():
            if value is None:
                full_env.pop(key, None)
            else:
                full_env[key] = value
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--scratch-dir", str(scratch), *args],
        cwd=str(ROOT), capture_output=True, text=True, timeout=timeout,
        env=full_env,
    )


def _summary(result):
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert lines, (result.returncode, result.stdout, result.stderr)
    return json.loads(lines[-1])


@pytest.fixture
def scratch():
    path = _scratch("prep")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _demo_env(**extra):
    env = {"LIFESIM_DEMO_TEST": "1"}
    env.update(extra)
    return env


# ---------- env gate + refusals (before any write) ----------

def test_requires_demo_test_env_gate(scratch):
    result = _run(scratch, env={"LIFESIM_DEMO_TEST": None})
    assert result.returncode != 0
    summary = _summary(result)
    assert summary["readiness"] is False
    assert "LIFESIM_DEMO_TEST" in summary["refused"]
    assert not (scratch / "db").exists()  # nothing written


def test_refuses_production_config_before_writes(scratch):
    result = _run(scratch, "--config", "config/production.yaml",
                  env=_demo_env())
    assert result.returncode != 0
    summary = _summary(result)
    assert "production" in summary["refused"].lower()
    assert not (scratch / "db").exists()


def test_refuses_live_world_id(scratch):
    for world_id in ("reineke_001", "some_other_world"):
        result = _run(scratch, "--world-id", world_id, env=_demo_env())
        assert result.returncode != 0
        summary = _summary(result)
        assert "world id" in summary["refused"]
    assert not (scratch / "db").exists()


def test_refuses_db_path_outside_scratch(scratch):
    outside = ROOT / "lifesim.db"
    before = outside.stat().st_mtime if outside.exists() else None
    result = _run(scratch, "--db", str(outside), env=_demo_env())
    assert result.returncode != 0
    summary = _summary(result)
    assert "db path" in summary["refused"]
    if before is not None:
        assert outside.stat().st_mtime == before
    assert not (scratch / "db").exists()


def test_refuses_scratch_dir_outside_scratch_parent():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--scratch-dir", "/tmp/elsewhere-m488"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=60,
        env={**os.environ, "LIFESIM_DEMO_TEST": "1"},
    )
    assert result.returncode != 0
    summary = _summary(result)
    assert "scratch dir" in summary["refused"]


def test_refuses_foreign_pre_existing_db_without_mutation(scratch):
    db = scratch / "db" / "lifesim-test.db"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE worlds (id TEXT PRIMARY KEY, seed INTEGER)")
    conn.execute("INSERT INTO worlds VALUES ('foreign_world', 7)")
    conn.execute("CREATE TABLE world_clock (world_id TEXT, game_timestamp INT)")
    conn.execute("INSERT INTO world_clock VALUES ('foreign_world', 123)")
    conn.commit()
    conn.close()
    before = db.read_bytes()
    result = _run(scratch, env=_demo_env())
    assert result.returncode != 0
    summary = _summary(result)
    assert "foreign" in summary["refused"].lower()
    assert db.read_bytes() == before  # zero mutations
    assert not (scratch / "db" / "lifesim-test.db-wal").exists()


# ---------- fresh / repeat / concurrent ----------

def test_fresh_creation_summary(scratch):
    result = _run(scratch, env=_demo_env())
    assert result.returncode == 0, result.stdout + result.stderr
    summary = _summary(result)
    assert summary["mode"] == "created"
    assert summary["world_id"] == "reineke_demo_test"
    assert summary["seed"] == 1337
    assert summary["game_ts"] == 480
    assert summary["heroes"] == 0  # no pre-created player heroes
    assert summary["anna"]["present"] is True
    assert summary["anna"]["help_cutoff_minute"] == 1080
    assert summary["exila_state"] == "pier_greeting"
    assert summary["crate_count"] == 1
    assert summary["route_reachability"]["complete"] is True
    assert summary["route_reachability"]["points"] == [
        "settlement", "garden", "trail", "station", "pier"]
    assert summary["locations"]["total"] >= 36
    assert summary["readiness"] is True
    assert summary["problems"] == []


def test_repeat_is_validate_and_ensure_only_never_resets(scratch):
    first = _run(scratch, env=_demo_env())
    assert first.returncode == 0
    db = Path(_summary(first)["db_path"])
    # Mutate live state the way gameplay would: advance the clock, add a
    # player hero, move it and put an item in its inventory.
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE world_clock SET game_timestamp = 1500")
    conn.execute(
        "INSERT INTO users (username, email, role, disabled, created_at,"
        " oidc_issuer, oidc_sub, session_generation)"
        " VALUES ('tester', 'tester@demo.test', 'user', 0, 1500,"
        " 'http://127.0.0.1:1', 'test-sub', 'gen-1')")
    user_id = conn.execute(
        "SELECT id FROM users WHERE username='tester'").fetchone()[0]
    conn.execute(
        "INSERT INTO characters (id, world_id, type, first_name, last_name,"
        " birth_date, age, sex, alive, location_id, created_at, updated_at,"
        " control_mode, user_id) SELECT 'plr_0001', 'reineke_demo_test',"
        " 'player', 'Тест', 'Герой', '2000-01-01', 30, 'M', 1, id, 1500,"
        " 1500, 'DIRECT', ? FROM locations WHERE"
        " world_id='reineke_demo_test' AND type='garden' LIMIT 1",
        (user_id,))
    conn.commit()
    conn.close()
    second = _run(scratch, env=_demo_env())
    assert second.returncode == 0, second.stdout + second.stderr
    summary = _summary(second)
    assert summary["mode"] == "verified"
    assert summary["readiness"] is True
    assert summary["game_ts"] == 1500  # clock never reset
    assert summary["heroes"] == 1  # hero preserved
    assert summary["exila_state"] in ("pier_greeting", "roaming",
                                      "resting_home", "boat_away")
    conn = sqlite3.connect(str(db))
    row = conn.execute(
        "SELECT location_id FROM characters WHERE id='plr_0001'").fetchone()
    conn.close()
    assert row is not None and row[0] is not None
    # The hero's position is unchanged by repeat (still the garden).
    conn = sqlite3.connect(str(db))
    garden_id = conn.execute(
        "SELECT id FROM locations WHERE world_id='reineke_demo_test'"
        " AND type='garden'").fetchone()[0]
    conn.close()
    assert row[0] == garden_id
    # And a follow-up repeat still never resets.
    third = _run(scratch, env=_demo_env())
    assert third.returncode == 0
    assert _summary(third)["game_ts"] == 1500


def test_concurrent_preparation_is_locked(scratch):
    procs = [
        subprocess.Popen(
            [sys.executable, str(SCRIPT), "--scratch-dir", str(scratch)],
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env={**os.environ, "LIFESIM_DEMO_TEST": "1"},
        )
        for _ in range(2)
    ]
    outputs = []
    for proc in procs:
        out, err = proc.communicate(timeout=180)
        outputs.append((proc.returncode, out, err))
    for code, out, err in outputs:
        assert code == 0, (out, err)
        lines = [line for line in out.splitlines() if line.strip()]
        summary = json.loads(lines[-1])
        assert summary["readiness"] is True
        assert summary["mode"] in ("created", "verified")


def test_readiness_exit_code_nonzero_on_incoherence(scratch):
    first = _run(scratch, env=_demo_env())
    assert first.returncode == 0
    db = Path(_summary(first)["db_path"])
    # Corrupt a structural fact the ensure cannot silently repair: a
    # duplicate garden type is an ambiguous collision that must fail visibly.
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO locations (world_id, type, name, capacity, access_level)"
        " VALUES ('reineke_demo_test', 'garden', 'Огород', 4, 'public')")
    conn.commit()
    conn.close()
    result = _run(scratch, env=_demo_env())
    assert result.returncode != 0
    summary = _summary(result)
    assert summary["readiness"] is False
    assert "ambiguous garden" in json.dumps(summary, ensure_ascii=False)

    # And an unrepairable missing-fact corruption (no garden after ensure
    # would recreate it only if ensure runs; Anna identity mismatch is a
    # visible failure too): rename Anna so the identity check fails.
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True, exist_ok=True)
    fresh = _run(scratch, env=_demo_env())
    assert fresh.returncode == 0
    db = Path(_summary(fresh)["db_path"])
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE characters SET first_name = 'Чужая'"
                 " WHERE id LIKE 'npc_anna_%'")
    conn.commit()
    conn.close()
    broken = _run(scratch, env=_demo_env())
    assert broken.returncode != 0
    broken_summary = _summary(broken)
    assert broken_summary["readiness"] is False


def test_serve_prints_urls_and_serves_world(scratch):
    import re
    import urllib.request

    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "--scratch-dir", str(scratch), "--serve"],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env={**os.environ, "LIFESIM_DEMO_TEST": "1"},
    )
    try:
        ready = None
        deadline = time.monotonic() + 40
        lines = []
        while time.monotonic() < deadline and proc.poll() is None:
            line = proc.stdout.readline()
            if not line:
                time.sleep(0.05)
                continue
            lines.append(line)
            match = re.search(r"LIFESIM_488_READY (\{.*\})", line)
            if match:
                ready = json.loads(match.group(1))
                break
        assert ready is not None, "".join(lines) + proc.stderr.read()
        app_url = ready["app_url"]
        idp_url = ready["idp_url"]
        assert app_url.startswith("http://127.0.0.1:")
        assert idp_url.startswith("http://127.0.0.1:")
        with urllib.request.urlopen(app_url + "/", timeout=5) as resp:
            assert resp.status == 200
            body = resp.read().decode("utf-8")
            assert "/static/app.js" in body
        with urllib.request.urlopen(app_url + "/world", timeout=5) as resp:
            world = json.loads(resp.read().decode("utf-8"))
            assert world["id"] == "reineke_demo_test"
            assert world["next_event"]["kind"] in ("anna_cutoff", "exila_schedule")
        with urllib.request.urlopen(
                idp_url + "/.well-known/openid-configuration", timeout=5) as resp:
            doc = json.loads(resp.read().decode("utf-8"))
            assert doc["issuer"] == idp_url
        # Normal link flow: /auth/login redirects to the IdP authorize page.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        opener = urllib.request.build_opener(NoRedirect)
        try:
            opener.open(app_url + "/auth/login", timeout=5)
            raise AssertionError("expected a 302 redirect")
        except urllib.error.HTTPError as exc:
            assert exc.code == 302
            assert exc.headers["location"].startswith(idp_url + "/authorize")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
