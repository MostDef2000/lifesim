from typing import Any, Dict, Optional, Tuple

from sqlalchemy.orm import Session

from app.config.config import Settings
from app.db.models import Character, CharacterJob, Location, WorldObject


def validate(
    session: Session,
    world_id: str,
    character: Character,
    action_type: str,
    timestamp: int,
    settings: Settings,
    needs=None,
    ctx=None,
    params: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, Optional[str], Optional[int], Dict[str, Any]]:
    """
    Validates if an action is possible for a character.
    Returns: (ok, reason, needs_move_location_id, params)

    `params` carries caller-supplied request parameters (e.g. TRAVEL_EXTERNAL
    service_id/purpose/items from POST /actions). Other branches ignore it —
    their params are derived from world state.

    `needs` may be passed pre-fetched by the caller (choose_action reads it
    once per decision — R10 batch needs-fetch). When omitted, it is read
    lazily per branch, preserving the legacy standalone-call behavior.

    `ctx` is a per-decision cache dict shared across the validate() calls of
    one choose_action() (registry loop). It memoizes read-only lookups
    (organizations, typed locations, relationship affection). Safe because a
    single decision does not mutate the world between branch validations.
    Standalone calls without ctx keep the legacy one-query-per-branch path.
    """
    if not character.alive:
        return False, "Character is not alive", None, {}

    def _ctx_get(key, factory):
        if ctx is None:
            return factory()
        if key not in ctx:
            ctx[key] = factory()
        return ctx[key]

    def _org_by_type():
        from app.db.models import Organization as _Org
        return {
            org.type: org
            for org in session.query(_Org).filter_by(world_id=world_id).all()
        }

    def _loc_by_type():
        from app.db.models import Location as _Loc
        return {
            loc.type: loc
            for loc in session.query(_Loc).filter_by(world_id=world_id).all()
        }

    # Action-specific validation
    if action_type == "SLEEP":
        # valid if energy < 100
        if needs is None:
            from app.db.models import CharacterNeeds
            needs = session.query(CharacterNeeds).filter_by(character_id=character.id).one()
        if needs.energy >= 100:
            return False, "Energy already full", None, {}

        if character.location_id != character.home_location_id:
            return True, "Needs to move home to sleep", character.home_location_id, {}
        return True, None, None, {}

    elif action_type == "EAT":
        if needs is None:
            from app.db.models import CharacterNeeds
            needs = session.query(CharacterNeeds).filter_by(character_id=character.id).one()
        if needs.hunger >= 100:
            return False, "Hunger already full", None, {}

        # Deterministic rule:
        # 1. Check if character has food in their current location that they own.
        own_food = session.query(WorldObject).filter(
            WorldObject.world_id == world_id,
            WorldObject.location_id == character.location_id,
            WorldObject.owner_character_id == character.id,
            WorldObject.object_type.like("food%")
        ).order_by(WorldObject.id).first()

        if own_food:
            return True, None, None, {"object_id": own_food.id}

        # 2. Check community kitchen stock.
        kitchen_loc = _ctx_get("loc_by_type", _loc_by_type).get("kitchen")
        if not kitchen_loc:
            return False, "No kitchen available in world", None, {}

        # Check if kitchen stock exists (owned by community org)
        community_org = _ctx_get("org_by_type", _org_by_type).get("community")
        if not community_org:
            return False, "No community organization for kitchen stock", None, {}

        kitchen_food = session.query(WorldObject).filter(
            WorldObject.world_id == world_id,
            WorldObject.location_id == kitchen_loc.id,
            WorldObject.owner_organization_id == community_org.id,
            WorldObject.object_type.like("food%")
        ).order_by(WorldObject.id).first()

        if kitchen_food:
            if character.location_id != kitchen_loc.id:
                return True, "Needs to move to kitchen for community food", \
                    kitchen_loc.id, {"object_id": kitchen_food.id}
            return True, None, None, {"object_id": kitchen_food.id}

        return False, "No food available anywhere", None, {}

    elif action_type == "DRINK":
        from app.db.models import ResourceBalance
        if needs is None:
            from app.db.models import CharacterNeeds
            needs = session.query(CharacterNeeds).filter_by(character_id=character.id).one()
        if needs.thirst >= 100:
            return False, "Thirst already full", None, {}

        # Community water ResourceBalance > 0
        community_org = _ctx_get("org_by_type", _org_by_type).get("community")
        if not community_org:
            return False, "No community organization for water", None, {}

        water_balance = (
            session.query(ResourceBalance)
            .filter_by(
                world_id=world_id, resource_key="water",
                owner_type="organization", owner_id=str(community_org.id)
            )
            .first()
        )

        if not water_balance or water_balance.quantity < settings.economy.water_per_drink:
            return False, "No water available in community supply", None, {}

        well_loc = _ctx_get("loc_by_type", _loc_by_type).get("well")
        if not well_loc:
            return False, "No well available in world", None, {}

        if character.location_id != well_loc.id:
            return True, "Needs to move to well to drink", well_loc.id, {}
        return True, None, None, {}

    elif action_type == "WORK":
        job = session.query(CharacterJob).filter_by(character_id=character.id).first()
        if not job:
            return False, "Character has no job", None, {}

        from app.db.models import Job
        job_record = session.query(Job).filter_by(id=job.job_id).one()

        if job_record.location_id and character.location_id != job_record.location_id:
            return True, "Needs to move to workplace", job_record.location_id, {}
        return True, None, None, {}

    elif action_type == "MOVE":
        # #82 (A3): authoritative player MOVE. POST /actions carries
        # params.location_id: validate that the destination exists and a
        # route exists in the edges graph, and compute the path HERE so the
        # enqueued task completes with a real arrival. Previously this branch
        # was a stub — the task was created without a path and completion
        # silently changed nothing (HTTP 201 but no arrival, no event).
        request_params = params or {}
        dest_raw = request_params.get("location_id")
        if dest_raw is None:
            # Review F1 (#82): no internal caller reaches this branch without
            # a destination (utility skips MOVE entirely; NPC/goal producers
            # enqueue MOVE directly with precomputed paths). A destination-
            # less MOVE here can only be a client POST — reject it instead of
            # enqueuing a task whose completion is a silent no-op.
            return False, "location_id required", None, {}
        from app.world.seed_world import find_path

        try:
            dest_id = int(dest_raw)
        except (TypeError, ValueError):
            return False, "unknown destination", None, {}
        dest = session.get(Location, dest_id)
        if dest is None or dest.world_id != world_id:
            return False, "unknown destination", None, {}
        if dest_id == character.location_id:
            # Review F5 (#82): find_path would return ([from], 0) — a no-op
            # move with a spurious CHARACTER_MOVED. The client guards same-
            # location clicks; the server now guards it too.
            return False, "already at destination", None, {}
        path, total_min = find_path(
            session, world_id, character.location_id, dest_id
        )
        if not path:
            return False, "impossible route", None, {}
        return True, None, None, {
            "path": path, "total_minutes": total_min,
            "from": character.location_id,
        }

    elif action_type == "BUY_ITEM":
        # At shop (needs_move=shop)
        shop_loc = _ctx_get("loc_by_type", _loc_by_type).get("shop")
        if not shop_loc:
            return False, "No shop available in world", None, {}

        # Shop org owns stock of any food type at shop location
        shop_org = _ctx_get("org_by_type", _org_by_type).get("business")
        if not shop_org:
            return False, "No business organization for shop", None, {}

        stock_item = session.query(WorldObject).filter(
            WorldObject.world_id == world_id,
            WorldObject.location_id == shop_loc.id,
            WorldObject.owner_organization_id == shop_org.id,
            WorldObject.object_type.like("food%")
        ).order_by(WorldObject.id).first()

        if not stock_item:
            return False, "Shop has no food stock", None, {}

        # Character balance >= price
        # Use economy.get_balance
        from app.economy import get_balance, open_account
        char_acc = open_account(session, world_id, "character", character.id)
        price = settings.economy.prices.get(stock_item.object_type, 0)
        if get_balance(session, char_acc.id) < price:
            return False, "Insufficient funds", None, {}

        if character.location_id != shop_loc.id:
            return True, "Needs to move to shop to buy item", \
                shop_loc.id, {"object_id": stock_item.id, "price": price}
        return True, None, None, {"object_id": stock_item.id, "price": price}

    elif action_type == "SOCIALIZE":
        from app.db.models import Relationship
        if needs is None:
            from app.db.models import CharacterNeeds
            needs = session.query(CharacterNeeds).filter_by(character_id=character.id).one()

        # Gating by social.enabled and need threshold
        if not settings.social.enabled:
            return False, "Social system disabled", None, {}
        if needs.social >= settings.social.social_action_threshold:
            return False, "Social need not high enough", None, {}

        # Prefetch: one query per decision instead of per candidate (N+1
        # elimination — performance trigger R10). Relationship affection is
        # memoized in the per-decision ctx when available.
        others = session.query(Character).filter(
            Character.world_id == world_id,
            Character.alive,
            Character.id != character.id
        ).all()

        def _aff_by_pair():
            return {
                (rel.character_a, rel.character_b): rel.affection
                for rel in session.query(Relationship)
                .filter_by(world_id=world_id)
                .all()
            }

        aff_by_pair = _ctx_get("aff_by_pair", _aff_by_pair)
        initial = settings.social.initial_affection

        def get_affection(target):
            a, b = sorted([character.id, target.id])
            return aff_by_pair.get((a, b), initial)

        def select_best(candidates):
            scored = sorted(
                ((get_affection(c), c.id, c) for c in candidates),
                key=lambda x: (-x[0], x[1]),
            )
            for aff, _cid, c in scored:
                if aff > settings.social.refusal_threshold:
                    return c, aff
            return None, None

        # Aggravated seek: an active feud (affection < -30, the conflict
        # boundary used by the completion hook) makes the character seek
        # their worst enemy out, wherever they are (spec §98 narrative:
        # seeded conflicts must play out; burnout via the refusal gate).
        feuds = [c for c in others if get_affection(c) < -30]
        best_target, best_affection = select_best(feuds)
        if best_target is not None:
            if best_target.location_id == character.location_id:
                return True, None, None, {
                    "target_id": best_target.id,
                    "affection_at_start": best_affection,
                }
            return True, "Seeking out an active feud partner", \
                best_target.location_id, {
                    "target_id": best_target.id,
                    "affection_at_start": best_affection,
                }

        # Co-located candidates first (no movement needed).
        co_located = [c for c in others if c.location_id == character.location_id]
        best_target, best_affection = select_best(co_located)
        if best_target is not None:
            return True, None, None, {
                "target_id": best_target.id,
                "affection_at_start": best_affection,
            }

        # Nobody acceptable here: seek the best candidate globally and move
        # to THEIR current location (spec amendment: target-seeking instead
        # of a generic hub — guarantees encounters; completion applies the
        # interaction to the decision-time target if still alive).
        best_target, best_affection = select_best(others)
        if best_target is None:
            return False, "No acceptable social targets", None, {}
        return True, "Needs to move to the chosen social target", \
            best_target.location_id, {
                "target_id": best_target.id,
                "affection_at_start": best_affection,
            }

    elif action_type == "TRAVEL_EXTERNAL":
        # M7 (SPEC §39): off-island trip via external service catalog.
        request_params = params or {}
        if not request_params or request_params.get("__utility_probe__"):
            # Utility probe without explicit params: never auto-picked (П2).
            return False, "External travel requires explicit parameters", None, {}

        from app.db.models import ExternalService
        from app.economy import get_balance, open_account

        # NPC gate: MVP players only (П2; utility never reaches here anyway —
        # action is not in ACTION_REGISTRY, this is a belt-and-suspenders check).
        if character.type != "player" and not settings.external.npc_utility:
            return False, "External travel disabled for NPCs", None, {}

        service_id = request_params.get("service_id")
        if service_id is None:
            return False, "Missing service_id", None, {}
        service = session.get(ExternalService, service_id)
        if service is None or service.world_id != world_id:
            return False, "Unknown external service", None, {}

        purpose = str(request_params.get("purpose", "")).strip()
        if not purpose or len(purpose) > 64:
            return False, "Purpose must be 1-64 characters", None, {}

        travel_cost = settings.external.travel_cost
        items: dict = {}
        if service.service_type == "purchase":
            raw_items = request_params.get("items") or {}
            if not isinstance(raw_items, dict) or not raw_items:
                return False, "Purchase travel requires items", None, {}
            for item_type, qty in raw_items.items():
                if service.item_type != item_type:
                    return False, f"Service does not offer {item_type}", None, {}
                if not isinstance(qty, int) or not (1 <= qty <= 10):
                    return False, "Item quantity must be 1-10", None, {}
                items[item_type] = qty
        elif items or params.get("items"):
            return False, "Only purchase services accept items", None, {}

        basket_cost = sum(items[t] * service.price for t in items)
        char_acc = open_account(session, world_id, "character", character.id)
        needed = travel_cost + basket_cost
        if get_balance(session, char_acc.id) < needed:
            return False, "Insufficient funds", None, {}

        extra = {
            "service_id": service.id, "purpose": purpose, "items": items,
            "travel_cost": travel_cost, "basket_cost": basket_cost,
            "ext_location_id": service.external_location_id,
        }
        if service.service_type == "treatment":
            from app.db.models import CharacterHealth
            health = session.get(CharacterHealth, character.id)
            if health is None or health.health >= 100.0:
                return False, "Health already full", None, {}

        # Departure from the pier (§39: port first)
        pier = _ctx_get("loc_by_type", _loc_by_type).get("pier")
        if not pier:
            return False, "No pier available in world", None, {}
        if character.location_id != pier.id:
            return True, "Needs to move to pier", pier.id, extra
        return True, None, None, extra

    elif action_type == "CREATIVE_WORK":
        # #465 (044-P1): creativity pilot — workshop + one owned wood_pile,
        # 120 game minutes. Read-only: material is consumed at completion.
        workshop_loc = _ctx_get("loc_by_type", _loc_by_type).get("workshop")
        if not workshop_loc:
            return False, "No workshop available in world", None, {}

        wood_rows = session.query(WorldObject).filter_by(
            world_id=world_id,
            owner_character_id=character.id,
            object_type="wood_pile",
        ).all()
        if sum(row.quantity for row in wood_rows) < 1:
            return False, "No wood_pile available for creative work", None, {}

        extra = {"workshop_id": workshop_loc.id}
        if character.location_id != workshop_loc.id:
            return True, "Needs to move to workshop", workshop_loc.id, extra
        return True, None, None, extra

    elif action_type == "SHARED_MEAL":
        # #466 (044-P2 §6.2): social pilot — meal at the kitchen with one
        # co-located alive NPC, 2 kitchen food units, 45 game minutes.
        # Read-only: the target is locked here, effects apply at completion.
        if not settings.social.enabled:
            return False, "Social system disabled", None, {}

        # 044 §6.2 autonomy criterion: an NPC only picks the meal when it
        # answers a low need (social below the socialize threshold or hunger
        # below the critical threshold). Player intent overrides need gates
        # (same rule as queued goals).
        if character.type == "npc":
            if needs is None:
                from app.db.models import CharacterNeeds
                needs = session.query(CharacterNeeds).filter_by(
                    character_id=character.id
                ).one()
            hunger_threshold = settings.needs.critical_thresholds.get(
                "hunger", 20.0
            )
            if (
                needs.social >= settings.social.social_action_threshold
                and needs.hunger >= hunger_threshold
            ):
                return False, "Neither hunger nor social need is low enough", \
                    None, {}

        # Deterministic kitchen: same ordered lookup as SHARED_MEAL completion
        # (order_by(Location.id).first()), unlike the generic _loc_by_type
        # helper (which must keep its behavior for other action types).
        kitchen_loc = (
            session.query(Location)
            .filter_by(world_id=world_id, type="kitchen")
            .order_by(Location.id)
            .first()
        )
        if not kitchen_loc:
            return False, "No kitchen available in world", None, {}

        food_rows = session.query(WorldObject).filter(
            WorldObject.world_id == world_id,
            WorldObject.location_id == kitchen_loc.id,
            WorldObject.object_type.like("food%"),
        ).all()
        if sum(row.quantity for row in food_rows) < 2:
            return False, "Not enough food at the kitchen", None, {}

        # Co-located alive NPC candidates at the kitchen. Player <-> player
        # interactions are out of scope (044 §6.2 «Не обещать»).
        from app.db.models import Character as _Character
        from app.db.models import Relationship
        candidates = session.query(_Character).filter(
            _Character.world_id == world_id,
            _Character.alive,
            _Character.location_id == kitchen_loc.id,
            _Character.id != character.id,
            _Character.type == "npc",
        ).all()

        def _aff_by_pair():
            return {
                (rel.character_a, rel.character_b): rel.affection
                for rel in session.query(Relationship)
                .filter_by(world_id=world_id)
                .all()
            }

        aff_by_pair = _ctx_get("aff_by_pair", _aff_by_pair)
        initial = settings.social.initial_affection

        def get_affection(target):
            a, b = sorted([character.id, target.id])
            return aff_by_pair.get((a, b), initial)

        # Reuse the SOCIALIZE deterministic ordering: best affection first,
        # id tie-break, refusal threshold gate.
        scored = sorted(
            ((get_affection(c), c.id, c) for c in candidates),
            key=lambda x: (-x[0], x[1]),
        )
        best_target = None
        best_affection = None
        for aff, _cid, c in scored:
            if aff > settings.social.refusal_threshold:
                best_target, best_affection = c, aff
                break
        if best_target is None:
            return False, "No co-located social target at kitchen", None, {}

        extra = {
            "target_id": best_target.id,
            "affection_at_start": best_affection,
        }
        if character.location_id != kitchen_loc.id:
            return True, "Needs to move to kitchen for shared meal", \
                kitchen_loc.id, extra
        return True, None, None, extra

    return False, "Unknown action type", None, {}
