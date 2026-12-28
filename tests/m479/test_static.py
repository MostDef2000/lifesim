"""Compatibility pins for the opt-in renderer and its vendored module graph."""

import hashlib
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "backend/app/web"
VENDOR = WEB / "vendor/three"


def test_default_entry_and_app_pins():
    html = (WEB / "index.html").read_bytes()
    assert b"importmap" not in html
    assert html.count(b'<script type="module" src="/static/app.js"></script>') == 1
    # Pin file bytes without requiring git history (shallow CI checkout).
    assert hashlib.sha256(html).hexdigest() == (
        "66bad45cec70bcbee4c578c8245212de91c72e4010853a95dc9cbb6fbe040cf4"
    )
    app = (WEB / "app.js").read_text()
    for word, count in (("none", 10), ("checking", 1), ("valid", 6),
                        ("departed", 5), ("unavailable", 13)):
        assert app.count(f'"{word}"') == count, word
    assert "innerHTML" not in app
    assert "...kids);" not in app
    assert len(re.findall(r"S\.mapFocusManual\s*=\s*true", app)) == 2
    assert len(re.findall(r'action_type:\s*"MOVE"', app)) == 1
    assert app.count('import("./world3d/runtime.js")') == 1
    opt_in = re.search(r"function world3dOptIn\b.*?\n}", app, re.S)[0]
    assert "URLSearchParams" not in opt_in


def test_css_is_scoped_and_preserves_tail():
    css = (WEB / "style.css").read_text()
    assert css.count("--w-line:") == 4
    assert css.rstrip().endswith(".conn-banner.hidden { display: none; }")
    block = css.split("/* #479 opt-in 3D stage", 1)[1].split("/* #175: connection banner", 1)[0]
    assert block
    for heading in re.findall(r"([^{}]+){", block.split("*/", 1)[1]):
        assert heading.strip().startswith((".world3d-", ":is(.world3d-", "@media")), heading
    assert not re.search(r"(?m)^\s*(body|canvas|\.bar)\b", block)


def test_vendor_hashes_and_self_only_module_graph():
    readme = (VENDOR / "README.md").read_text()
    hashes = dict(re.findall(r"^\| `([^`]+)` \| `([0-9a-f]{64})` \|$", readme, re.M))
    assert set(hashes) == {
        "three.core.js", "three.module.js", "three.webgpu.js", "three.tsl.js",
        "addons/utils/BufferGeometryUtils.js", "LICENSE",
    }
    for name, digest in hashes.items():
        assert hashlib.sha256((VENDOR / name).read_bytes()).hexdigest() == digest, name
    assert "MIT License" in (VENDOR / "LICENSE").read_text()
    for path in [*VENDOR.rglob("*.js"), *(WEB / "world3d").glob("*.js"), WEB / "app.js"]:
        text = path.read_text()
        if path.name == "three.webgpu.js":
            # The only nonlocal upstream debug specifier is lexically inside this comment.
            text = re.sub(r"/\*// debugger tools\n[^*]*?\*/", "", text)
        imports = re.findall(
            r"""(?m)^(?:import\b[^\n]*?(?:\bfrom\s+)?|}\s+from\s+)['"]([^'"]+)['"]""", text,
        )
        imports += re.findall(r"""\bimport\(\s*['"]([^'"]+)['"]""", text)
        if path.parent.name == "world3d":
            assert not re.search(r"https?://", text)
            assert "innerHTML" not in text, path
        for specifier in imports:
            assert specifier.startswith(("./", "../")), (path, specifier)
            assert (path.parent / specifier).is_file(), (path, specifier)
        subprocess.run(["node", "--check", str(path)], check=True)


def test_node_pure_logic():
    test = Path(__file__).with_name("world3d.test.mjs")
    subprocess.run(["node", "--test", str(test)], check=True)
