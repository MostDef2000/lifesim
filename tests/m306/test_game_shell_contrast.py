"""WCAG contrast pins for the #306 palette and the live Appearance CTA."""

import re
from pathlib import Path

from tests.m501.conftest import open_page as open_page
from tests.m501.support import opaque_colors, wait

CSS_PATH = Path(__file__).resolve().parents[2] / "backend/app/web/style.css"

PINNED = {
    ("--game-ink", "--game-panel"): (13.9647, 7.0),
    ("--game-ink", "--game-bg"): (12.4504, 7.0),
    ("--game-dim", "--game-panel"): (6.3972, 4.5),
    ("--game-panel", "--game-accent"): (6.0173, 4.5),
    ("--game-critical", "--game-panel"): (6.2090, 4.5),
}


def _lin(c):
    c = c / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def rel_luminance(rgb):
    r, g, b = rgb
    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


def contrast_ratio(c1, c2):
    l1, l2 = sorted((rel_luminance(c1), rel_luminance(c2)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


def parse_hex(s):
    assert re.fullmatch(r"#[0-9a-fA-F]{6}", s), s
    return tuple(int(s[i:i + 2], 16) for i in (1, 3, 5))


def _check(fg, bg):
    css = CSS_PATH.read_text(encoding="utf-8")
    block = css.split(".game-shell {", 1)[1].split("}", 1)[0]
    tokens = dict(re.findall(r"(--game-[\w-]+)\s*:\s*([^;]+);", block))
    ratio = contrast_ratio(parse_hex(tokens[fg].strip()), parse_hex(tokens[bg].strip()))
    pinned, minimum = PINNED[(fg, bg)]
    assert ratio >= minimum, f"{fg}/{bg}: {ratio:.2f} < {minimum}"
    assert abs(ratio - pinned) < 0.01, f"{fg}/{bg}: {ratio:.4f} != {pinned}"


def test_ink_on_panel():
    _check("--game-ink", "--game-panel")


def test_ink_on_bg():
    _check("--game-ink", "--game-bg")


def test_dim_on_panel():
    _check("--game-dim", "--game-panel")


def test_panel_text_on_accent_palette():
    _check("--game-panel", "--game-accent")


def test_critical_text_on_panel_palette():
    _check("--game-critical", "--game-panel")


def test_live_appearance_preview_cta(open_page):
    page = open_page(390, 844, route="appearance")
    wait(page, "!!document.querySelector('#appear-preview-go')")
    ratio = contrast_ratio(*opaque_colors(page, "#appear-preview-go"))
    assert ratio >= 4.5
    assert abs(ratio - PINNED[("--game-panel", "--game-accent")][0]) < 0.01
