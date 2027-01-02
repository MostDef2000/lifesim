import hashlib
import pathlib
from typing import Any, Dict, List, Optional

import yaml
from pydantic import BaseModel, Field, field_validator


class WorldConfig(BaseModel):
    world_id: str
    initial_population: int
    start_real_timestamp: str
    config_sha256: str = "unknown"
    source_path: str = ""
    # #151 [alpha-v1][engine]: live tick driver. The API runtime advances
    # game time itself (Engine.step every live_tick_interval_s of real time,
    # speed = world_clock.time_scale) — it REPLACES an external cron-driven
    # `vl1 simulate` (one writer per world; never run both). The batch
    # simulate CLI is a separate process that never builds the API app, so
    # it never starts the driver — no config guard needed there.
    live_tick_enabled: bool = True
    live_tick_interval_s: float = 2.0
    # #399 PR3 step 2: presence authority runtime seam. Default OFF so the
    # legacy stateless logout and tick-only startup stay byte-for-byte
    # unchanged; the flag is never set in YAML (tests flip it explicitly).
    presence_authority_enabled: bool = False

class TicksConfig(BaseModel):
    time_scale: float
    persistence_commit_interval_game_minutes: int
    snapshot_interval_game_days: int

class NeedsDecay(BaseModel):
    hunger: float
    thirst: float
    energy: float
    social: float

class NeedsRecovery(BaseModel):
    SLEEP: Dict[str, float]
    EAT: Dict[str, float]
    DRINK: Dict[str, float]
    SOCIALIZE: Optional[Dict[str, float]] = None

class NeedsConfig(BaseModel):
    decay_rates: NeedsDecay
    recovery_rates: NeedsRecovery
    critical_thresholds: Dict[str, float]
    health_decay_rate: float

class UtilityWeights(BaseModel):
    hunger: float
    thirst: float
    energy: float
    social: float

class UtilityConfig(BaseModel):
    weights: UtilityWeights

class ActionParams(BaseModel):
    duration_minutes: int
    max_duration_minutes: int
    base_utility_weight: float

class ActionsConfig(BaseModel):
    SLEEP: ActionParams
    EAT: ActionParams
    DRINK: ActionParams
    WORK: ActionParams
    MOVE: ActionParams
    BUY_ITEM: ActionParams
    IDLE: ActionParams
    SOCIALIZE: ActionParams = Field(
        default_factory=lambda: ActionParams(
            duration_minutes=30, max_duration_minutes=60,
            base_utility_weight=0.3,
        )
    )
    CONSTRUCT: ActionParams = Field(
        default_factory=lambda: ActionParams(
            duration_minutes=2880, max_duration_minutes=5760,
            base_utility_weight=0.0,
        )
    )
    TRAVEL_EXTERNAL: ActionParams = Field(
        default_factory=lambda: ActionParams(
            duration_minutes=480, max_duration_minutes=960,
            base_utility_weight=0.0,
        )
    )
    # #465 (044-P1): creativity pilot — 120 game minutes by default.
    CREATIVE_WORK: ActionParams = Field(
        default_factory=lambda: ActionParams(
            duration_minutes=120, max_duration_minutes=120,
            base_utility_weight=0.0,
        )
    )
    # #466 (044-P2): social pilot — shared meal, 45 game minutes.
    SHARED_MEAL: ActionParams = Field(
        default_factory=lambda: ActionParams(
            duration_minutes=45, max_duration_minutes=45,
            base_utility_weight=0.0,
        )
    )

class EconomyConfig(BaseModel):
    starting_balance: int
    default_salary_day: int
    shop_price_multiplier: float
    prices: Dict[str, int]
    shop_stock: Dict[str, int]
    kitchen_stock: Dict[str, int]
    water_daily_supply_amount: float
    water_per_drink: float = 0.5
    water_initial_quantity: float
    salaries: Dict[str, int]
    organizations: Dict[str, Dict[str, Any]]

