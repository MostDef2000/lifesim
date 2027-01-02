import logging
import secrets
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    func,
    text,
)
from sqlalchemy.orm import Session, declarative_base

from ..config.config import Settings

Base = declarative_base()


def _utcnow() -> datetime:
    """Naive UTC timestamp helper for the visual-memory datetime columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# 1. worlds
class World(Base):
    __tablename__ = "worlds"
    id = Column(String, primary_key=True)
    seed = Column(Integer, nullable=False)
    start_real = Column(Text, nullable=False)
    config_sha256 = Column(Text, nullable=False)

# 2. world_clock
class WorldClock(Base):
    __tablename__ = "world_clock"
    world_id = Column(String, ForeignKey("worlds.id"), primary_key=True)
    game_timestamp = Column(Integer, default=0, nullable=False)
    time_scale = Column(Float, nullable=False)
    is_paused = Column(Boolean, default=False, nullable=False)
    last_real_timestamp = Column(Text, nullable=False)

# 3. schema_meta
class SchemaMeta(Base):
    __tablename__ = "schema_meta"
    key = Column(String, primary_key=True)
    value = Column(Text, nullable=False)

# 4. locations
class Location(Base):
    __tablename__ = "locations"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    parent_id = Column(Integer, ForeignKey("locations.id"), nullable=True)
    type = Column(String, nullable=False)
    name = Column(String, nullable=False)
    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)
    x = Column(Float, nullable=True)
    y = Column(Float, nullable=True)
    z = Column(Float, nullable=True)
    capacity = Column(Integer, nullable=True)
    access_level = Column(String, default="public", nullable=False)

# 5. location_links
class LocationLink(Base):
    __tablename__ = "location_links"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    from_location_id = Column(Integer, ForeignKey("locations.id"), nullable=False)
    to_location_id = Column(Integer, ForeignKey("locations.id"), nullable=False)
    travel_minutes = Column(Integer, nullable=False)

# 6. characters
class Character(Base):
    __tablename__ = "characters"
    id = Column(String, primary_key=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    account_id = Column(String, nullable=True)
    type = Column(String, default="npc", nullable=False)
    first_name = Column(String, nullable=False)
    last_name = Column(String, nullable=False)
    birth_date = Column(Text, nullable=False)
    age = Column(Integer, nullable=False)
    sex = Column(String, nullable=False)
    gender_identity = Column(String, nullable=True)
    alive = Column(Boolean, default=True, nullable=False)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=False)
    home_location_id = Column(Integer, ForeignKey("locations.id"), nullable=True)
    # 014 (§27): optional self-description at creation
    looks = Column(String(500), nullable=True)
    biography = Column(Text, nullable=True)
    # 016 (§35): prison timer (game day of release; NULL = free)
    prison_until_day = Column(Integer, nullable=True)
    occupation_id = Column(Integer, ForeignKey("jobs.id"), nullable=True)
    created_at = Column(Integer, nullable=False)
    updated_at = Column(Integer, nullable=False)
    death_game_timestamp = Column(Integer, nullable=True)
    death_cause = Column(Text, nullable=True)
    # M5 (SPEC §60/104): player ownership + control mode
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    control_mode = Column(String, nullable=False, default="AUTONOMOUS")  # AUTONOMOUS|GUIDED|DIRECT
    # #205 (020 §Outfit / nudity control): per-character outfit mode
    # auto|casual|formal|nude. Nullable BY DESIGN: rows that pre-date the
    # column read NULL-or-'auto' (SQLite ALTER TABLE ADD COLUMN back-fills
    # DEFAULT 'auto' onto existing rows at heal time; NULL only for rows
    # created in the edge window between create_all-without-heal and the
    # heal) — both resolve to "auto" in the descriptor resolver: pre-#205
    # prompt bytes preserved. New ORM rows default to "auto" here.
    # Guardrail phrase / canonical_negative are NEVER derived from this
    # field (#119 invariant).
    outfit = Column(String, nullable=True, default="auto")

# 7. character_profiles
class CharacterProfile(Base):
    __tablename__ = "character_profiles"
    character_id = Column(String, ForeignKey("characters.id"), primary_key=True)
    biography = Column(Text, nullable=True)
    birthplace = Column(Text, nullable=True)
    education = Column(Text, nullable=True)
    former_occupation = Column(Text, nullable=True)
    reason_for_arrival = Column(Text, nullable=True)
    religion_or_worldview = Column(Text, nullable=True)
    life_goals = Column(Text, nullable=True)
    notes = Column(Text, nullable=True)

# 7a. character_appearances (020 P2): canonical structured appearance —
# 1:1 companion of Character, PK-is-FK pattern exactly like
# CharacterProfile above. Written ONCE at character creation
# (POST /characters); post-create editing is out of v1 (spec 020 Open
# question 1). appearance: JSON dict of the 12 creator fields (face,
# eyes, nose, lips, hair, hair_color, skin, height, weight, build,
# chest, features — the canonical key set is APPEARANCE_FIELDS in
# app/visual/descriptor.py); appearance_prompt: the free-text
# «Внешность» prompt (its text also lands on characters.looks, so the
# resolver keeps one free-text path). Rows are OPTIONAL: a character
# without a row (every pre-020 character) resolves exactly as before —
# appearance fields only ADD priority on top of the existing
# looks/trait derivation. Additive table only: create_all creates it
# (app.py _lifespan), no alembic, SchemaMeta stays 0.15.0. No
# relationship() — repo convention is explicit queries.
class CharacterAppearance(Base):
    __tablename__ = "character_appearances"
    character_id = Column(String, ForeignKey("characters.id"), primary_key=True)
    appearance = Column(JSON, nullable=True)
    appearance_prompt = Column(Text, nullable=True)

# 8. character_traits
class CharacterTrait(Base):
    __tablename__ = "character_traits"
    id = Column(Integer, primary_key=True, autoincrement=True)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    trait_key = Column(String, nullable=False)
    value = Column(Integer, nullable=False)

# 8a. character_personality (#398 / 031): canonical 1:1 personality snapshot.
# Additive table only: create_all creates it (app.py _lifespan) and the
# bootstrap, no alembic, SchemaMeta stays 0.15.0. PK-is-FK on characters.id
# exactly like CharacterProfile/CharacterAppearance. Legacy characters
# without a row read as neutral (revision 0) from the read path — the
# backfill CLI inserts their missing rows; nothing is written implicitly.
# Legacy traits stay a derived projection (R8), never the canonical source.
class CharacterPersonality(Base):
    __tablename__ = "character_personality"
    character_id = Column(String, ForeignKey("characters.id"), primary_key=True)
    schema_version = Column(Integer, nullable=False, default=1)
    sociability = Column(Integer, nullable=False)
    openness = Column(Integer, nullable=False)
    organization = Column(Integer, nullable=False)
    ambition = Column(Integer, nullable=False)
    interests = Column(JSON, nullable=False, default=list)
    source = Column(String, nullable=False)  # preset|custom|biography|import
    source_preset_id = Column(String, nullable=True)
    internal_model = Column(JSON, nullable=True)
    model_version = Column(Integer, nullable=False, default=1)
    rules_version = Column(Integer, nullable=False, default=1)
    revision = Column(Integer, nullable=False, default=1)
    created_at = Column(Integer, nullable=False, default=0)
    updated_at = Column(Integer, nullable=False, default=0)
    __table_args__ = (
        CheckConstraint("sociability BETWEEN 0 AND 100"),
        CheckConstraint("openness BETWEEN 0 AND 100"),
        CheckConstraint("organization BETWEEN 0 AND 100"),
        CheckConstraint("ambition BETWEEN 0 AND 100"),
    )


# 8b. character_personality_presets (#398 / 031): account-owned named
# presets. System presets are code constants (personality.SYSTEM_PRESETS),
# never rows here — they therefore cannot be changed/deleted via API.
# Unique normalized name per account. Additive table only.
class CharacterPersonalityPreset(Base):
    __tablename__ = "character_personality_presets"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    name = Column(String(40), nullable=False)
    name_key = Column(String(40), nullable=False)  # trim+casefold
    sociability = Column(Integer, nullable=False)
    openness = Column(Integer, nullable=False)
    organization = Column(Integer, nullable=False)
    ambition = Column(Integer, nullable=False)
    interests = Column(JSON, nullable=False, default=list)
    source_preset_id = Column(String, nullable=True)
    created_at = Column(Integer, nullable=False, default=0)
    updated_at = Column(Integer, nullable=False, default=0)
    __table_args__ = (
        UniqueConstraint("user_id", "name_key"),
        CheckConstraint("sociability BETWEEN 0 AND 100"),
        CheckConstraint("openness BETWEEN 0 AND 100"),
        CheckConstraint("organization BETWEEN 0 AND 100"),
        CheckConstraint("ambition BETWEEN 0 AND 100"),
    )


# 9. character_needs
class CharacterNeeds(Base):
    __tablename__ = "character_needs"
    character_id = Column(String, ForeignKey("characters.id"), primary_key=True)
    hunger = Column(Float, nullable=False)
    thirst = Column(Float, nullable=False)
    energy = Column(Float, nullable=False)
    hygiene = Column(Float, nullable=False)
    comfort = Column(Float, nullable=False)
    social = Column(Float, nullable=False)
    safety = Column(Float, nullable=False)
    entertainment = Column(Float, nullable=False)
    privacy = Column(Float, nullable=False)
    updated_at = Column(Integer, nullable=False)

# 10. character_health
class CharacterHealth(Base):
    __tablename__ = "character_health"
    character_id = Column(String, ForeignKey("characters.id"), primary_key=True)
    health = Column(Float, nullable=False)
    body_temperature = Column(Float, nullable=False)
    stress = Column(Float, nullable=False)
    pain = Column(Float, default=0.0, nullable=False)
    blood_loss = Column(Float, default=0.0, nullable=False)
    intoxication = Column(Float, default=0.0, nullable=False)

# 11. organizations
class Organization(Base):
    __tablename__ = "organizations"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    name = Column(String, nullable=False)
    type = Column(String, nullable=False)
    leader_character_id = Column(String, ForeignKey("characters.id"), nullable=True)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=True)

# 11a. organization_members
class OrganizationMember(Base):
    __tablename__ = "organization_members"
    id = Column(Integer, primary_key=True, autoincrement=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    role = Column(String, CheckConstraint("role IN ('leader', 'member')"), nullable=False)
    joined_at = Column(Integer, nullable=False)
    __table_args__ = (UniqueConstraint("organization_id", "character_id"),)

# 12. jobs
class Job(Base):
    __tablename__ = "jobs"
    id = Column(Integer, primary_key=True, autoincrement=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    title = Column(String, nullable=False)
    salary = Column(Integer, nullable=False)
    schedule = Column(Text, nullable=False)
    required_skills = Column(Text, nullable=True)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=True)

# 13. character_jobs
class CharacterJob(Base):
    __tablename__ = "character_jobs"
    id = Column(Integer, primary_key=True, autoincrement=True)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    job_id = Column(Integer, ForeignKey("jobs.id"), nullable=False)
    started_at = Column(Integer, nullable=False)

# 14. accounts
class Account(Base):
    __tablename__ = "accounts"
    id = Column(String, primary_key=True, autoincrement=False)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    owner_type = Column(String, nullable=False) # character|organization|world
    owner_id = Column(String, nullable=False)
    balance = Column(Integer, nullable=False)
    created_at = Column(Integer, nullable=False)
    __table_args__ = (UniqueConstraint("owner_type", "owner_id", name="_owner_uc"),)

# 15. transactions
class Transaction(Base):
    __tablename__ = "transactions"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    game_timestamp = Column(Integer, nullable=False)
    from_account_id = Column(String, ForeignKey("accounts.id"), nullable=True)
    to_account_id = Column(String, ForeignKey("accounts.id"), nullable=True)
    amount = Column(Integer, CheckConstraint("amount > 0"), nullable=False)
    reason = Column(Text, nullable=False)
    event_id = Column(Integer, nullable=True)
    balance_from_after = Column(Integer, nullable=True)
    balance_to_after = Column(Integer, nullable=True)

# 16. world_objects
class WorldObject(Base):
    __tablename__ = "world_objects"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    object_type = Column(String, nullable=False)
    subtype = Column(String, nullable=True)
    owner_character_id = Column(String, ForeignKey("characters.id"), nullable=True)
    owner_organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=True)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=False)
    condition = Column(Integer, default=100, nullable=False)
    quantity = Column(Integer, nullable=False)
    object_metadata = Column(Text, nullable=False) # JSON string
    # 011 (§72): probabilistic fire model
    flammability = Column(Float, nullable=False, default=0.1)
    burn_state = Column(String, nullable=False, default="intact")
    # #472 visual memory PR-3A: stable per-instance visual identity token +
    # appearance version. Additive columns; ensure_world_object_visual_columns
    # heals pre-existing DBs and backfills NULL tokens once with uuid4.
    # The partial unique index permits many NULLs but enforces uniqueness of
    # every populated token (never regenerated by the heal).
    visual_instance_id = Column(String(36), nullable=True, default=lambda: str(uuid.uuid4()))
    appearance_version = Column(Integer, nullable=False, default=1, server_default="1")
    __table_args__ = (
        Index(
            "uq_world_objects_visual_instance_id",
            "visual_instance_id",
            unique=True,
            sqlite_where=text("visual_instance_id IS NOT NULL"),
        ),
    )

# 17. resource_balances
class ResourceBalance(Base):
    __tablename__ = "resource_balances"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    resource_key = Column(String, nullable=False)
    owner_type = Column(String, nullable=False) # organization
    owner_id = Column(String, nullable=False)
    quantity = Column(Float, nullable=False)

# 18. character_tasks
class CharacterTask(Base):
    __tablename__ = "character_tasks"
    id = Column(Integer, primary_key=True, autoincrement=True)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    priority = Column(Integer, nullable=False)
    task_type = Column(String, nullable=False)
    target_id = Column(String, nullable=True)
    status = Column(String, nullable=False)
    source = Column(String, nullable=False)
    parameters = Column(Text, nullable=False) # JSON string
    created_at = Column(Integer, nullable=False)
    started_at = Column(Integer, nullable=True)
    ends_at = Column(Integer, nullable=True)
    completed_at = Column(Integer, nullable=True)

# 19. world_events
class WorldEvent(Base):
    __tablename__ = "world_events"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    game_timestamp = Column(Integer, nullable=False)
    event_type = Column(String, nullable=False)
    actor_id = Column(String, nullable=True)
    target_id = Column(String, nullable=True)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=True)
    payload = Column(Text, nullable=False) # JSON string

# 21. relationships
class Relationship(Base):
    __tablename__ = "relationships"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    character_a = Column(String, ForeignKey("characters.id"), nullable=False)
    character_b = Column(String, ForeignKey("characters.id"), nullable=False)
    trust = Column(Float, default=0.0, nullable=False)
    affection = Column(Float, default=0.0, nullable=False)
    respect = Column(Float, default=0.0, nullable=False)
    fear = Column(Float, default=0.0, nullable=False)
    anger = Column(Float, default=0.0, nullable=False)
    attraction = Column(Float, default=0.0, nullable=False)
    romantic_interest = Column(Float, default=0.0, nullable=False)
    familiarity = Column(Float, default=0.0, nullable=False)
    updated_at = Column(Integer, default=0, nullable=False)
    __table_args__ = (
        CheckConstraint("character_a < character_b"),
        CheckConstraint("trust BETWEEN -100 AND 100"),
        CheckConstraint("affection BETWEEN -100 AND 100"),
        CheckConstraint("respect BETWEEN -100 AND 100"),
        CheckConstraint("fear BETWEEN -100 AND 100"),
        CheckConstraint("anger BETWEEN -100 AND 100"),
        CheckConstraint("attraction BETWEEN -100 AND 100"),
        CheckConstraint("romantic_interest BETWEEN -100 AND 100"),
        CheckConstraint("familiarity BETWEEN -100 AND 100"),
        UniqueConstraint("world_id", "character_a", "character_b"),
    )

# 22. relationship_events
class RelationshipEvent(Base):
    __tablename__ = "relationship_events"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    character_a = Column(String, ForeignKey("characters.id"), nullable=False)
    character_b = Column(String, ForeignKey("characters.id"), nullable=False)
    event_type = Column(String, nullable=False)
    impact = Column(Float, nullable=False)
    event_id = Column(Integer, ForeignKey("world_events.id"), nullable=True)
    game_timestamp = Column(Integer, nullable=False)

# 23. world_snapshots
class WorldSnapshot(Base):
    __tablename__ = "world_snapshots"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    game_timestamp = Column(Integer, nullable=False)
    created_real = Column(Text, nullable=False)
    path = Column(Text, nullable=False)
    notes = Column(Text, nullable=True)

# 24. org_laws
class OrgLaw(Base):
    __tablename__ = "org_laws"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    law_key = Column(String, nullable=False)
    enacted_by_character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    enacted_day = Column(Integer, nullable=False)
    enacted_at = Column(Integer, nullable=False)
    __table_args__ = (UniqueConstraint("world_id", "organization_id"),)

# 25. org_law_violations
class OrgLawViolation(Base):
    __tablename__ = "org_law_violations"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    law_key = Column(String, nullable=False)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    game_day = Column(Integer, nullable=False)
    game_timestamp = Column(Integer, nullable=False)
    fine_paid = Column(Integer, nullable=False, default=0)
    event_id = Column(Integer, ForeignKey("world_events.id"), nullable=True)
    __table_args__ = (
        UniqueConstraint("world_id", "organization_id", "law_key", "character_id", "game_day"),
    )

# 26. memories (M4, SPEC §55)
class Memory(Base):
    __tablename__ = "memories"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    event_id = Column(Integer, ForeignKey("world_events.id"), nullable=False)
    memory_type = Column(String, nullable=False)
    importance = Column(Integer, nullable=False)
    emotional_valence = Column(Float, nullable=False, default=0.0)
    summary = Column(Text, nullable=False)
    created_at = Column(Integer, nullable=False)
    last_recalled_at = Column(Integer, nullable=True)

# 27. ai_requests (M4, SPEC §50-51)
class AiRequest(Base):
    __tablename__ = "ai_requests"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    character_id = Column(String, ForeignKey("characters.id"), nullable=True)
    task = Column(String, nullable=False)
    context = Column(JSON, nullable=False, default=dict)
    priority = Column(String, nullable=False)
    status = Column(String, nullable=False, default="pending")
    # #401 W2-D: opaque claim-owner fence token. A consumer that finalizes
    # must present the exact token its claim wrote; a reclaimed request has
    # a different token, so the late worker's conditional write matches no
    # row. Additive column (ensure_ai_request_claim_token_column heals
    # pre-existing DBs; no row rewrites).
    claim_token = Column(String, nullable=True)
    result = Column(JSON, nullable=True)
    error = Column(Text, nullable=True)
    created_at = Column(Integer, nullable=False)
    processed_at = Column(Integer, nullable=True)
    game_timestamp = Column(Integer, nullable=False)

# 28. dialogue_turns (M4, SPEC §49/104-adjacent journal)
class DialogueTurn(Base):
    __tablename__ = "dialogue_turns"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    session_id = Column(String, nullable=False)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    role = Column(String, nullable=False)
    content = Column(Text, nullable=False)
    game_timestamp = Column(Integer, nullable=False)
    request_id = Column(Integer, ForeignKey("ai_requests.id"), nullable=True)

# 29. users (M5, SPEC §81/104)
class User(Base):
    __tablename__ = "users"
    # OIDC SSO: identity = (oidc_issuer, oidc_sub) exact pair — never
    # email/username linking. password_hash is nullable only because the
    # column survives the wipe-first schema reset; no code path hashes or
    # verifies passwords anymore.
    __table_args__ = (
        UniqueConstraint("oidc_issuer", "oidc_sub", name="uq_users_oidc_sub"),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String, nullable=False, unique=True)
    email = Column(String, nullable=False, unique=True)
    password_hash = Column(String, nullable=True)  # legacy column, unused (OIDC only)
    role = Column(String, nullable=False, default="user")  # user|moderator|admin|developer (§82)
    disabled = Column(Boolean, nullable=False, default=False)  # M8 (§84): account moderation
    created_at = Column(Integer, nullable=False)
    oidc_issuer = Column(String, nullable=True)
    oidc_sub = Column(String, nullable=True)
    # Session-generation nonce: minted at user creation, baked into every
    # session token (v:2 `gen` claim) and re-checked against this row —
    # a wipe/re-JIT (or any row replacement) invalidates outstanding tokens.
    session_generation = Column(String, nullable=False, default=lambda: secrets.token_hex(16))


# 016 (§33): crimes — theft/vandalism with witness reports and police resolution
class Crime(Base):
    __tablename__ = "crimes"
    __table_args__ = (
        Index("ix_crimes_world_status", "world_id", "status"),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    crime_type = Column(String, nullable=False)  # theft|vandalism
    actor_character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=False)
    target_object_id = Column(Integer, ForeignKey("world_objects.id"), nullable=True)
    day = Column(Integer, nullable=False)
    status = Column(String, nullable=False, default="unreported")  # unreported|reported|resolved
    resolution = Column(String, nullable=True)  # fine|prison
    created_at = Column(Integer, nullable=False)


# 013: letters/phone — contacts as a communication channel
class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        Index("ix_messages_world_to", "world_id", "to_character_id"),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    from_character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    to_character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    body = Column(Text, nullable=False)
    created_at = Column(Integer, nullable=False)
    read_at = Column(Integer, nullable=True)
    # #482 PR-7a: letter provenance. Nullable BY DESIGN: authored=False,
    # deterministic auto-reply=True, historical rows (pre-column)=NULL
    # (unknown — never inferred from message text; heal adds the column
    # with no backfill).
    is_auto_reply = Column(Boolean, nullable=True)


# 018 (§31): explicit consent for romantic interactions (П1: not LLM-derived)
class InteractionPermission(Base):
    __tablename__ = "interaction_permissions"
    __table_args__ = (
        UniqueConstraint(
            "actor_character_id", "target_character_id",
            "interaction_category", name="uq_consent_pair_category",
        ),
        CheckConstraint(
            "actor_character_id != target_character_id",
            name="ck_consent_not_self",
        ),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    actor_character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    target_character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    interaction_category = Column(String, nullable=False)
    permission = Column(String, nullable=False)
    created_at = Column(Integer, nullable=False)
    updated_at = Column(Integer, nullable=False)


# 012 (§74): player-to-player market offers
class MarketOffer(Base):
    __tablename__ = "market_offers"
    __table_args__ = (
        Index("ix_market_world_status", "world_id", "status"),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    seller_character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    object_id = Column(Integer, ForeignKey("world_objects.id"), nullable=False)
    price = Column(Integer, nullable=False)
    status = Column(String, nullable=False, default="active")  # active|sold|cancelled
    buyer_character_id = Column(String, ForeignKey("characters.id"), nullable=True)
    created_at = Column(Integer, nullable=False)
    closed_at = Column(Integer, nullable=True)


# 010 (§71): daily weather state
class WeatherState(Base):
    __tablename__ = "weather_state"
    __table_args__ = (
        UniqueConstraint("world_id", "day", name="uq_weather_world_day"),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, nullable=False)
    day = Column(Integer, nullable=False)
    temperature = Column(Float, nullable=False)
    wind = Column(Float, nullable=False)
    precipitation = Column(Float, nullable=False)
    cloudiness = Column(Float, nullable=False)
    visibility = Column(Float, nullable=False)
    source = Column(String, nullable=False, default="synthetic")
    real_date = Column(String, nullable=True)


# M8 (§86): administrative action audit
class AdminAuditLog(Base):
    __tablename__ = "admin_audit_log"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, nullable=True)
    admin_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    action = Column(String, nullable=False)
    target_type = Column(String, nullable=False)  # world|user|character|task
    target_id = Column(String, nullable=True)
    payload = Column(JSON, nullable=True)
    wall_created_at = Column(String, nullable=False)

# 30. character_goals (M5, SPEC §62)
class CharacterGoal(Base):
    __tablename__ = "character_goals"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    goal_type = Column(String, nullable=False)
    params = Column(JSON, nullable=False, default=dict)
    status = Column(String, nullable=False, default="queued")  # queued|active|done|failed|cancelled
    deadline_day = Column(Integer, nullable=True)
    source_text = Column(Text, nullable=False)
    task_id = Column(String, ForeignKey("character_tasks.id"), nullable=True)
    created_at = Column(Integer, nullable=False)
    updated_at = Column(Integer, nullable=False)

# 33. character_desires (#90 [A8]): long-term Desire layer — separate from
# the short-term CharacterGoal above. ONE active desire per character is
# enforced in service logic (app/desire/desire.py + the POST endpoint):
# SQLite has no partial unique index, so creating a new active desire marks
# the previous one 'replaced' (replaced_by → the new row id); abandoning
# marks it 'abandoned'. Terminal rows are kept for the audit trail.
class CharacterDesire(Base):
    __tablename__ = "character_desires"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    source_text = Column(String(500), nullable=False)
    catalog_key = Column(String, nullable=True)
    status = Column(String, nullable=False, default="active")  # active|replaced|abandoned
    interpretation = Column(JSON, nullable=False, default=dict)
    created_at = Column(Integer, nullable=False)
    updated_at = Column(Integer, nullable=False)
    replaced_by = Column(Integer, nullable=True)  # CharacterDesire.id

# #400 W2-A (026 §6): short-lived wish/intention layer between motivation and
# execution. A wish is a PROPOSAL with grounded action/params, a verifiable
# reason and a semantic dedup key; only an explicit owner command turns it into
# a CharacterTask (W2-B service). Additive only: create_all creates the table;
# no ALTER of existing rows. All game boundaries are integer game minutes.
# status: proposed|accepted|running|completed|failed|cancelled|deferred|expired|
#         superseded|unavailable (accepted = task exists but has NOT started;
#         running is set only on activation).
class CharacterWish(Base):
    __tablename__ = "character_wishes"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    status = Column(String, nullable=False, default="proposed")
    source_text = Column(Text, nullable=False)
    action_type = Column(String, nullable=False)
    params = Column(JSON, nullable=False, default=dict)
    reason = Column(Text, nullable=False)
    dedup_key = Column(String, nullable=False)
    context_revision = Column(Integer, nullable=False)
    authority_epoch = Column(Integer, nullable=False)
    created_game = Column(Integer, nullable=False)
    valid_until_game = Column(Integer, nullable=True)
    deferred_until_game = Column(Integer, nullable=True)
    task_id = Column(Integer, ForeignKey("character_tasks.id"), nullable=True)
    terminal_reason = Column(Text, nullable=True)
    created_at = Column(Integer, nullable=False, default=lambda: 0)
    updated_at = Column(Integer, nullable=False, default=lambda: 0)
    __table_args__ = (
        Index("ix_character_wishes_character_dedup", "character_id", "dedup_key"),
        Index("ix_character_wishes_task", "task_id"),
    )


# 31. dialogue_sessions (M5, SPEC §63)
class DialogueSession(Base):
    __tablename__ = "dialogue_sessions"
    id = Column(String, primary_key=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    npc_id = Column(String, ForeignKey("characters.id"), nullable=False)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=True)
    started_at = Column(Integer, nullable=False)
    ended_at = Column(Integer, nullable=True)
    context = Column(JSON, nullable=False, default=dict)

# 32. dialogue_messages (M5, SPEC §63-64)
class DialogueMessage(Base):
    __tablename__ = "dialogue_messages"
    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(String, ForeignKey("dialogue_sessions.id"), nullable=False)
    sender = Column(String, nullable=False)  # user|npc|system
    content = Column(Text, nullable=False)
    suggested_responses = Column(JSON, nullable=True)
    game_timestamp = Column(Integer, nullable=False)
    # #196: per-row reply provenance — user|llm|fallback. Nullable=False BY
    # DESIGN: the ALTER in ensure_dialogue_source_column back-fills DEFAULT
    # 'fallback' onto pre-#196 rows (then rewrites legacy user rows to
    # 'user' — sender is authoritative for them). New ORM rows default to
    # "fallback" here; the insert seam records the resolved source.
    source = Column(String, nullable=False, default="fallback")

class VisualAsset(Base):
    """M6 (SPEC §68): generated visual asset. scene_descriptor is structured (§67)."""
    __tablename__ = "visual_assets"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    asset_type = Column(String, nullable=False)  # portrait|scene
    character_id = Column(String, ForeignKey("characters.id"), nullable=True)
    location_id = Column(String, ForeignKey("locations.id"), nullable=True)
    object_id = Column(String, ForeignKey("world_objects.id"), nullable=True)
    scene_descriptor = Column(JSON, nullable=False)  # §67 structured, not just prompt
    prompt = Column(Text, nullable=False)
    storage_path = Column(String, nullable=False, unique=True)  # relative, traversal-safe
    seed = Column(Integer, nullable=False)
    model = Column(String, nullable=False)
    lora = Column(String, nullable=True)
    canonical = Column(Boolean, nullable=False, default=False)  # §69
    created_at = Column(String, nullable=False)


class VisualReference(Base):
    """020 P3: user-uploaded visual reference. Guidance only — never a
    simulation fact, never fed to the LLM. Original bytes are stored
    unconverted via VisualReferenceStore (app/visual/refstore.py)."""
    __tablename__ = "visual_references"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    mime = Column(String, nullable=False)  # image/png|image/jpeg (magic-derived)
    size_bytes = Column(Integer, nullable=False)
    storage_path = Column(String, nullable=False, unique=True)  # relative, traversal-safe
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class VisualObservationRender(Base):
    """#472 visual memory PR-3A: shared render job/result for one observation
    scope. Unique (world_id, scope_key, dedupe_key): public scopes can share a
    render across observers, private character scopes cannot. status is the
    closed lifecycle pending|ready|failed|unavailable; a ready row MUST carry
    storage_path (CHECK). Claim/finalize is fenced by claim_token CAS."""
    __tablename__ = "visual_observation_renders"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    dedupe_key = Column(String(64), nullable=False)
    scope_key = Column(String, nullable=False)
    status = Column(String, nullable=False, default="pending")
    snapshot = Column(JSON, nullable=False)
    visible_state_hash = Column(String(64), nullable=False)
    provenance = Column(JSON, nullable=False)
    storage_path = Column(String, nullable=True, unique=True)
    content_sha256 = Column(String(64), nullable=True)
    size_bytes = Column(Integer, nullable=True)
    claim_token = Column(String, nullable=True)
    claimed_at = Column(DateTime, nullable=True)
    attempt = Column(Integer, nullable=False, default=1, server_default="1")
    prompt_attempted_at = Column(DateTime, nullable=True)
    error_code = Column(String, nullable=True)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow)
    completed_at = Column(DateTime, nullable=True)
    __table_args__ = (
        UniqueConstraint(
            "world_id", "scope_key", "dedupe_key",
            name="uq_visual_observation_renders_key",
        ),
        CheckConstraint(
            "status IN ('pending', 'ready', 'failed', 'unavailable')",
            name="ck_visual_observation_renders_status",
        ),
        CheckConstraint(
            "status != 'ready' OR storage_path IS NOT NULL",
            name="ck_visual_observation_renders_ready_storage",
        ),
        Index(
            "ix_vor_world_status_created",
            "world_id", "status", "created_at", "id",
        ),
        Index(
            "ix_vor_world_status_claimed",
            "world_id", "status", "claimed_at",
        ),
    )


class VisualObservation(Base):
    """#472 visual memory PR-3A: one observer's normalized snapshot of a
    visible target, pointing at its render/asset row (asset_id FK
    visual_observation_renders.id). Unique per (world, observer, dedupe);
    self-FK parent_observation_id records inherited snapshot lineage."""
    __tablename__ = "visual_observations"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    observer_character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    dedupe_key = Column(String(64), nullable=False)
    target_kind = Column(String, nullable=False)
    target_id = Column(String, nullable=True)
    target_instance_id = Column(String, nullable=True)
    appearance_version = Column(String, nullable=True)
    parent_observation_id = Column(
        Integer, ForeignKey("visual_observations.id"), nullable=True)
    area = Column(JSON, nullable=False)
    camera = Column(JSON, nullable=False)
    snapshot = Column(JSON, nullable=False)
    visible_state_hash = Column(String(64), nullable=False)
    asset_id = Column(
        Integer, ForeignKey("visual_observation_renders.id"), nullable=False)
    access_scope = Column(String, nullable=False, default="private", server_default="private")
    fragment_path = Column(String, nullable=True, unique=True)
    captured_game_ts = Column(Integer, nullable=False)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    stale_at = Column(DateTime, nullable=True)
    stale_reason = Column(String, nullable=True)
    __table_args__ = (
        UniqueConstraint(
            "world_id", "observer_character_id", "dedupe_key",
            name="uq_visual_observations_observer_key",
        ),
        CheckConstraint(
            "target_kind IN ('world_object', 'character', 'location', 'region', 'creature')",
            name="ck_visual_observations_target_kind",
        ),
        Index(
            "ix_visual_observations_world_observer_id_desc",
            "world_id", "observer_character_id", text("id DESC"),
        ),
        Index("ix_visual_observations_asset", "asset_id"),
        Index("ix_visual_observations_parent", "parent_observation_id"),
    )


class ExternalLocation(Base):
    """M7 (SPEC §38): external world entity — conditionally simulated, no physics."""
    __tablename__ = "external_locations"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    name = Column(String, nullable=False)
    # hospital|university|hardware_store|government|port|bank|supermarket
    ext_type = Column(String, nullable=False)
    description = Column(Text, nullable=True)


class ExternalService(Base):
    """M7: a purchasable service at an external location (fixed price, §74-style)."""
    __tablename__ = "external_services"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    external_location_id = Column(Integer, ForeignKey("external_locations.id"), nullable=False)
    service_type = Column(String, nullable=False)  # treatment|purchase|visit|registration|transfer
    item_type = Column(String, nullable=True)  # for purchase services
    price = Column(Integer, nullable=False, default=0)
    heal_amount = Column(Float, nullable=True)  # for treatment
    duration_minutes = Column(Integer, nullable=False, default=30)
    # 013: supply/demand multiplier (default 1.0 — keystone П2)
    price_multiplier = Column(Float, nullable=False, default=1.0)


class ExternalContact(Base):
    """M7 (§106): biographical connection of a character to the external world."""
    __tablename__ = "external_contacts"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    contact_type = Column(String, nullable=False)  # family|friend|colleague|official
    name = Column(String, nullable=False)
    external_location_id = Column(Integer, ForeignKey("external_locations.id"), nullable=True)
    note = Column(Text, nullable=True)


# 182: partnership — authoritative mutual declaration («объявить пару»).
# Rows are created ONLY by POST /characters/{target_id}/partnership under a
# deterministic NPC agreement rule (affection threshold, adults, no LLM).
# v1 has no breakup: a row is never revoked, so the canonical pair is
# permanent. Constraint pattern copied from Relationship (canonical pair
# character_a_id < character_b_id, unique per world).
class Partnership(Base):
    __tablename__ = "partnerships"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    character_a_id = Column(String, ForeignKey("characters.id"), nullable=False)
    character_b_id = Column(String, ForeignKey("characters.id"), nullable=False)
    created_at = Column(Integer, nullable=False)  # game timestamp
    __table_args__ = (
        CheckConstraint("character_a_id < character_b_id"),
        UniqueConstraint("world_id", "character_a_id", "character_b_id"),
        # Per-character singleton at the DB level (#182 review): two
        # concurrent proposals to the same NPC produce DIFFERENT canonical
        # pairs, so the pair UniqueConstraint never fires — each side is
        # pinned by its own unique index instead.
        Index("uq_partnerships_world_a", "world_id", "character_a_id", unique=True),
        Index("uq_partnerships_world_b", "world_id", "character_b_id", unique=True),
    )


# #399 (032 presence/authority): canonical server-side presence state. DORMANT
# in PR2 — nothing in app startup/API/ticker reads or writes these tables yet.
# Additive only: create_all creates them; no alembic, no ALTER of existing
# tables. Durable lease row is keyed by character (one authority epoch per
# owner-character); tabs are separate participant rows and never a source of
# authority. All *_at fields are real UTC epoch seconds, never game time.
class CharacterPresence(Base):
    __tablename__ = "character_presence"
    character_id = Column(String, ForeignKey("characters.id"), primary_key=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    state = Column(String, nullable=False, default="ABSENT")  # NPC|ABSENT|PRESENT|UNAVAILABLE
    epoch = Column(Integer, nullable=False, default=0)
    runtime_generation = Column(String, nullable=True)  # process/installation marker
    session_generation = Column(String, nullable=True)  # account-level token generation
    joined_game_timestamp = Column(Integer, nullable=True)  # boundary G of the current lease
    event_cursor = Column(Integer, nullable=True)  # event journal position at G
    last_heartbeat_at = Column(Float, nullable=True)  # UTC seconds
    expires_at = Column(Float, nullable=True)  # UTC seconds, inclusive expiry
    updated_at = Column(Float, nullable=False)
    __table_args__ = (
        CheckConstraint(
            "state IN ('NPC', 'ABSENT', 'PRESENT', 'UNAVAILABLE')",
            name="ck_character_presence_state",
        ),
        CheckConstraint("epoch >= 0", name="ck_character_presence_epoch"),
    )


# #399 (032): one row per live browser tab/instance holding the lease. The
# authorization epoch lives on CharacterPresence; participants only extend the
# same lease. Expired-participant sweeps scan expires_at.
class CharacterPresenceParticipant(Base):
    __tablename__ = "character_presence_participants"
    id = Column(Integer, primary_key=True, autoincrement=True)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    client_instance_id = Column(String, nullable=False)
    session_generation = Column(String, nullable=False)
    joined_at = Column(Float, nullable=False)  # UTC seconds
    last_heartbeat_at = Column(Float, nullable=False)  # UTC seconds
    expires_at = Column(Float, nullable=False)  # UTC seconds
    left_at = Column(Float, nullable=True)  # UTC seconds; NULL = still participating
    __table_args__ = (
        UniqueConstraint("character_id", "client_instance_id"),
        Index("ix_character_presence_participants_expires", "expires_at"),
    )


# #399 (032): append-only transition journal. Rows are never updated/deleted by
# convention; each presence transition appends exactly one row.
class CharacterPresenceEvent(Base):
    __tablename__ = "character_presence_events"
    id = Column(Integer, primary_key=True, autoincrement=True)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    from_state = Column(String, nullable=False)
    to_state = Column(String, nullable=False)
    epoch = Column(Integer, nullable=False)
    runtime_generation = Column(String, nullable=True)
    game_timestamp = Column(Integer, nullable=False)
    event_cursor = Column(Integer, nullable=True)
    reason = Column(String, nullable=False)
    created_at = Column(Float, nullable=False)  # UTC seconds


# #399 (032): fencing token attached to a task created/accepted under a given
# authority epoch. chain_id links dependent steps (#400/#401); nullable for now.
class CharacterTaskAuthority(Base):
    __tablename__ = "character_task_authority"
    task_id = Column(Integer, ForeignKey("character_tasks.id"), primary_key=True)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    authority_epoch = Column(Integer, nullable=False)
    chain_id = Column(String, nullable=True)
    source = Column(String, nullable=False)
    created_at = Column(Float, nullable=False)  # UTC seconds


# #399 (032): idempotent command receipt. Same (character, key) + same payload
# hash replays the recorded outcome; a different payload hash is a conflict.
class CharacterCommandReceipt(Base):
    __tablename__ = "character_command_receipts"
    id = Column(Integer, primary_key=True, autoincrement=True)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    session_generation = Column(String, nullable=False)
    authority_epoch = Column(Integer, nullable=False)
    idempotency_key = Column(String, nullable=False)
    payload_hash = Column(String, nullable=False)
    outcome_json = Column(Text, nullable=False)
    created_at = Column(Float, nullable=False)  # UTC seconds
    __table_args__ = (
        UniqueConstraint("character_id", "idempotency_key"),
        Index("ix_character_command_receipts_owner_character", "owner_id", "character_id"),
    )


# #481 PR-2A: common idempotency receipt for player commands. Additive only:
# create_all creates it, SchemaMeta stays 0.15.0, no backfill. Same
# (character_id, idempotency_key) replays the recorded HTTP outcome; a
# different payload hash is a conflict. No automatic deletion/TTL.
class CommandReceipt(Base):
    __tablename__ = "command_receipts"
    id = Column(Integer, primary_key=True, autoincrement=True)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    idempotency_key = Column(String, nullable=False)
    payload_hash = Column(String, nullable=False)
    route = Column(String, nullable=False)
    http_status = Column(Integer, nullable=False)
    outcome_json = Column(Text, nullable=False)
    game_timestamp = Column(Integer, nullable=False)
    event_cursor = Column(Integer, nullable=False)
    created_at = Column(Float, nullable=False)  # UTC seconds
    __table_args__ = (
        UniqueConstraint("character_id", "idempotency_key"),
        Index("ix_command_receipts_owner_character", "owner_id", "character_id"),
    )


# #481 PR-2A: durable acknowledged return-snapshot checkpoint (one row per
# character). The OFF-mode return boundary is the last checkpoint acknowledged
# by the client, never an inferred disconnect instant. Additive only.
class CharacterReturnCheckpoint(Base):
    __tablename__ = "character_return_checkpoints"
    character_id = Column(String, ForeignKey("characters.id"), primary_key=True)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    event_id = Column(Integer, nullable=False)
    game_timestamp = Column(Integer, nullable=False)
    acknowledged_at = Column(Float, nullable=False)  # UTC seconds


# #399 PR4 A1: durable runtime-generation singleton. ONE row (id=1) holds the
# currently published runtime generation; the ticker flock owner is the only
# writer (ticker._publish_runtime_generation). Additive only: create_all
# creates it; no alembic, no ALTER of existing tables, no data backfill.
class PresenceRuntimeState(Base):
    __tablename__ = "presence_runtime_state"
    id = Column(Integer, primary_key=True)  # singleton: always 1
    generation = Column(String, nullable=False)  # published runtime generation
    published_at = Column(Float, nullable=False)  # UTC seconds


# #477 PR-6: resident creatures of a world (the Exila concierge cat). Additive:
# create_all creates the table, SchemaMeta stays 0.15.0. One row per world for
# the exila kind (partial unique index; SQLite supports it natively).
class WorldCreature(Base):
    __tablename__ = "world_creatures"
    id = Column(String, primary_key=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    kind = Column(String, nullable=False)
    name = Column(String, nullable=False)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=True)
    state = Column(String, nullable=False)
    schedule_seed = Column(Integer, nullable=False, default=0)
    descriptor_text = Column(Text, nullable=False, default="")
    interactions_count = Column(Integer, nullable=False, default=0)
    last_interaction_ts = Column(Integer, nullable=True)
    # #477 PR-6 review D2: schedule reconciliation cursor + autonomous approach
    # window dedupe key (additive columns; heal below covers pre-review DBs).
    last_reconciled_ts = Column(Integer, nullable=True)
    approach_window_key = Column(String, nullable=True)
    created_at = Column(Integer, nullable=False, default=0)
    updated_at = Column(Integer, nullable=False, default=0)
    __table_args__ = (
        Index(
            "uq_world_creatures_exila_world",
            "world_id",
            unique=True,
            sqlite_where=text("kind = 'exila'"),
        ),
    )


# #482 PR-7a: paper diary — one projected entry per owned character and
# source fact. Additive only: create_all creates the table, SchemaMeta stays
# 0.15.0. No prose/payloads/paths here — title/body are rendered read-side
# from the authoritative source row; the unique key makes live projection and
# bounded backfill retry-safe/idempotent.
class DiaryEntry(Base):
    __tablename__ = "diary_entries"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    kind = Column(String, nullable=False)
    source_type = Column(String, nullable=False)  # task|event|observation
    source_id = Column(Integer, nullable=False)
    game_timestamp = Column(Integer, nullable=False)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    __table_args__ = (
        UniqueConstraint(
            "world_id", "character_id", "source_type", "source_id",
            name="uq_diary_entries_source",
        ),
        CheckConstraint(
            "source_type IN ('task', 'event', 'observation')",
            name="ck_diary_entries_source_type",
        ),
        Index(
            "ix_diary_entries_world_character_id_desc",
            "world_id", "character_id", text("id DESC"),
        ),
    )


# #478 PR-7b: local chat at a location — a private channel (no world event,
# no WS broadcast; only GET/POST /locations/{id}/chat). Additive only:
# create_all creates the table, SchemaMeta stays 0.15.0.
class ChatMessage(Base):
    __tablename__ = "chat_messages"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=False)
    sender_character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    body = Column(Text, nullable=False)
    game_timestamp = Column(Integer, nullable=False)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    __table_args__ = (
        Index("ix_chat_messages_world_location_id", "world_id", "location_id", "id"),
    )


# #478 PR-7b: player-written reminders claimed by the client on entry.
# delivered_at is the game timestamp of the atomic claim (NULL = pending).
# Additive only: create_all creates the table, SchemaMeta stays 0.15.0.
class Reminder(Base):
    __tablename__ = "reminders"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    text = Column(Text, nullable=False)
    due_game_ts = Column(Integer, nullable=False)
    delivered_at = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    __table_args__ = (
        Index(
            "ix_reminders_due",
            "world_id", "character_id", "delivered_at", "due_game_ts", "id",
        ),
    )


# #480 PR-8a: NPC offers (help_unload / evening_fish). Additive: create_all
# creates the table, SchemaMeta stays 0.15.0. task_id is a nullable FK to
# character_tasks; crate/gift/observation references are plain ints (no FK
# cycles). Account deletion removes offers before tasks/characters.
class NpcOffer(Base):
    __tablename__ = "npc_offers"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    npc_character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    player_character_id = Column(String, ForeignKey("characters.id"), nullable=False)
    kind = Column(String, nullable=False)
    game_day = Column(Integer, nullable=False)
    state = Column(String, nullable=False)
    task_id = Column(Integer, ForeignKey("character_tasks.id"), nullable=True)
    crate_id = Column(Integer, nullable=True)
    gift_object_id = Column(Integer, nullable=True)
    observation_id = Column(Integer, nullable=True)
    expires_game_ts = Column(Integer, nullable=False)
    created_at = Column(Integer, nullable=False, default=0)
    updated_at = Column(Integer, nullable=False, default=0)
    __table_args__ = (
        UniqueConstraint(
            "world_id", "npc_character_id", "player_character_id",
            "kind", "game_day", name="uq_npc_offers_day",
        ),
        Index(
            "uq_npc_offers_task_id",
            "task_id",
            unique=True,
            sqlite_where=text("task_id IS NOT NULL"),
        ),
        CheckConstraint(
            "kind IN ('help_unload', 'evening_fish')",
            name="ck_npc_offers_kind",
        ),
        CheckConstraint(
            "state IN ('offered', 'accepted', 'completed', 'expired', "
            "'declined', 'failed', 'cancelled')",
            name="ck_npc_offers_state",
        ),
    )


# #529 (society S1): private resident state — skills/habits/mood/aspiration
# plus the current plan (JSON). PK-is-FK on characters.id exactly like
# CharacterProfile/CharacterPersonality; world is reached via Character.
# Additive table only: create_all creates it, SchemaMeta stays 0.15.0, no
# backfill. Initial dispositions stay in CharacterPersonality; this table
# never duplicates them. Missing skill = unknown, never implicit expertise.
class ResidentState(Base):
    __tablename__ = "resident_state"
    character_id = Column(String, ForeignKey("characters.id"), primary_key=True)
    schema_version = Column(Integer, nullable=False, default=1)
    revision = Column(Integer, nullable=False, default=0)
    updated_game = Column(Integer, nullable=False, default=0)
    skills = Column(JSON, nullable=False, default=dict)
    habits = Column(JSON, nullable=False, default=dict)
    mood = Column(JSON, nullable=False, default=dict)
    aspiration = Column(JSON, nullable=True)
    plan = Column(JSON, nullable=True)


# #530 (society S2): personal knowledge + directed attitudes. Additive
# tables only: create_all creates them, SchemaMeta stays 0.15.0, no
# backfill. Knowledge is DIRECTED (knower -> subject) and never reuses
# the symmetric Relationship row. Absence of a row is "unknown", never
# a negation. Evidence identity is normalized (knower, proposition,
# source kind, root event, source actor) so a telling and a direct
# observation of the same root never double-count.
class ResidentKnowledge(Base):
    __tablename__ = "resident_knowledge"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    knower_id = Column(String, ForeignKey("characters.id"), nullable=False)
    subject_id = Column(String, ForeignKey("characters.id"), nullable=False)
    predicate = Column(String, nullable=False)
    proposition_key = Column(String, nullable=False)
    source_kind = Column(String, nullable=False)
    # #530 fix round: root/source are NOT NULL so the evidence
    # uniqueness identity can never be bypassed by NULL semantics
    # (SQLite treats NULLs as distinct in unique indexes).
    source_actor_id = Column(String, ForeignKey("characters.id"), nullable=False)
    root_event_id = Column(Integer, ForeignKey("world_events.id"), nullable=False)
    acquired_event_id = Column(Integer, ForeignKey("world_events.id"), nullable=True)
    occurred_game = Column(Integer, nullable=False, default=0)
    learned_game = Column(Integer, nullable=False, default=0)
    access_scope = Column(String, nullable=False, default="private")
    confidence = Column(Float, nullable=False, default=0.0)
    status = Column(String, nullable=False, default="active")
    resolution_event_id = Column(Integer, ForeignKey("world_events.id"), nullable=True)
    revision = Column(Integer, nullable=False, default=0)
    __table_args__ = (
        UniqueConstraint(
            "world_id", "knower_id", "proposition_key", "source_kind",
            "root_event_id", "source_actor_id",
            name="uq_resident_knowledge_evidence",
        ),
        CheckConstraint(
            "source_kind IN ('participation', 'observation', 'telling', 'assumption')",
            name="ck_resident_knowledge_source",
        ),
        CheckConstraint(
            "status IN ('active', 'refuted', 'confirmed')",
            name="ck_resident_knowledge_status",
        ),
        CheckConstraint(
            "confidence BETWEEN 0 AND 1",
            name="ck_resident_knowledge_confidence",
        ),
        Index("ix_resident_knowledge_knower_subject",
              "world_id", "knower_id", "subject_id", "predicate"),
    )


# #530 (society S2): directed attitude of one resident toward another.
# Distinct from the symmetric Relationship scalars: from_id -> to_id is
# personal (Anna may trust the helper while a distant resident does
# not know them at all). Bounded trust/respect, recomputed from
# admitted evidence on read/write by social/knowledge.py.
class ResidentAttitude(Base):
    __tablename__ = "resident_attitudes"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    from_id = Column(String, ForeignKey("characters.id"), nullable=False)
    to_id = Column(String, ForeignKey("characters.id"), nullable=False)
    trust = Column(Float, nullable=False, default=0.0)
    respect = Column(Float, nullable=False, default=0.0)
    revision = Column(Integer, nullable=False, default=0)
    last_evidence_event_id = Column(Integer, ForeignKey("world_events.id"), nullable=True)
    last_reaction_event_id = Column(Integer, ForeignKey("world_events.id"), nullable=True)
    updated_game = Column(Integer, nullable=False, default=0)
    __table_args__ = (
        UniqueConstraint("world_id", "from_id", "to_id",
                         name="uq_resident_attitudes_pair"),
        CheckConstraint("from_id != to_id", name="ck_resident_attitudes_distinct"),
        CheckConstraint("trust BETWEEN -100 AND 100",
                        name="ck_resident_attitudes_trust"),
        CheckConstraint("respect BETWEEN -100 AND 100",
                        name="ck_resident_attitudes_respect"),
    )


# #532 (society S3): private resident proposals / agreements. Additive
# table only: create_all creates it, SchemaMeta stays 0.15.0, no backfill.
# One row per (world, initiator, recipient, kind, game_day); contents are
# strictly private (never a world-event payload). NPC states:
# offered -> declined|postponed|accepted -> running -> completed|failed
# (unstarted may expire). Player invitations: offered -> declined|expired.
# Host/guest task links are unique when present. Account deletion removes
# proposals before tasks/characters.
class ResidentProposal(Base):
    __tablename__ = "resident_proposals"
    id = Column(Integer, primary_key=True, autoincrement=True)
    world_id = Column(String, ForeignKey("worlds.id"), nullable=False)
    initiator_id = Column(String, ForeignKey("characters.id"), nullable=False)
    recipient_id = Column(String, ForeignKey("characters.id"), nullable=False)
    kind = Column(String, nullable=False)
    motive_code = Column(String, nullable=False)
    params = Column(JSON, nullable=True)
    decision = Column(String, nullable=True)
    reason_code = Column(String, nullable=True)
    state = Column(String, nullable=False)
    game_day = Column(Integer, nullable=False)
    created_at = Column(Integer, nullable=False, default=0)
    deadline_at = Column(Integer, nullable=False, default=0)
    updated_at = Column(Integer, nullable=False, default=0)
    host_task_id = Column(Integer, ForeignKey("character_tasks.id"), nullable=True)
    guest_task_id = Column(Integer, ForeignKey("character_tasks.id"), nullable=True)
    outcome_event_id = Column(Integer, ForeignKey("world_events.id"), nullable=True)
    __table_args__ = (
        UniqueConstraint(
            "world_id", "initiator_id", "recipient_id", "kind", "game_day",
            name="uq_resident_proposals_day",
        ),
        Index(
            "uq_resident_proposals_host_task_id",
            "host_task_id",
            unique=True,
            sqlite_where=text("host_task_id IS NOT NULL"),
        ),
        Index(
            "uq_resident_proposals_guest_task_id",
            "guest_task_id",
            unique=True,
            sqlite_where=text("guest_task_id IS NOT NULL"),
        ),
        CheckConstraint(
            "kind IN ('shared_meal', 'player_contact')",
            name="ck_resident_proposals_kind",
        ),
        CheckConstraint(
            "state IN ('offered', 'declined', 'postponed', 'accepted', "
            "'running', 'completed', 'failed', 'expired')",
            name="ck_resident_proposals_state",
        ),
        CheckConstraint(
            "initiator_id != recipient_id",
            name="ck_resident_proposals_distinct",
        ),
    )


def create_engine_factory(settings: Settings):
    engine = create_engine(
        f"sqlite:///{settings.persistence.db_path}",
        connect_args={
            "check_same_thread": False,
            # #151 (single-writer safety): the live tick driver shares the
            # DB file with request handlers. sqlite3's connect timeout is
            # the busy timeout — a briefly blocked writer waits instead of
            # raising "database is locked"; the ticker also logs-and-retries
            # on its next beat.
            "timeout": 15.0,
        },
    )

    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine

def ensure_world_creature_columns(bind) -> None:
    """#477 PR-6 review additive schema self-heal (same discipline as the
    #205/#196/#472 heals in create_app._lifespan): create_all never alters an
    existing table, so a world_creatures table created before the review
    columns gets last_reconciled_ts / approach_window_key via PRAGMA-gated
    ADD COLUMN. Idempotent; accepts an Engine or a Connection."""
    from sqlalchemy import Engine, text

    def _run(conn):
        rows = conn.execute(text("PRAGMA table_info(world_creatures)")).fetchall()
        if not rows:
            return
        columns = {row[1] for row in rows}
        if "last_reconciled_ts" not in columns:
            conn.execute(text(
                "ALTER TABLE world_creatures ADD COLUMN last_reconciled_ts INTEGER"))
        if "approach_window_key" not in columns:
            conn.execute(text(
                "ALTER TABLE world_creatures ADD COLUMN approach_window_key VARCHAR"))

    if isinstance(bind, Engine):
        with bind.begin() as conn:
            _run(conn)
    else:
        _run(bind)


def ensure_message_is_auto_reply_column(bind) -> None:
    """#482 PR-7a additive schema self-heal: pre-existing DBs have a
    `messages` table without `is_auto_reply`. create_all is additive-only for
    tables, never columns; this PRAGMA-gated ALTER adds a nullable BOOLEAN
    with NO row rewrite/backfill — legacy rows stay NULL (unknown provenance;
    never inferred from text). Idempotent; accepts an Engine or Connection."""
    from sqlalchemy import Engine, text

    def _run(conn):
        rows = conn.execute(text("PRAGMA table_info(messages)")).fetchall()
        if not rows:
            return
        if any(row[1] == "is_auto_reply" for row in rows):
            return
        conn.execute(text(
            "ALTER TABLE messages ADD COLUMN is_auto_reply BOOLEAN"))

    if isinstance(bind, Engine):
        with bind.begin() as conn:
            _run(conn)
    else:
        _run(bind)


def ensure_outfit_column(bind) -> None:
    """#205 additive schema self-heal (same discipline as the B2-review F3
    table self-heal in create_app._lifespan): a pre-#205 dev/prod DB has a
    `characters` table without the `outfit` column, and create_all is
    additive-only for TABLES — it never alters existing ones. Idempotent:
    a PRAGMA table_info check gates the ALTER. SQLite back-fills the
    non-NULL DEFAULT 'auto' onto existing rows when the column is added, so
    healed rows read 'auto'; only rows created in the edge window between
    create_all-without-heal and the heal can hold NULL — the descriptor
    resolver reads NULL-or-'auto' alike as "auto" (pre-#205 prompt bytes).
    Accepts an Engine or a Connection (SQLAlchemy 2.0 removed
    Engine.execute)."""
    from sqlalchemy import Engine, text

    def _run(conn):
        rows = conn.execute(text("PRAGMA table_info(characters)")).fetchall()
        if not rows:
            # No characters table yet — create_all creates it with the column.
            return
        if any(row[1] == "outfit" for row in rows):
            return
        conn.execute(text(
            "ALTER TABLE characters ADD COLUMN outfit VARCHAR DEFAULT 'auto'"))

    if isinstance(bind, Engine):
        with bind.begin() as conn:
            _run(conn)
    else:
        _run(bind)


def ensure_dialogue_source_column(bind) -> None:
    """#196 additive schema self-heal (same discipline as the #205
    characters.outfit heal in create_app._lifespan): a pre-#196 dev/prod DB
    has a `dialogue_messages` table without the `source` column, and
    create_all is additive-only for TABLES — it never alters existing ones.
    Idempotent: a PRAGMA table_info check gates the ALTER. SQLite back-fills
    the non-NULL DEFAULT 'fallback' onto existing rows when the column is
    added; one UPDATE then rewrites legacy user rows to 'user' — the sender
    column is authoritative for them. Legacy NPC rows keep 'fallback' (the
    conservative unknown-provenance default: their true origin — llm or
    fallback template — is not recoverable). Accepts an Engine or a
    Connection (SQLAlchemy 2.0 removed Engine.execute)."""
    from sqlalchemy import Engine, text

    def _run(conn):
        rows = conn.execute(text("PRAGMA table_info(dialogue_messages)")).fetchall()
        if not rows:
            # No dialogue_messages table yet — create_all creates it with the column.
            return
        if any(row[1] == "source" for row in rows):
            return
        conn.execute(text(
            "ALTER TABLE dialogue_messages ADD COLUMN source TEXT NOT NULL DEFAULT 'fallback'"))
        # Sender-aware backfill (#196): legacy user rows read 'user'.
        conn.execute(text(
            "UPDATE dialogue_messages SET source = 'user' WHERE sender = 'user'"))

    if isinstance(bind, Engine):
        with bind.begin() as conn:
            _run(conn)
    else:
        _run(bind)


def ensure_ai_request_claim_token_column(bind) -> None:
    """#401 W2-D additive schema self-heal (same discipline as the #205
    characters.outfit / #196 dialogue_messages.source heals in
    create_app._lifespan): a pre-#401 dev/prod DB has an `ai_requests`
    table without the `claim_token` column, and create_all is
    additive-only for TABLES — it never alters existing ones. Idempotent:
    a PRAGMA table_info check gates the ALTER. Nullable with no default
    and no row rewrite: legacy rows read NULL (never claimed). Accepts an
    Engine or a Connection (SQLAlchemy 2.0 removed Engine.execute)."""
    from sqlalchemy import Engine, text

    def _run(conn):
        rows = conn.execute(text("PRAGMA table_info(ai_requests)")).fetchall()
        if not rows:
            # No ai_requests table yet — create_all creates it with the column.
            return
        if any(row[1] == "claim_token" for row in rows):
            return
        conn.execute(text(
            "ALTER TABLE ai_requests ADD COLUMN claim_token VARCHAR"))

    if isinstance(bind, Engine):
        with bind.begin() as conn:
            _run(conn)
    else:
        _run(bind)


def ensure_world_object_visual_columns(bind) -> None:
    """#472 visual memory PR-3A additive schema self-heal (same discipline as
    the #205/#196/#401 heals in create_app._lifespan): a pre-#472 DB has a
    `world_objects` table without `visual_instance_id` / `appearance_version`,
    and create_all is additive-only for TABLES — it never alters existing
    ones. Idempotent: PRAGMA table_info gates each ADD COLUMN, the partial
    unique index uses IF NOT EXISTS, and only rows whose token is still NULL
    are backfilled — an already-populated token is NEVER regenerated.
    Accepts an Engine or a Connection (SQLAlchemy 2.0 removed Engine.execute).
    """
    from sqlalchemy import Engine

    def _run(conn):
        rows = conn.execute(text("PRAGMA table_info(world_objects)")).fetchall()
        if not rows:
            # No world_objects table yet — create_all creates it with the columns.
            return
        columns = {row[1] for row in rows}
        if "visual_instance_id" not in columns:
            conn.execute(text(
                "ALTER TABLE world_objects ADD COLUMN visual_instance_id VARCHAR(36)"))
        if "appearance_version" not in columns:
            conn.execute(text(
                "ALTER TABLE world_objects ADD COLUMN "
                "appearance_version INTEGER NOT NULL DEFAULT 1"))
        # One uuid4 per missing token; populated tokens are left untouched.
        missing = conn.execute(text(
            "SELECT id FROM world_objects WHERE visual_instance_id IS NULL"
        )).fetchall()
        for (row_id,) in missing:
            conn.execute(
                text(
                    "UPDATE world_objects SET visual_instance_id = :token "
                    "WHERE id = :row_id AND visual_instance_id IS NULL"
                ),
                {"token": str(uuid.uuid4()), "row_id": row_id},
            )
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_world_objects_visual_instance_id "
            "ON world_objects (visual_instance_id) "
            "WHERE visual_instance_id IS NOT NULL"))

    if isinstance(bind, Engine):
        with bind.begin() as conn:
            _run(conn)
    else:
        _run(bind)


def ensure_observation_target_kind_check(bind) -> None:
    """#491 MAJOR-2: widen ck_visual_observations_target_kind to include
    'creature' on pre-#491 DBs. SQLite bakes CHECK constraints into the
    table DDL, so create_all cannot widen an existing table — rebuild it
    (new DDL from model metadata, INSERT SELECT, drop, rename, recreate
    indexes) inside one transaction. Idempotent: sqlite_master SQL is
    inspected first and a table already allowing 'creature' is untouched.
    Accepts an Engine or a Connection (same discipline as the heals above).
    """
    from sqlalchemy import Engine
    from sqlalchemy.schema import CreateIndex, CreateTable

    def _needs_rebuild(conn) -> bool:
        row = conn.execute(text(
            "SELECT sql FROM sqlite_master WHERE type = 'table' "
            "AND name = 'visual_observations'")).fetchone()
        if row is None or not row[0]:
            return False  # no table yet — create_all creates it correctly
        return "'creature'" not in row[0]

    def _rebuild_statements(bind_for_compile):
        table = VisualObservation.__table__
        ddl = str(CreateTable(table).compile(bind=bind_for_compile))
        new_ddl = ddl.replace("visual_observations", "visual_observations_new", 1)
        columns = ", ".join(c.name for c in table.columns)
        statements = [
            new_ddl,
            f"INSERT INTO visual_observations_new ({columns}) "
            f"SELECT {columns} FROM visual_observations",
            "DROP TABLE visual_observations",
            "ALTER TABLE visual_observations_new RENAME TO visual_observations",
        ]
        for index in table.indexes:
            statements.append(
                str(CreateIndex(index).compile(bind=bind_for_compile))
                .replace("CREATE INDEX", "CREATE INDEX IF NOT EXISTS", 1))
        return statements

    def _rebuild(conn):
        for statement in _rebuild_statements(conn):
            conn.execute(text(statement))

    if isinstance(bind, Engine):
        # Raw DBAPI cursor: PRAGMA foreign_keys is a no-op inside a
        # transaction, and SQLAlchemy's autobegin would fight an explicit
        # BEGIN — so the rebuild runs on the raw connection with explicit
        # BEGIN/COMMIT SQL, bypassing SQLAlchemy transaction tracking.
        with bind.connect() as conn:
            if not _needs_rebuild(conn):
                return
            statements = _rebuild_statements(bind)
            conn.rollback()  # end the autobegun read transaction
            raw = conn.connection
            cursor = raw.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=OFF")
                cursor.execute("BEGIN")
                try:
                    for statement in statements:
                        cursor.execute(statement)
                    cursor.execute("COMMIT")
                except Exception:
                    cursor.execute("ROLLBACK")
                    raise
            finally:
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()
    else:
        if _needs_rebuild(bind):
            _rebuild(bind)


# ---------- #482 PR-7a: paper diary projection (shared live + backfill) ----

DIARY_KINDS = frozenset({
    "task_completed", "task_failed", "creature_interacted",
    "relationship_formed", "character_moved", "observation_saved",
})
DIARY_EVENT_KINDS = {
    "CREATURE_INTERACTED": "creature_interacted",
    "RELATIONSHIP_FORMED": "relationship_formed",
    "CHARACTER_MOVED": "character_moved",
}


def _diary_payload(raw):
    import json

    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _diary_field(obj, key):
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _diary_owned_world(executor, character_id, world_id=None):
    """World id of an owned (user-linked) character, else None."""
    if not isinstance(character_id, str) or not character_id:
        return None
    from sqlalchemy import select

    stmt = select(Character.world_id).where(
        Character.id == character_id,
        Character.user_id.isnot(None),
    )
    if world_id is not None:
        stmt = stmt.where(Character.world_id == world_id)
    row = executor.execute(stmt).first()
    return row[0] if row is not None else None


def _diary_insert(
    executor, *, world_id, character_id, kind, source_type, source_id,
    game_timestamp,
):
    """Conflict-safe insert in the caller's transaction (no own commit)."""
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    stmt = (
        sqlite_insert(DiaryEntry)
        .values(
            world_id=world_id,
            character_id=character_id,
            kind=kind,
            source_type=source_type,
            source_id=int(source_id),
            game_timestamp=int(game_timestamp),
            created_at=_utcnow(),
        )
        .on_conflict_do_nothing(index_elements=[
            "world_id", "character_id", "source_type", "source_id",
        ])
    )
    result = executor.execute(stmt)
    return result.rowcount == 1 if result.rowcount is not None else False


