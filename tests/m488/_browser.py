"""#488 — Chromium profile helpers for the demo test world browser suite."""

from __future__ import annotations

import base64
import json
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.request import urlopen

from websockets.sync.client import connect

from tests.m383.test_settings_browser import _CDP, _chromium_binary, _wait_for_port

ROOT = Path(__file__).resolve().parents[2]
SHOTS = Path("/tmp/opencode/lifesim-488")

DESKTOP = (1440, 900)
MOBILE = (390, 844)


@contextmanager
def launch_profile(tmp_path, name, *, width=1440, height=900, prescript=""):
    profile = Path(tmp_path) / f"chrome-{name}"
    stderr = Path(tmp_path) / f"chrome-{name}.stderr"
    stream = stderr.open("wb")
    proc = subprocess.Popen(
        [
            _chromium_binary(), "--headless=new", "--no-sandbox",
            "--disable-dev-shm-usage", "--disable-background-networking",
            "--no-first-run", "--no-default-browser-check",
            "--enable-unsafe-swiftshader", "--remote-debugging-port=0",
            f"--user-data-dir={profile}", "about:blank",
        ],
        stdout=subprocess.DEVNULL, stderr=stream,
    )
    websocket = None
    try:
        port = _wait_for_port(profile / "DevToolsActivePort", proc, stderr)
        with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as response:
            target = next(row for row in json.load(response) if row["type"] == "page")
        websocket = connect(target["webSocketDebuggerUrl"], open_timeout=5,
                            max_size=None)
        page = _CDP(websocket)
        for domain in ("Network", "Runtime", "Log", "Page"):
            page.call(f"{domain}.enable")
        page.call("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1,
            "mobile": False,
        })
        if prescript:
            page.call("Page.addScriptToEvaluateOnNewDocument", {"source": prescript})
        yield page
    finally:
        try:
            if websocket is not None:
                page.call("Page.navigate", {"url": "about:blank"})
        except Exception:
            pass
        try:
            if websocket is not None:
                websocket.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        try:
            stream.close()
        except Exception:
            pass


def navigate(page, url, ready, timeout=20):
    page.call("Page.navigate", {"url": url})
    page.wait_js(f"document.readyState === 'complete' && !!({ready})",
                 timeout=timeout)


def resize_to(page, width, height):
    page.call("Emulation.setDeviceMetricsOverride", {
        "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False,
    })
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            if page.js("[innerWidth, innerHeight]") == [width, height]:
                return
        except Exception:
            pass
        time.sleep(0.03)


def shot(page, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    data = base64.b64decode(
        page.call("Page.captureScreenshot", {"format": "png"})["data"])
    path = SHOTS / name
    path.write_bytes(data)
    return path


def click_button(page, label, scope="document"):
    expr = (
        f"[...{scope}.querySelectorAll('button')]"
        f".find(el => el.innerText.trim() === {json.dumps(label)})"
    )
    page.wait_js(f"!!({expr})", timeout=10)
    page.js(f"({expr}).click()")
    return expr


def click_text_link(page, label):
    expr = (
        f"[...document.querySelectorAll('a,button')]"
        f".find(el => el.innerText.trim() === {json.dumps(label)})"
    )
    page.wait_js(f"!!({expr})", timeout=10)
    page.js(f"({expr}).click()")
    return expr


def type_into(page, selector, text):
    page.wait_js(f"!!document.querySelector({json.dumps(selector)})", timeout=10)
    page.js(
        "(() => { const el = document.querySelector(" + json.dumps(selector)
        + "); el.focus(); el.select && el.select(); })()"
    )
    page.call("Input.insertText", {"text": text})
    assert page.js(f"document.querySelector({json.dumps(selector)}).value") == text


def oidc_login(page, app_url, identity):
    """Normal link flow: / -> Войти -> IdP picker -> callback -> app."""
    page.wait_js("!!document.querySelector('.landing-cta')", timeout=15)
    page.js("document.querySelector('.landing-cta').click()")
    # Wait for the IdP login page (normal links; window.open falls back to
    # location.href = /auth/login in the no-popup harness).
    page.wait_js(
        f"!!document.querySelector('a.idp-identity[href*=\"identity={identity}\"]')",
        timeout=15,
    )
    page.js(
        f"document.querySelector('a.idp-identity[href*=\"identity={identity}\"]').click()"
    )
    page.wait_js(
        "!!(document.querySelector('.creator-shell') || document.querySelector('.world-shell'))",
        timeout=25,
    )


def fetch_json(page, path):
    return page.js(
        f"""(async () => {{
          const r = await fetch({json.dumps(path)}, {{credentials: "same-origin"}});
          return {{status: r.status, body: await r.json().catch(() => null)}};
        }})()""",
        await_promise=True,
    )