class MovementConfig(BaseModel):
    default_travel_minutes: int
    max_capacity_default: int
    edges: List[Dict[str, Any]]

class PopulationConfig(BaseModel):
    min_age: int
    max_age: int
    # #197: first names are split by sex — the generator draws sex first,
    # then picks the first name from the matching pool. The legacy single
    # mixed `first_names` key is gone; pydantic ignores unknown extra keys,
    # so an external config still carrying it loads (with both new pools set).
    first_names_m: List[str]
    first_names_f: List[str]
    last_names: List[str]
    trait_keys: List[str]
    jobs: List[Dict[str, Any]]
    birthplace: str = "Vladivostok"

class PersistenceConfig(BaseModel):
    db_path: str
    wal_mode: bool
    synchronous: str
    snapshot_dir: str

class InvariantsConfig(BaseModel):
    max_duration_minutes: int
    min_balance: int
    health_range: List[float]
    needs_range: List[float]
    max_death_rate_per_day: float

class GenerationConfig(BaseModel):
    trait_range: List[int]
    initial_items: List[str]

class LocationParams(BaseModel):
    name: str
    type: str
    parent: Optional[str] = None
    capacity: Optional[int] = None
    # #82 (A3): optional free-text travel aliases (deterministic grounding).
    aliases: List[str] = Field(default_factory=list)

class MapCoord(BaseModel):
    x: float
    y: float

class HousesScatter(BaseModel):
    origin: MapCoord

class MapCoords(BaseModel):
    settlement: Optional[MapCoord] = None
    shop: Optional[MapCoord] = None
    workshop: Optional[MapCoord] = None
    kitchen: Optional[MapCoord] = None
    storage: Optional[MapCoord] = None
    well: Optional[MapCoord] = None
    pier: Optional[MapCoord] = None
    home: Optional[MapCoord] = None
    houses: Optional[HousesScatter] = None

class LocationsConfig(BaseModel):
    coords: Optional[MapCoords] = None
    locations: Dict[str, LocationParams]
    houses_count: int = 24

class SocialConfig(BaseModel):
    enabled: bool = False
    interaction_minutes: int = 30
    social_recovery_per_minute: float = 0.5
    social_action_threshold: float = 40.0
    refusal_threshold: float = -60.0
    initial_affection: float = 0.0
    initial_conflicts: int = 2
    hub_location_types: List[str] = ["kitchen", "settlement"]

class LawEntry(BaseModel):
    fine: int
    enact_traits: Dict[str, int]

class LawConfig(BaseModel):
    enabled: bool = True
    catalog: Dict[str, LawEntry] = Field(
        default_factory=lambda: {
            "no_conflict": LawEntry(
                fine=5, enact_traits={"discipline": 1, "sociability": 0, "risk_tolerance": -1}
            ),
            "night_home": LawEntry(
                fine=2, enact_traits={"discipline": 1, "sociability": -1, "risk_tolerance": 1}
            ),
        }
    )

class OrgReconciliationConfig(BaseModel):
    enabled: bool = True
    target_affection: float = -30.0

class OrgConfig(BaseModel):
    enabled: bool = False
    election_interval_days: int = 7
    dues_per_day: int = 1
    feast_interval_days: int = 14
    feast_cost: int = 30
    feast_social_boost: float = 20.0
    reconciliation: OrgReconciliationConfig = Field(default_factory=OrgReconciliationConfig)
    laws: LawConfig = Field(default_factory=LawConfig)

class AiBudgetConfig(BaseModel):
    max_per_day: int = 40
    per_task: Dict[str, int] = Field(
        default_factory=lambda: {
            "decide": 10, "classify": 20, "dialogue": 10, "summarize": 10
        }
    )

class AiMemoryConfig(BaseModel):
    top_k: int = 5
    witnesses: bool = True