def _diary_event_attribution(event_type, actor_id, payload):
    """Return (character_id, kind) for a projectable diary event, else None."""
    kind = DIARY_EVENT_KINDS.get(event_type)
    if kind is None:
        return None
    if event_type == "CREATURE_INTERACTED":
        if not isinstance(actor_id, str) or not actor_id:
            return None
        return actor_id, kind
    if event_type == "RELATIONSHIP_FORMED":
        counterpart = payload.get("target_id")
        if not isinstance(actor_id, str) or not actor_id:
            return None
        if not isinstance(counterpart, str) or not counterpart.strip():
            return None
        if counterpart == actor_id:
            return None
        return actor_id, kind
    if event_type == "CHARACTER_MOVED":
        char_id = payload.get("character_id")
        if not isinstance(char_id, str) or not char_id:
            return None
        if actor_id is not None and actor_id != char_id:
            return None
        return char_id, kind
    return None


def project_diary_event(executor, event):
    """Project one relevant WorldEvent (inside source transaction)."""
    event_type = _diary_field(event, "event_type")
    world_id = _diary_field(event, "world_id")
    event_id = _diary_field(event, "id")
    ts = _diary_field(event, "game_timestamp")
    if not isinstance(world_id, str) or not world_id:
        return False
    if not isinstance(event_id, int) or isinstance(event_id, bool):
        return False
    if not isinstance(ts, int) or isinstance(ts, bool):
        return False
    payload = _diary_payload(_diary_field(event, "payload"))
    attributed = _diary_event_attribution(
        event_type, _diary_field(event, "actor_id"), payload)
    if attributed is None:
        return False
    character_id, kind = attributed
    if _diary_owned_world(executor, character_id, world_id) is None:
        return False
    return _diary_insert(
        executor, world_id=world_id, character_id=character_id, kind=kind,
        source_type="event", source_id=event_id, game_timestamp=ts,
    )


