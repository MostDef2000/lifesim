"""#453: a validated Place visit returns to its originating map context."""

import json
import re
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

import pytest
from tests.m310 import test_poi_selection as poi
from tests.m383.test_settings_browser import (
    _CDP,
    WEB,
    _chromium_binary,
    _make_handler,
    _product_errors,
    _wait_for_port,
)
from websockets.sync.client import connect

APP = WEB / "app.js"
FIXTURE_JS = Path(__file__).with_name("place_return.browser.js")
# Keep both POIs within the same region at the non-default zoom.
CATALOG = [{**loc, "x": 51, "y": 45} if loc["id"] == 9 else loc for loc in poi.CATALOG]


def test_place_keeps_single_concrete_move_transport():
    # Guard the existing API boundary, not the snapshot field/helper names.
    source = APP.read_text(encoding="utf-8")
    assert len(re.findall(r'action_type:\s*"MOVE"', source)) == 1


VM_DRIVER = """
async function openRemote() {
  const marker = document.querySelectorAll(".location-anchor")
    .find(node => node.getAttribute("data-loc-id") === "9");
  if (!marker) throw Error("remote POI marker not mounted");
  marker.click();
  const before = __facts();
  const link = document.querySelector(".poi-card-btn");
  if (!link) throw Error("Place link not mounted");
  link.click();
  // The fake DOM fires onclick but does not follow hrefs.
  if (location.hash === "#/world" && !__clickAnchor("Посмотреть место"))
    throw Error("remote Place link missing href");
  await __settle();
  const place = __facts();
  if (place.hash !== "#/location/9" || !place.hasPlaceShell || place.poiCard)
    throw Error("expected Place rendered without the World card");
  return before;
}
async function back() {
  if (!__clickButton("← Остров")) throw Error("Place back button missing");
  await __settle();
  return mapFacts();
}
function mapFacts() {
  const f = __facts();
  return { ...f, region: !!document.querySelector(".lod-region") };
}
await __settle();
if (!__clickButton("Район")) throw Error("region control missing");
await __settle();
const before = await openRemote();
// The LOD normally stays in S while away. Perturb its live value to
// distinguish actual restoration from doing nothing on the way back.
if (CASE === "lod") __call("setMapLod", "island");
const restored = await back();
let after = null;
if (CASE === "consumed") {
  __fireKey("Escape");
  await __settle();
  if (!__clickButton("Остров")) throw Error("island control missing");
  // A later deep link has no map origin and must not replay the old return.
  __setHash("#/location/9");
  await __settle();
  after = await back();
} else if (CASE !== "lod") {
  await openRemote();
  if (CASE !== "stale") __call("setMapLod", "island");
}
if (CASE === "unrelated") {
  __setHash("#/settings");
  await __settle();
  if (!document.querySelector(".settings-shell")) throw Error("Settings not rendered");
  __setHash("#/world");
  await __settle();
  after = mapFacts();
} else if (CASE === "movement") {
  __setResponse("/characters/1", MOVED);
  after = await back();
} else if (CASE === "stale") {
  __setResponse("/locations", REPLACED);
  after = await back();
  __setResponse("/locations", ORIGINAL);
  await __call("gotoWorld");
  await __settle();
} else if (CASE === "session") {
  __call("resetGameUiContext");
  after = await back();
}
globalThis.__result = { before, restored, after, finalMap: mapFacts() };
"""


