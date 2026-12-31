"""#491 D2 parity fixture: client layoutPosition == server location_anchor
for pier/settlement/station/garden/trail/houses (tol 0.01)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from app.visual.observation_snapshot import location_anchor

ROOT = Path(__file__).resolve().parents[2]
LAYOUT = ROOT / "backend/app/web/world3d/layout.js"

FIXTURE = [
    {"id": 7, "type": "pier", "x": 85, "y": 50},
    {"id": 1, "type": "settlement", "x": 30, "y": 40},
    {"id": 9, "type": "station", "x": 60, "y": 30},
    {"id": 8, "type": "garden", "x": 44, "y": 53},
    {"id": 10, "type": "trail", "x": 50, "y": 45},
    {"id": 2, "type": "house", "x": 70, "y": 60},
    {"id": 3, "type": "shop", "x": 35, "y": 35},
    {"id": 4, "type": "workshop", "x": 40, "y": 65},
]


def test_client_server_anchor_parity(tmp_path):
    script = tmp_path / "parity.mjs"
    script.write_text(
        "import { layoutPosition } from %r;\n"
        "const locs = JSON.parse(process.argv[2]);\n"
        "for (const loc of locs) console.log(JSON.stringify(layoutPosition(loc)));\n"
        % LAYOUT.as_uri()
    )
    out = subprocess.run(
        ["node", str(script), json.dumps(FIXTURE)],
        capture_output=True, text=True, check=True,
    )
    client = [json.loads(line) for line in out.stdout.splitlines() if line.strip()]
    assert len(client) == len(FIXTURE)
    for loc, pos in zip(FIXTURE, client):
        server = location_anchor(SimpleNamespace(
            id=loc["id"], type=loc["type"], x=loc["x"], y=loc["y"]))
        assert server is not None, loc
        assert abs(server[0] - pos["x"]) <= 0.01, (loc, server, pos)
        assert abs(server[1] - pos["z"]) <= 0.01, (loc, server, pos)