def project_diary_task(executor, task):
    """Project one terminal owned task (completed/failed only)."""
    status = _diary_field(task, "status")
    completed_at = _diary_field(task, "completed_at")
    if status == "completed":
        if completed_at is None:
            return False
        ts, kind = completed_at, "task_completed"
    elif status == "failed":
        # #482 review: fail_task stamps completed_at as the terminal time;
        # legacy pre-fix failed rows with completed_at NULL are skipped
        # (never invented from ends_at).
        if completed_at is None:
            return False
        ts = completed_at
        kind = "task_failed"
    else:
        return False
    if isinstance(ts, bool) or not isinstance(ts, int):
        return False
    task_id = _diary_field(task, "id")
    if isinstance(task_id, bool) or not isinstance(task_id, int):
        return False
    character_id = _diary_field(task, "character_id")
    world_id = _diary_owned_world(executor, character_id)
    if world_id is None:
        return False
    return _diary_insert(
        executor, world_id=world_id, character_id=character_id, kind=kind,
        source_type="task", source_id=task_id, game_timestamp=ts,
    )


def project_diary_observation(executor, observation, render=None):
    """Project one owned observation whose render is ready."""
    world_id = _diary_field(observation, "world_id")
    if not isinstance(world_id, str) or not world_id:
        return False
    obs_id = _diary_field(observation, "id")
    if isinstance(obs_id, bool) or not isinstance(obs_id, int):
        return False
    ts = _diary_field(observation, "captured_game_ts")
    if isinstance(ts, bool) or not isinstance(ts, int):
        return False
    character_id = _diary_field(observation, "observer_character_id")
    if _diary_owned_world(executor, character_id, world_id) is None:
        return False
    if render is not None:
        if _diary_field(render, "status") != "ready":
            return False
    else:
        from sqlalchemy import select

        render_id = _diary_field(observation, "asset_id")
        row = executor.execute(
            select(VisualObservationRender.status).where(
                VisualObservationRender.id == render_id)
        ).first()
        if row is None or row[0] != "ready":
            return False
    return _diary_insert(
        executor, world_id=world_id, character_id=character_id,
        kind="observation_saved", source_type="observation",
        source_id=obs_id, game_timestamp=ts,
    )