@pytest.fixture(scope="module")
def vm_results(tmp_path_factory):
    scratch = tmp_path_factory.mktemp("place-vm")
    harness, scenarios = scratch / "harness.mjs", scratch / "scenarios.json"
    harness.write_text(poi.HARNESS_JS, encoding="utf-8")
    replacement = [{**loc, "id": 19} if loc["id"] == 9 else loc for loc in CATALOG]
    constants = (
        f"const MOVED = {json.dumps(poi._resp(200, poi.CHAR1_AT_9))};\n"
        f"const REPLACED = {json.dumps(poi._resp(200, replacement))};\n"
        f"const ORIGINAL = {json.dumps(poi._resp(200, CATALOG))};\n"
    )
    scenarios.write_text(json.dumps([
        {
            "name": case,
            "responses": poi._world_base(catalog=CATALOG),
            "driver": f"const CASE = {json.dumps(case)};\n{constants}{VM_DRIVER}",
        }
        for case in ("lod", "consumed", "unrelated", "movement", "stale", "session")
    ]), encoding="utf-8")
    run = subprocess.run(
        ["node", "--experimental-vm-modules", harness, APP, scenarios],
        capture_output=True, text=True, timeout=30,
    )
    assert run.returncode == 0, run.stderr
    return {entry["name"]: entry for entry in json.loads(run.stdout)}


def _vm_facts(vm_results, case):
    entry = vm_results[case]
    assert entry["ok"], entry.get("error")
    assert entry["unhandled"] == []
    return entry["result"]


def test_return_restores_captured_lod(vm_results):
    facts = _vm_facts(vm_results, "lod")
    assert facts["before"]["selectedAnchorLocId"] == "9"
    assert facts["restored"]["hasLivingMap"]
    assert facts["restored"]["region"], "return rendered island rather than captured region LOD"


@pytest.mark.parametrize("case", ["consumed", "unrelated", "movement", "stale", "session"])
def test_return_context_is_one_shot_and_invalidated(vm_results, case):
    facts = _vm_facts(vm_results, case)
    before, returned, after = (facts[key] for key in ("before", "restored", "after"))
    assert before["selectedAnchorLocId"] == "9"
    assert after["hasLivingMap"] and after["hash"] == "#/world"
    assert after["postActions"] == 0
    assert after["S_charLocId"] == (9 if case == "movement" else 7)
    assert not after["poiCard"] and after["selectedAnchorLocId"] is None
    if case != "stale":
        assert not after["region"], "discarded origin replayed its old LOD"
    else:
        assert not facts["finalMap"]["poiCard"], "re-listed POI revived the stale selection"
    # Positive control: simply throwing away every snapshot would pass all
    # negative checks above without implementing one-shot restoration.
    assert returned["selectedAnchorLocId"] == "9", "intact return lost the selected POI"
    assert returned["poiTitle"] == "Remote · другое место"


@pytest.fixture
def chromium(tmp_path):
    chrome = _chromium_binary()
    fixtures = json.dumps({"character": poi.CHAR1, "locations": CATALOG})
    (tmp_path / "index.html").write_text(f"""<!doctype html>
<html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:,">
<link rel="stylesheet" href="/static/style.css">
<div id="app"></div><div id="toast" class="toast hidden"></div>
<script>window.placeFixtures = {fixtures};</script>
<script src="/place_return.browser.js"></script>
<script type="module" src="/static/app.js"></script>
</html>""", encoding="utf-8")
    (tmp_path / FIXTURE_JS.name).write_bytes(FIXTURE_JS.read_bytes())
    with ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(WEB, tmp_path)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        profile, stderr = tmp_path / "profile", tmp_path / "chrome.stderr"
        with stderr.open("wb") as stream, subprocess.Popen(
            [
                chrome, "--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
                "--disable-gpu", "--disable-background-networking", "--no-first-run",
                "--no-default-browser-check", "--remote-debugging-port=0",
                f"--user-data-dir={profile}", "about:blank",
            ], stdout=subprocess.DEVNULL, stderr=stream,
        ) as process:
            try:
                port = _wait_for_port(profile / "DevToolsActivePort", process, stderr)
                with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as response:
                    target = next(t for t in json.load(response) if t["type"] == "page")
                with connect(target["webSocketDebuggerUrl"], open_timeout=5) as socket:
                    yield _CDP(socket), f"http://127.0.0.1:{server.server_port}"
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                server.shutdown()
                thread.join(timeout=5)


def _click(cdp, selector, text=None):
    assert cdp.js(
        f"""(() => {{
          const target = [...document.querySelectorAll({json.dumps(selector)})]
            .find(node => {json.dumps(text)} === null ||
              node.textContent.trim() === {json.dumps(text)});
          if (!target) return false;
          target.click();
          return true;
        }})()"""
    ), (selector, text)


