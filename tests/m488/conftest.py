"""#488 — fixtures: a fresh prepared test world served over loopback."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "prepare_test_world.py"
SCRATCH_PARENT = Path("/tmp/opencode/lifesim-488")


class ServeEnv:
    def __init__(self, scratch, proc, ready):
        self.scratch = Path(scratch)
        self.proc = proc
        self.ready = ready
        self.app_url = ready["app_url"]
        self.idp_url = ready["idp_url"]
        self.summary = ready["summary"]
        self.db_path = Path(ready["summary"]["db_path"])

    def prepare_repeat(self):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--scratch-dir", str(self.scratch)],
            cwd=str(ROOT), capture_output=True, text=True, timeout=120,
            env={**os.environ, "LIFESIM_DEMO_TEST": "1"},
        )
        assert result.returncode == 0, result.stdout + result.stderr
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        return json.loads(lines[-1])


def _start_serve(scratch):
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "--scratch-dir", str(scratch), "--serve"],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env={**os.environ, "LIFESIM_DEMO_TEST": "1"},
    )
    ready = None
    lines = []
    deadline = time.monotonic() + 40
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
    if ready is None:
        proc.terminate()
        try:
            stderr = proc.stderr.read()
        except Exception:
            stderr = ""
        raise AssertionError("serve did not become ready:\n" + "".join(lines) + stderr)
    return proc, ready


def _stop_serve(env):
    try:
        env.proc.terminate()
        env.proc.wait(timeout=10)
    except Exception:
        try:
            env.proc.kill()
            env.proc.wait(timeout=5)
        except Exception:
            pass
    for stream in (env.proc.stdout, env.proc.stderr):
        try:
            if stream:
                stream.close()
        except Exception:
            pass


@pytest.fixture
def serve_env():
    """Function-scoped: a fresh scratch test world served on loopback."""
    SCRATCH_PARENT.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="m488-serve-", dir=SCRATCH_PARENT))
    proc, ready = _start_serve(scratch)
    env = ServeEnv(scratch, proc, ready)
    try:
        yield env
    finally:
        _stop_serve(env)
        shutil.rmtree(scratch, ignore_errors=True)


@pytest.fixture
def shared_serve_env():
    """Module-scoped: one prepared world shared across a browser module."""
    SCRATCH_PARENT.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="m488-shared-", dir=SCRATCH_PARENT))
    proc, ready = _start_serve(scratch)
    env = ServeEnv(scratch, proc, ready)
    try:
        yield env
    finally:
        _stop_serve(env)
        shutil.rmtree(scratch, ignore_errors=True)