class LlmConfig(BaseModel):
    enabled: bool = False
    transport: str = "stub"  # stub | ollama | openai
    min_confidence: float = 0.3
    base_url: str = "http://localhost:11434"
    model_tier1: str = "qwen3:4b"
    model_tier2: str = "qwen3:14b"
    budgets: AiBudgetConfig = Field(default_factory=AiBudgetConfig)
    timeout_sec: int = 30
    retry: int = 1
    memory: AiMemoryConfig = Field(default_factory=AiMemoryConfig)
    # ENV-VAR NAME only (same pattern as OidcConfig.client_secret_env) —
    # the Bearer key is read at runtime, never stored in config.
    bearer_env: str = "LIFESIM_LLM_API_KEY"
    # #472 visual memory PR-3A: observation prompt builder (Qwen/LLM) —
    # OFF by default; no route/worker wiring in this PR.
    visual_prompt_enabled: bool = False
    visual_prompt_model: Optional[str] = None
    visual_prompt_timeout_sec: int = 20
    visual_prompt_max_per_day: int = 200
    visual_prompt_max_per_user_per_day: int = 30
    # #531 (society S5): switchable local AI advice for autonomous resident
    # decisions. Explicit opt-in, default OFF (production flags unchanged);
    # advice is prefetched off-loop and never blocks the deterministic path.
    resident_advice_enabled: bool = False
    resident_advice_window_minutes: int = 60
    resident_advice_grace_minutes: int = 120
    resident_advice_max_pending: int = 16

    @field_validator("transport")
    @classmethod
    def validate_transport(cls, value: str) -> str:
        if value not in ("stub", "ollama", "openai"):
            raise ValueError("llm transport must be stub, ollama, or openai")
        return value

    @field_validator("visual_prompt_timeout_sec")
    @classmethod
    def validate_visual_prompt_timeout_sec(cls, value: int) -> int:
        if not 15 <= value <= 30:
            raise ValueError("visual_prompt_timeout_sec must be between 15 and 30")
        return value

class OidcConfig(BaseModel):
    """OIDC SSO (Authentik): local auth replaced by the provider flow.

    client_secret_env carries the ENV-VAR NAME only (same pattern as
    api.secret_env) — the value is resolved at API construction via
    get_secret-style lookup and never lives in config files.
    """
    issuer: str  # exact-match issuer (trailing slash significant for Authentik)
    client_id: str
    callback_url: str  # redirect_uri; from config only, never request headers
    required_group: str  # groups claim must contain exactly this group
    scopes: List[str] = Field(default_factory=lambda: ["openid", "profile", "email", "groups"])
    client_secret_env: str = "LIFESIM_OIDC_CLIENT_SECRET"

class ApiConfig(BaseModel):
    """M5 (SPEC §80-81/104): web-api surface. Headless by default (П2)."""
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8000
    session_ttl_min: int = 30
    cookie_name: str = "vl1_session"
    cookie_secure: bool = True  # Secure attr on auth cookies (false only for plain-http dev)
    ws_interval_s: float = 1.0
    secret_env: str = "VL1_SECRET"  # HMAC secret env name (see get_secret)
    docs: bool = False  # #113: Swagger/redoc/openapi; fail-closed (prod pins false)
    require_secret: bool = False  # #112: true → refuse dev-fallback session secret
    oidc: Optional[OidcConfig] = None  # required when api.enabled (resolved at create_app)

class RomanceConfig(BaseModel):
    """018 (§31): explicit consent for romance. Off by default (П4 gate)."""
    enabled: bool = False
    affection_grant_threshold: float = 40.0


class ElectricityConfig(BaseModel):
    """017 (§26): house electricity. Off by default (П2 keystone)."""
    enabled: bool = False
    demand_per_occupant: float = 10.0
    generator_capacity: float = 10.0
    storm_wind_speed: float = 15.0
    storm_precipitation: float = 5.0
    outage_chance: float = 0.3
    food_spoil_condition: int = 25
    energy_drain: float = 10.0