def _open_place(cdp, poi_id):
    _click(cdp, f'.location-anchor[data-loc-id="{poi_id}"]')
    assert cdp.js(f'!!document.querySelector(\'.anchor--selected[data-loc-id="{poi_id}"]\')')
    _click(cdp, f'.poi-card [href="#/location/{poi_id}"]')
    cdp.wait_js(
        f"location.hash === '#/location/{poi_id}' && !!document.querySelector('.place-stage')"
    )


def _return_to_map(cdp):
    _click(cdp, ".place-topbar button", "← Остров")
    cdp.wait_js("location.hash === '#/world' && !!document.querySelector('.living-map')")
    return cdp.js("""({
        selected: document.querySelector('.anchor--selected')?.dataset.locId || null,
        card: document.querySelector('.poi-card-title')?.textContent || null,
        lod: document.querySelector('[aria-label="Масштаб карты"] .active')?.textContent,
    })""")


def _writes(cdp):
    return cdp.js("window.placeNetwork.filter(row => row.method !== 'GET')")


def _assert_remote_preview(cdp):
    assert cdp.js("document.querySelector('.place-badge').textContent") == "Другое место"
    assert "Вы сейчас: Settlement" in cdp.js("document.querySelector('.place-shell').textContent")
    assert cdp.js("!document.querySelector('.place-stage button, .place-actions')")


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_place_round_trips_and_explicit_move_in_chromium(chromium, width, height):
    cdp, origin = chromium
    cdp.call("Runtime.enable")
    cdp.call("Log.enable")
    cdp.call("Emulation.setDeviceMetricsOverride", {
        "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False,
    })
    cdp.call("Page.navigate", {"url": f"{origin}/?view3d=0#/world"})
    cdp.wait_js("!!document.querySelector('.living-map')")
    assert cdp.js("[innerWidth, innerHeight]") == [width, height]
    _click(cdp, '[aria-label="Масштаб карты"] button', "Район")
    _open_place(cdp, 9)
    _assert_remote_preview(cdp)
    remote = _return_to_map(cdp)
    assert _writes(cdp) == []

    _open_place(cdp, 7)
    assert cdp.js("document.querySelector('.place-badge').textContent") == "Вы здесь"
    assert cdp.js("!!document.querySelector('.place-actions')")
    assert cdp.js("!document.querySelector('.place-cta')")
    assert _writes(cdp) == []
    _click(cdp, ".place-stage button", "Показать сцену")
    cdp.wait_js("document.querySelector('.scene-status').textContent === 'Визуал недоступен'")
    assert cdp.js("document.querySelector('.scene-live-summary').textContent.trim().length > 0")
    assert cdp.js("!document.querySelector('.place-stage img')")
    current = _return_to_map(cdp)
    scene_request = {"method": "POST", "path": "/visual/scenes", "body": {"location_id": 7}}
    assert _writes(cdp) == [scene_request]

    _open_place(cdp, 9)
    _click(cdp, ".place-cta", "Пойти сюда")
    cdp.wait_js(
        "document.querySelector('#toast').textContent.includes('Запрос на перемещение принят')"
    )
    _assert_remote_preview(cdp)
    _return_to_map(cdp)
    assert cdp.js("document.querySelector('#player-marker').dataset.locationId") == "7"
    assert cdp.js("document.querySelector('.world-now-status')?.textContent") == (
        "Задача принята. Ожидает начала"
    )
    assert _writes(cdp) == [
        scene_request,
        {"method": "POST", "path": "/actions",
         "body": {"character_id": 1, "action_type": "MOVE", "params": {"location_id": 9}}},
    ]
    assert _product_errors(cdp.errors_since()) == []

    assert {"remote": remote, "current": current} == {
        "remote": {"selected": "9", "card": "Remote · другое место", "lod": "Район"},
        "current": {"selected": "7", "card": "Settlement · вы здесь", "lod": "Район"},
    }