def _diary_project_render_ids(conn, render_ids):
    if not render_ids:
        return
    from sqlalchemy import select

    ready = [
        row[0]
        for row in conn.execute(
            select(VisualObservationRender.id).where(
                VisualObservationRender.id.in_(render_ids),
                VisualObservationRender.status == "ready",
            )
        ).all()
    ]
    if not ready:
        return
    rows = conn.execute(
        select(
            VisualObservation.id,
            VisualObservation.world_id,
            VisualObservation.observer_character_id,
            VisualObservation.asset_id,
            VisualObservation.captured_game_ts,
        ).where(VisualObservation.asset_id.in_(ready))
    ).mappings().all()
    for row in rows:
        project_diary_observation(conn, dict(row), {"status": "ready"})


@event.listens_for(Session, "after_flush")
def _diary_after_flush(session, flush_context):
    """Live terminal-task / observation projection inside the source flush.

    Reads authoritative post-flush rows on the SAME transaction connection;
    bulk task updates only ever touch cancelled rows (never terminal kinds),
    so no terminal transition bypasses this seam. Diary errors never break
    the source transaction (backfill is retry-safe).
    """
    try:
        task_ids = []
        obs_ids = []
        render_ids = []
        for obj in list(session.new) + list(session.dirty):
            if isinstance(obj, CharacterTask):
                tid = getattr(obj, "id", None)
                if isinstance(tid, int):
                    task_ids.append(tid)
            elif isinstance(obj, VisualObservation):
                oid = getattr(obj, "id", None)
                if isinstance(oid, int):
                    obs_ids.append(oid)
            elif (isinstance(obj, VisualObservationRender)
                  and getattr(obj, "status", None) == "ready"):
                rid = getattr(obj, "id", None)
                if isinstance(rid, int):
                    render_ids.append(rid)
        if not task_ids and not obs_ids and not render_ids:
            return
        from sqlalchemy import select

        conn = session.connection()
        if task_ids:
            rows = conn.execute(
                select(
                    CharacterTask.id, CharacterTask.character_id,
                    CharacterTask.status, CharacterTask.completed_at,
                ).where(CharacterTask.id.in_(task_ids))
            ).mappings().all()
            for row in rows:
                project_diary_task(conn, dict(row))
        if obs_ids:
            rows = conn.execute(
                select(
                    VisualObservation.id, VisualObservation.world_id,
                    VisualObservation.observer_character_id,
                    VisualObservation.asset_id,
                    VisualObservation.captured_game_ts,
                ).where(VisualObservation.id.in_(obs_ids))
            ).mappings().all()
            render_statuses = {}
            asset_ids = [row["asset_id"] for row in rows]
            if asset_ids:
                for rid, status in conn.execute(
                    select(
                        VisualObservationRender.id,
                        VisualObservationRender.status,
                    ).where(VisualObservationRender.id.in_(asset_ids))
                ).all():
                    render_statuses[rid] = status
            for row in rows:
                if render_statuses.get(row["asset_id"]) == "ready":
                    project_diary_observation(
                        conn, dict(row), {"status": "ready"})
        if render_ids:
            _diary_project_render_ids(conn, render_ids)
    except Exception:
        logging.getLogger(__name__).warning(
            "diary after_flush projection failed", exc_info=True)
        return


