from sqlalchemy.orm import Session

from app.config.config import Settings
from app.db.models import (
    Character,
    CharacterHealth,
    CharacterNeeds,
    CharacterTask,
    Location,
    Organization,
    WorldObject,
)
from app.events.events import EventType, log_event
from app.inventory import transfer_object


def _committed_event_watermark(session: Session, world_id: str) -> int:
    """Journal position at the caller's boundary: world-scoped WorldEvent id.

    Delegates to the shared presence helper so the cursor carries the same
    version flag as every other presence boundary. Queried with autoflush
    disabled and before this transaction appends its own death events, so the
    cursor points at the events already in the journal at boundary G instead
    of the death it is about to record.
    """
    from app.presence.lease import journal_cursor

    return journal_cursor(session, world_id)


def _revoke_death_presence(
    session: Session, character: Character, game_timestamp: int,
    event_cursor: int | None,
) -> None:
    """#399 PR4 A3a: flag-ON death revokes the dead character's lease.

    Runs on the caller's session inside its transaction: no inner commit and
    no second writer. NPCs are skipped because ``revoke`` would create a
    presence row for a character that can never hold a lease.
    """
    from app.db.models import CharacterPresence
    from app.presence import lease as _lease

    if character.user_id is None:
        return
    presence = session.get(CharacterPresence, character.id)
    if presence is None:
        return
    _lease.revoke(
        session,
        character_id=character.id,
        owner_id=character.user_id,
        reason="death",
        runtime_generation=presence.runtime_generation,
        game_timestamp=game_timestamp,
        event_cursor=event_cursor,
    )


def handle_death(
    session: Session, world_id: str, game_timestamp: int,
    character: Character, cause: str,
    settings: Settings | None = None,
    event_cursor: int | None = None,
):
    """
    Handles character death:
    - alive=False, death_game_timestamp, death_cause
    - cancel all tasks
    - transfer all owned objects to community storage
    - emit CHARACTER_DIED
    """
    character.alive = False
    character.death_game_timestamp = game_timestamp
    character.death_cause = cause

    # Cancel tasks
    tasks = (
        session.query(CharacterTask)
        .filter_by(character_id=character.id)
        .filter(CharacterTask.status != "completed")
        .all()
    )
    from app.actions.lifecycle import WISH_STATUS_CANCELLED, settle_wish_for_task

    for task in tasks:
        task.status = "cancelled"
        # #400 W2-B: the wish follows its task, but a terminal wish outcome
        # (e.g. failed) is committed and is never overwritten by death.
        settle_wish_for_task(
            session, task, WISH_STATUS_CANCELLED, game_timestamp,
            terminal_reason="death",
        )

    # Find community storage location (type='storage') and the community organization
    storage_loc = session.query(Location).filter_by(world_id=world_id, type="storage").first()
    community_org = (
        session.query(Organization)
        .filter_by(world_id=world_id, type="community")
        .first()
    )

    if storage_loc:
        # Transfer all owned objects to the community (R4: имущество уходит на склад общины)
        owned_objects = session.query(WorldObject).filter_by(owner_character_id=character.id).all()
        for obj in owned_objects:
            transfer_object(
                session, world_id, game_timestamp,
                obj.id, obj.quantity,
                new_owner_character_id=None,
                new_owner_organization_id=community_org.id if community_org else None,
                location_id=storage_loc.id
            )

    log_event(
        session, world_id, game_timestamp, EventType.CHARACTER_DIED,
        actor_id=character.id,
        payload={"cause": cause}
    )
    session.flush()

    if settings is not None and settings.world.presence_authority_enabled:
        _revoke_death_presence(
            session, character, game_timestamp, event_cursor,
        )

def apply_health_decay(
    session: Session, world_id: str, game_timestamp: int,
    minutes: int, settings: Settings
):
    """
    Decrements health for characters with critical needs.
    Then processes deaths.
    """
    from app.characters.needs import iter_alive_characters

    characters = iter_alive_characters(session, world_id)

    decay_rate = settings.needs.health_decay_rate
    thresholds = settings.needs.critical_thresholds

    for char in characters:
        needs = session.query(CharacterNeeds).filter_by(character_id=char.id).one()
        health = session.query(CharacterHealth).filter_by(character_id=char.id).one()

        is_critical = (
            needs.hunger < thresholds["hunger"]
            or needs.thirst < thresholds["thirst"]
            or needs.energy < thresholds["energy"]
        )

        if is_critical:
            health.health = max(0.0, health.health - decay_rate * minutes)
            session.flush()

    process_deaths(session, world_id, game_timestamp, settings)

def process_deaths(
    session: Session, world_id: str, game_timestamp: int,
    settings: Settings | None = None,
):
    """
    Identifies characters with health <= 0 and calls handle_death.
    """
    from app.characters.needs import iter_alive_characters
    from app.db.models import CharacterHealth

    event_cursor = None
    if settings is not None and settings.world.presence_authority_enabled:
        event_cursor = _committed_event_watermark(session, world_id)
    characters = iter_alive_characters(session, world_id)
    for char in characters:
        health = session.query(CharacterHealth).filter_by(character_id=char.id).one()
        if health.health <= 0:
            handle_death(
                session, world_id, game_timestamp, char,
                "критический отказ нужд", settings, event_cursor,
            )
            session.flush()
