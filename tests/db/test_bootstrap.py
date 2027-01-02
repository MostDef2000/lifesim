import hashlib
import pathlib
import sqlite3

from app.config.config import load_config
from app.db.models import bootstrap


def test_bootstrap_tables(tmp_path):
    # Load config from the real config/default.yaml
    config_path = pathlib.Path("config/default.yaml")
    settings = load_config(str(config_path))

    # Use tmp_path for the DB
    db_path = tmp_path / "test_bootstrap.db"
    from sqlalchemy import create_engine
    engine = create_engine(f"sqlite:///{db_path}")

    # Bootstrap with real settings and a seed
    seed = 42
    bootstrap(engine, settings, seed)

    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()

    # 1. Assert worlds.config_sha256 == sha256 of that file's bytes
    cursor.execute("SELECT config_sha256 FROM worlds")
    db_sha = cursor.fetchone()[0]

    with open(config_path, 'rb') as f:
        expected_sha = hashlib.sha256(f.read()).hexdigest()

    assert db_sha == expected_sha, f"Expected {expected_sha}, found {db_sha}"

    # 2. Check table count (25 from M3 + memories + ai_requests +
    # dialogue_turns in M4 + ... + character_desires in #90 + partnerships in #182)
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    tables = [row[0] for row in cursor.fetchall()]
    assert "character_desires" in tables, "desire table must exist after #90"
    assert "partnerships" in tables, "partnership table must exist after #182"
    # 020 P2: character_appearances (plan.md:26) — 44 -> 45, deliberate.
    # 020 P3: visual_references — 45 -> 46, deliberate.
    # #398 character_personality + character_personality_presets: 46 -> 48.
    # #399 adds five presence/authority tables: 48 -> 53.
    # #399 PR4 A1: presence_runtime_state (runtime generation singleton): 53 -> 54.
    # #400 W2-A: character_wishes (additive wish layer): 54 -> 55.
    # #472 PR-3A: visual_observation_renders + visual_observations: 55 -> 57.
    # #481 PR-2A: command_receipts + character_return_checkpoints: 57 -> 59.
    # #477 PR-6: world_creatures (Exila concierge cat): 59 -> 60.
    # #482 PR-7a: diary_entries (paper diary projection): 60 -> 61.
    # #478 PR-7b: chat_messages + reminders (meeting local chat/reminders): 61 -> 63.
    # #480 PR-8a: npc_offers: 63 -> 64 -> 65.
    # #530 S2: resident_knowledge + resident_attitudes: 65 -> 67.
    # #532 S3: resident_proposals: 67 -> 68.
    assert "character_wishes" in tables, "wish table must exist after #400"
    assert "visual_observation_renders" in tables
    assert "visual_observations" in tables
    assert "world_creatures" in tables, "creature table must exist after #477"
    assert "diary_entries" in tables, "diary table must exist after #482"
    assert "chat_messages" in tables, "chat_messages table must exist after #478"
    assert "reminders" in tables, "reminders table must exist after #478"
    assert "npc_offers" in tables, "npc_offers table must exist after #480"
    assert len(tables) == 68, f"Expected 68 tables, found {len(tables)}: {tables}"

    # Check basic rows
    cursor.execute("SELECT id, seed FROM worlds")
    world = cursor.fetchone()
    assert world[0] == settings.world.world_id
    assert world[1] == seed

    cursor.execute("SELECT game_timestamp FROM world_clock")
    clock = cursor.fetchone()
    assert clock[0] == 0

    # 018 (R1): consent table bootstrapped
    cursor.execute("SELECT COUNT(*) FROM interaction_permissions")
    assert cursor.fetchone()[0] == 0

    conn.close()