@event.listens_for(Session, "do_orm_execute")
def _diary_capture_render_ready_update(orm_execute_state):
    """Record render ids of a Core/ORM UPDATE setting status='ready' so the
    before_commit hook can project even when the row was not identity-mapped
    by a prior SELECT (finalize_render's CAS update is the common path)."""
    try:
        if not orm_execute_state.is_update:
            return
        stmt = orm_execute_state.statement
        table = getattr(stmt, "table", None)
        if table is None or getattr(table, "name", None) != "visual_observation_renders":
            return
        values = getattr(stmt, "_values", None) or {}
        ready = False
        for key, value in values.items():
            if getattr(key, "name", key) != "status":
                continue
            if value == "ready" or getattr(value, "value", None) == "ready":
                ready = True
                break
        if not ready:
            return
        ids = []
        for key, value in stmt.compile().params.items():
            if (key == "id" or str(key).startswith("id_")) \
                    and isinstance(value, int) and not isinstance(value, bool):
                ids.append(value)
        if ids:
            session = orm_execute_state.session
            bucket = session.info.setdefault("_diary_render_ready_ids", [])
            bucket.extend(ids)
    except Exception:
        logging.getLogger(__name__).warning(
            "diary render-update capture failed", exc_info=True)
        return


@event.listens_for(Session, "before_commit")
def _diary_before_commit(session):
    """Catch ready-render transitions written via Core UPDATE
    (finalize_render) before the source transaction commits."""
    try:
        render_ids = [
            obj.id for obj in list(session.identity_map.values())
            if isinstance(obj, VisualObservationRender)
            and isinstance(getattr(obj, "id", None), int)
        ]
        extra = session.info.pop("_diary_render_ready_ids", [])
        render_ids.extend(i for i in extra if isinstance(i, int))
        if not render_ids:
            return
        _diary_project_render_ids(session.connection(), list(dict.fromkeys(render_ids)))
    except Exception:
        logging.getLogger(__name__).warning(
            "diary before_commit projection failed", exc_info=True)
        return