class CrimeConfig(BaseModel):
    """016 (§32-35): crime/law/police. Off by default (П2 keystone)."""
    enabled: bool = False
    theft_hunger_threshold: float = 25.0
    theft_money_threshold: int = 50
    theft_chance: float = 0.15
    vandalism_social_threshold: float = 15.0
    vandalism_chance: float = 0.05
    detection_base: float = 0.4
    fine_theft: int = 200
    fine_vandalism: int = 150
    prison_days: int = 7
    prison_needs_decay_multiplier: float = 0.3
    police_starting_balance: int = 5000


class VisualConfig(BaseModel):
    """M6 (SPEC §105/66-70): visual generation. Off by default (П2-аналог)."""
    enabled: bool = False
    transport: str = "stub"  # stub|http
    base_url: str = "http://127.0.0.1:7860"
    model: str = "flux.1-schnell"
    lora: str = ""
    storage_dir: str = "data/visual_assets"
    image_size: str = "512x512"
    timeout_sec: float = 30.0
    default_weather: str = "clear"
    # 020 P2: per-user preview rate limit (requests per 60s sliding window,
    # POST /visual/preview). Adapter VRAM is 12GB (KB 1611) — the limiter is
    # mandatory, the default is deliberately low. In-process only (resets on
    # restart), mirroring the admin rate-limit middleware discipline; the
    # limiter scales with worker count (N workers ⇒ N×preview_rpm) — same
    # known limitation as the admin middleware.
    preview_rpm: int = Field(5, ge=1)
    # 020 P3: user-uploaded visual references (stage 1: storage + CRUD).
    # Original bytes only — stored unconverted; consumption (img2img /
    # IP-adapter) is a separate later stage. Hard cap per file
    # (reference_max_bytes) and per user (max_references_per_user).
    references_dir: str = "data/visual_references"
    reference_max_bytes: int = 5 * 1024 * 1024
    max_references_per_user: int = 5
    # #472 visual memory PR-3A: observation snapshots/render cache. OFF by
    # default (no routes/worker in PR-3A; registration comes in PR-3B).
    observations_enabled: bool = False
    observation_model: str = "flux"
    observation_lora: str = ""
    observation_image_size: str = "512x512"
    observation_timeout_sec: int = 240
    observation_rpm: int = 3
    observation_max_pending: int = 16
    observation_max_pending_per_user: int = 2
    observation_max_bytes_per_user: int = 268435456
    observation_max_result_bytes: int = 16777216
    observation_claim_window_sec: int = 600

class ExternalServiceSpec(BaseModel):
    """M7 (SPEC §38): one service at an external location."""
    service_type: str  # treatment|purchase|visit|registration|transfer
    item_type: Optional[str] = None
    price: int = 0
    heal_amount: float = 0.0
    duration_minutes: int = 30

class ExternalLocationSpec(BaseModel):
    name: str
    ext_type: str
    description: str = ""
    services: List[ExternalServiceSpec] = Field(default_factory=list)

class ExternalConfig(BaseModel):
    """M7 (SPEC §106/38-39): external Vladivostok. Off-island content, no physics."""
    enabled: bool = True
    travel_minutes: int = 480
    travel_cost: int = 50
    npc_utility: bool = False  # MVP: NPCs never choose external travel (П2)
    supply_demand: bool = False  # 013: dynamic service pricing (П2 keystone)
    contact_probability: float = 0.5  # second contact per NPC
    locations: List[ExternalLocationSpec] = Field(default_factory=list)

class SeasonProfile(BaseModel):
    base_temp: float = 8.0
    amplitude: float = 10.0
    wetness: float = 0.4

