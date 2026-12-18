"""Issue #128 — profile null-guard pins (frontend contract).

RED-first pins for the #/profile null-character guard in app.js. route()
deliberately falls through to viewProfile when the hash is "#/profile" and
S.character is null — both in the create-form race (viewCreateCharacter sets
location.hash = "#/profile" while S.character is still null, and the queued
hashchange re-runs route()) and on direct navigation by a user with no
character. viewProfile must therefore self-guard and hand off to
viewCreateCharacter instead of reading an absent character.

Pin groups:
- Preserve the null handoff, the hash write count, and the route() fall-through.
- #439: owner fields hydrate independently; the profile displays personality
  read-only instead of offering the retired control-mode form.
"""
import re
import subprocess

from tests.m307.journey_harness import CHAR1, _base, _resp, facts, run_scenarios, unhandled


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def test_profile_null_guard_pins():
    js = _read("backend/app/web/app.js")

    guard = "if (!S.character) { viewCreateCharacter(); return; }"
    assert guard in js
    assert js.count(guard) == 1
    profile = js[js.index("async function viewProfile() {"):js.index("/* ---------- #69")]
    assert profile.index(guard) < profile.index('location.hash = "#/profile";')
    # Keep the existing hash and route invariants.
    assert js.count('location.hash = "#/profile";') == 3
    assert "S.character = r;" in js
    assert 'if (!S.character && hash !== "#/profile") return viewCreateCharacter();' in js

    owner = CHAR1 | {
        "personality": {
            "description": "Предпочитает спокойствие.",
            "interests": [],
            "axes": {"sociability": 36, "openness": 47, "organization": 58, "ambition": 69},
        },
        "biography": "Изучает остров.",
        "needs": {"energy": 72},
    }
    scenarios = {"no_character": []} | {
        key: [{k: v for k, v in owner.items() if k != key}]
        for key in ("location_id", "personality", "biography", "needs")
    } | {"hydrated": [owner]}
    results = run_scenarios([
        {"name": name, "initialHash": "#/profile", "responses": _base(char=owner) | {
            "/characters/by-user/1": _resp(200, roster),
        }, "driver": """
            await __settle();
            const shell = document.querySelector(".profile-shell");
            const panel = shell?.querySelectorAll(".panel").find(
              (n) => n.querySelector("h2")?.textContent === "Характер");
            const editable = (n) => ["INPUT", "SELECT", "TEXTAREA", "BUTTON"].includes(n.tagName)
              || n.getAttribute("contenteditable") !== null || n.children.some(editable);
            globalThis.__result = {
              hash: location.hash,
              creator: !!document.querySelector(".creator-shell"),
              requests: __net.log.map((e) => [e.opts.method || "GET", e.url]),
              text: shell?.textContent,
              options: shell?.querySelectorAll("option").map((n) => n.value),
              personality: panel?.textContent,
              editable: panel && editable(panel),
            };
        """}
        for name, roster in scenarios.items()
    ])
    for name in scenarios:
        assert not unhandled(results, name)
    observed = {name: facts(results, name) for name in scenarios}
    null = observed.pop("no_character")
    assert null["creator"] and null["hash"] == "#/create"
    assert ["GET", "/characters/1"] not in null["requests"]
    assert {
        name: r["requests"].count(["GET", "/characters/1"]) for name, r in observed.items()
    } == {"location_id": 1, "personality": 1, "biography": 1, "needs": 1, "hydrated": 0}
    for result in observed.values():
        assert result["hash"] == "#/profile" and not result["creator"]
        assert not re.search(r"\b(?:AUTONOMOUS|DIRECT|GUIDED)\b", result["text"])
        assert {"AUTONOMOUS", "DIRECT", "GUIDED"}.isdisjoint(result["options"])
        assert not any(url.endswith("/control") for _, url in result["requests"])
        assert owner["personality"]["description"] in result.get("personality", "")
        assert owner["biography"] in result["personality"]
        assert "энергия 72" in result["personality"]
        assert not result["editable"]
    # Catch a dormant /control handler as well as requests made on mount.
    assert "/control" not in profile

    # Syntax gate: the guard must ship parse-clean.
    result = subprocess.run(
        ["node", "--check", "backend/app/web/app.js"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