def _diary_keyset_filter(stmt, ts_expr, id_expr, cursor):
    from sqlalchemy import and_, or_

    if cursor is None:
        return stmt
    last_ts, last_id = cursor
    return stmt.where(or_(
        ts_expr > last_ts,
        and_(ts_expr == last_ts, id_expr > last_id),
    ))


def _diary_backfill_fetch(session, world_id, source_type, cursor, batch_size):
    """One bounded oldest-first batch of unprojected source candidates."""
    from sqlalchemy import exists, select

    if source_type == "task":
        # Terminal time is completed_at for BOTH completed and failed tasks
        # (fail_task now stamps it); planned/active/cancelled never project
        # and legacy failed rows with completed_at NULL stay skipped.
        ts_expr = CharacterTask.completed_at
        stmt = (
            select(
                CharacterTask.id, CharacterTask.character_id,
                CharacterTask.status, CharacterTask.completed_at,
                Character.world_id.label("world_id"),
            )
            .join(Character, Character.id == CharacterTask.character_id)
            .where(
                Character.user_id.isnot(None),
                Character.world_id == world_id,
                CharacterTask.status.in_(("completed", "failed")),
                CharacterTask.completed_at.isnot(None),
                ~exists(select(DiaryEntry.id).where(
                    DiaryEntry.world_id == world_id,
                    DiaryEntry.character_id == CharacterTask.character_id,
                    DiaryEntry.source_type == "task",
                    DiaryEntry.source_id == CharacterTask.id,
                )),
            )
            .order_by(CharacterTask.completed_at, CharacterTask.id)
            .limit(batch_size)
        )
        stmt = _diary_keyset_filter(
            stmt, ts_expr, CharacterTask.id, cursor)
        rows = session.execute(stmt).mappings().all()
        out = []
        for row in rows:
            data = dict(row)
            kind = ("task_completed" if data["status"] == "completed"
                    else "task_failed")
            out.append({
                "ts": int(data["completed_at"]), "id": int(data["id"]),
                "source_type": "task", "kind": kind,
                "world_id": data["world_id"],
                "character_id": data["character_id"],
            })
        return out

    if source_type == "event":
        stmt = (
            select(
                WorldEvent.id, WorldEvent.world_id, WorldEvent.event_type,
                WorldEvent.actor_id, WorldEvent.payload,
                WorldEvent.game_timestamp,
            )
            .join(Character, Character.id == WorldEvent.actor_id)
            .where(
                WorldEvent.world_id == world_id,
                Character.world_id == world_id,
                Character.user_id.isnot(None),
                WorldEvent.event_type.in_(tuple(DIARY_EVENT_KINDS)),
                ~exists(select(DiaryEntry.id).where(
                    DiaryEntry.world_id == world_id,
                    DiaryEntry.character_id == WorldEvent.actor_id,
                    DiaryEntry.source_type == "event",
                    DiaryEntry.source_id == WorldEvent.id,
                )),
            )
            .order_by(WorldEvent.game_timestamp, WorldEvent.id)
            .limit(batch_size)
        )
        stmt = _diary_keyset_filter(
            stmt, WorldEvent.game_timestamp, WorldEvent.id, cursor)
        rows = session.execute(stmt).mappings().all()
        out = []
        for row in rows:
            data = dict(row)
            attributed = _diary_event_attribution(
                data["event_type"], data["actor_id"],
                _diary_payload(data["payload"]),
            )
            if attributed is None:
                out.append({
                    "ts": int(data["game_timestamp"]),
                    "id": int(data["id"]), "skip": True,
                })
                continue
            cid, kind = attributed
            out.append({
                "ts": int(data["game_timestamp"]), "id": int(data["id"]),
                "source_type": "event", "kind": kind,
                "world_id": data["world_id"], "character_id": cid,
            })
        return out

    ts_expr = VisualObservation.captured_game_ts
    stmt = (
        select(
            VisualObservation.id, VisualObservation.world_id,
            VisualObservation.observer_character_id,
            VisualObservation.captured_game_ts,
        )
        .join(
            Character,
            Character.id == VisualObservation.observer_character_id,
        )
        .join(
            VisualObservationRender,
            VisualObservationRender.id == VisualObservation.asset_id,
        )
        .where(
            VisualObservation.world_id == world_id,
            Character.world_id == world_id,
            Character.user_id.isnot(None),
            VisualObservationRender.status == "ready",
            ~exists(select(DiaryEntry.id).where(
                DiaryEntry.world_id == world_id,
                DiaryEntry.character_id == VisualObservation.observer_character_id,
                DiaryEntry.source_type == "observation",
                DiaryEntry.source_id == VisualObservation.id,
            )),
        )
        .order_by(VisualObservation.captured_game_ts, VisualObservation.id)
        .limit(batch_size)
    )
    stmt = _diary_keyset_filter(
        stmt, ts_expr, VisualObservation.id, cursor)
    rows = session.execute(stmt).mappings().all()
    return [{
        "ts": int(row["captured_game_ts"]), "id": int(row["id"]),
        "source_type": "observation", "kind": "observation_saved",
        "world_id": row["world_id"],
        "character_id": row["observer_character_id"],
    } for row in rows]