class WeatherConfig(BaseModel):
    """010 (§71): weather system. source: synthetic|historical."""
    enabled: bool = True
    source: str = "synthetic"  # synthetic (default, П2) | historical (Open-Meteo ERA5)
    latitude: float = 42.98   # Reineke island, Peter the Great Gulf
    longitude: float = 132.55
    year_lag: int = 1  # real weather from N years ago for the same calendar day
    fetch_timeout_s: float = 5.0
    cache_dir: str = "data/weather_cache"
    seed_offset: int = 0
    cold_need_multiplier: float = 1.15
    seasonal_profile: list[SeasonProfile] = Field(default_factory=lambda: [
        SeasonProfile(base_temp=8.0, amplitude=10.0, wetness=0.45),    # spring
        SeasonProfile(base_temp=20.0, amplitude=6.0, wetness=0.55),    # summer
        SeasonProfile(base_temp=9.0, amplitude=9.0, wetness=0.5),      # autumn
        SeasonProfile(base_temp=-12.0, amplitude=8.0, wetness=0.3),    # winter
    ])

class ConstructionConfig(BaseModel):
    """012 (§75): player/NPC construction of new objects."""
    enabled: bool = True
    costs: dict = Field(default_factory=lambda: {
        "shed": {"required_items": {"wood_pile": 2}, "days": 2},
        "pier_extension": {"required_items": {"wood_pile": 3}, "days": 3},
    })

class FireConfig(BaseModel):
    """011 (§72): probabilistic fire (no physics per spec)."""
    enabled: bool = True
    spontaneous_chance_per_day: float = 0.0  # default 0: П2 headless determinism
    ignition_chance: float = 0.35  # per day, scaled by flammability
    damage_per_day: float = 8.0  # health damage to characters on location
    burnout_days: int = 2  # burning → burned after N days
    flammable_types: list[str] = Field(default_factory=lambda: [
        "wood_pile", "haystack", "shed", "furniture", "cloth", "food_stock",
    ])
    outdoor_types: list[str] = Field(default_factory=lambda: [
        "island", "pier", "settlement", "well",
    ])

class AdminConfig(BaseModel):
    """M8 (§85/§27/§107): public alpha operations."""
    max_players: int = 0  # 0 = unlimited
    rate_limit_enabled: bool = True
    global_rpm: int = 600
    auth_rpm: int = 10
    rate_limit_window_sec: int = 60
    backup_dir: str = "backups"
    backup_keep: int = 7

class Settings(BaseModel):
    world: WorldConfig
    ticks: TicksConfig
    needs: NeedsConfig
    utility: UtilityConfig
    actions: ActionsConfig
    economy: EconomyConfig
    movement: MovementConfig
    population: PopulationConfig
    persistence: PersistenceConfig
    invariants: InvariantsConfig
    generation: GenerationConfig
    locations: LocationsConfig
    social: SocialConfig = SocialConfig()
    org: OrgConfig = Field(default_factory=OrgConfig)
    llm: LlmConfig = Field(default_factory=LlmConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    visual: VisualConfig = Field(default_factory=VisualConfig)
    crime: CrimeConfig = Field(default_factory=CrimeConfig)
    electricity: ElectricityConfig = Field(default_factory=ElectricityConfig)
    romance: RomanceConfig = Field(default_factory=RomanceConfig)
    external: ExternalConfig = Field(default_factory=ExternalConfig)
    admin: AdminConfig = Field(default_factory=AdminConfig)
    weather: WeatherConfig = Field(default_factory=WeatherConfig)
    fire: FireConfig = Field(default_factory=FireConfig)
    construction: ConstructionConfig = Field(
        default_factory=ConstructionConfig)

def load_config(path: str) -> Settings:
    p = pathlib.Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    with open(p, 'rb') as f:
        bytes_data = f.read()
        sha256 = hashlib.sha256(bytes_data).hexdigest()

    data = yaml.safe_load(bytes_data)

    # Attach sha256 and path to the world config
    if 'world' in data:
        data['world']['config_sha256'] = sha256
        data['world']['source_path'] = str(p.absolute())

    return Settings(**data)

def get_config_sha256(path: str) -> str:
    with open(path, 'rb') as f:
        return hashlib.sha256(f.read()).hexdigest()