def backfill_diary(session, world_id, *, max_rows=5000, batch_size=200):
    """Bounded, oldest-first, conflict-safe, retry-safe diary backfill.

    Processes at most ``max_rows`` NEW diary entries per call (default 5000,
    used by lifespan startup) and returns ``{"inserted": int,
    "complete": bool}``. Batches are read keyset-ordered by (timestamp, id)
    per source stream and merged oldest-first; rows that already have a
    diary entry are excluded by NOT EXISTS, so a repeated call resumes
    cleanly. ``complete`` is True only when every source stream is exhausted.
    Caller owns the commit (lifespan commits once; tests may roll back).
    """
    if max_rows <= 0:
        return {"inserted": 0, "complete": False}
    batch_size = max(1, int(batch_size))
    sources = ("task", "event", "observation")
    cursors = {name: None for name in sources}
    exhausted = {name: False for name in sources}
    buffers = {name: [] for name in sources}
    inserted = 0
    while inserted < max_rows:
        for name in sources:
            if not buffers[name] and not exhausted[name]:
                rows = _diary_backfill_fetch(
                    session, world_id, name, cursors[name], batch_size)
                if not rows:
                    exhausted[name] = True
                else:
                    buffers[name] = rows
                    last = rows[-1]
                    cursors[name] = (last["ts"], last["id"])
        if all(not buffers[name] for name in sources):
            return {"inserted": inserted, "complete": True}
        candidates = []
        for rank, name in enumerate(sources):
            if buffers[name]:
                row = buffers[name][0]
                candidates.append((row["ts"], rank, row["id"], name))
        _, _, _, pick = min(candidates)
        item = buffers[pick].pop(0)
        if item.get("skip"):
            continue
        if _diary_insert(
            session,
            world_id=item["world_id"],
            character_id=item["character_id"],
            kind=item["kind"],
            source_type=item["source_type"],
            source_id=item["id"],
            game_timestamp=item["ts"],
        ):
            inserted += 1
    return {"inserted": inserted, "complete": False}


def bootstrap(engine, settings: Settings, seed: int):
    Base.metadata.create_all(engine)
    # #472 visual memory PR-3A: PRAGMA-gated idempotent heal for pre-#472
    # world_objects tables (create_all never alters existing tables).
    ensure_world_object_visual_columns(engine)
    # #482 PR-7a: pre-existing messages table may lack is_auto_reply.
    ensure_message_is_auto_reply_column(engine)

    with Session(engine) as session:
        # Schema meta
        session.merge(SchemaMeta(key="version", value="0.15.0"))  # 182: +partnerships

        # World
        world_id = settings.world.world_id
        world = World(
            id=world_id,
            seed=seed,
            start_real=settings.world.start_real_timestamp,
            config_sha256=settings.world.config_sha256
        )
        session.merge(world)

        # World Clock
        clock = WorldClock(
            world_id=world_id,
            game_timestamp=0,
            time_scale=settings.ticks.time_scale,
            is_paused=False,
            last_real_timestamp=datetime.utcnow().isoformat()
        )
        session.merge(clock)

        session.commit()
