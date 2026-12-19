"""#441: the live owner gets a read-only projection of actionable wishes."""

from fastapi.testclient import TestClient
from sqlalchemy import event, select
from tests.helpers import auth_client, make_user
from tests.m399.test_activation_authority import _accept_wish
from tests.m399.test_takeover_b4 import _flag_off, _joined, _seed_task, arbiter_env

from app.api.app import create_app
from app.db.models import (
    Character,
    CharacterCommandReceipt,
    CharacterPresence,
    CharacterPresenceEvent,
    CharacterPresenceParticipant,
    CharacterTask,
    CharacterTaskAuthority,
    CharacterWish,
    World,
    WorldClock,
    WorldEvent,
)

__all__ = ["arbiter_env"]


def _url(env, epoch):
    return f"/characters/{env.character_id}/wishes?authority_epoch={epoch}"


def _offer_row(env, epoch, **overrides):
    # Persist histories the proposal command would not create in a single epoch.
    return CharacterWish(**({
        "world_id": env.world_id,
        "character_id": env.character_id,
        "authority_epoch": epoch,
        "status": "proposed",
        "action_type": "EAT",
        "params": {"object_id": 42},
        "source_text": "I want to eat",
        "reason": "Hungry",
        "context_revision": 7,
        "created_game": 125,
        "valid_until_game": 126,
    } | overrides))


def _persisted_state(env):
    with env.factory() as session:
        return {
            table.name: session.execute(select(table).order_by(*table.primary_key)).all()
            for table in (
                model.__table__ for model in (
                    CharacterWish, CharacterTask, CharacterTaskAuthority,
                    CharacterCommandReceipt, CharacterPresence, CharacterPresenceParticipant,
                    CharacterPresenceEvent, WorldEvent,
                )
            )
        }


def test_offers_require_flag_owner_and_current_epoch(arbiter_env):
    env = arbiter_env
    with env.factory() as session:
        foreign = make_user(session, "other-owner", "other-owner@example.test")
    off = _flag_off(env)
    with _joined(env) as joined:
        url = _url(env, joined.epoch)
        with auth_client(create_app(off, env.factory), off, env.owner) as client:
            assert client.get(url).status_code == 404

        app = joined.client.app
        with TestClient(app) as anon, auth_client(app, env.settings, foreign) as other:
            assert anon.get(url).status_code == 401
            assert other.get(url).status_code == 403
        missing = joined.client.get(f"/characters/missing/wishes?authority_epoch={joined.epoch}")
        assert missing.status_code == 404, missing.text
        assert missing.json()["detail"] == "character not found"
        stale = joined.client.get(_url(env, joined.epoch + 1))
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"] == "PRESENCE_STALE"


def test_offers_filter_rank_and_do_not_mutate_or_commit(arbiter_env):
    env = arbiter_env
    with _joined(env) as joined:
        _accept_wish(env, joined, "IDLE")  # nonempty task, wish and receipt tables
        epoch = joined.epoch
        with env.factory() as session:
            clock = session.get(WorldClock, env.world_id)
            clock.game_timestamp = 125
            clock.is_paused = True
            session.add(World(id="other-world", seed=1, start_real="0", config_sha256="test"))
            session.flush()
            newest_by_key = _offer_row(env, epoch, dedup_key="hunger")
            tied_newer_id = _offer_row(env, epoch, dedup_key="rest", action_type="REMOVED_ACTION")
            third = _offer_row(
                env, epoch, dedup_key="drink", created_game=123, valid_until_game=None,
            )
            session.add_all([
                newest_by_key,
                tied_newer_id,
                _offer_row(env, epoch, dedup_key="hunger", created_game=124),
                third,
                _offer_row(env, epoch, dedup_key="fourth", created_game=122),
                _offer_row(env, epoch, dedup_key="future", created_game=126, valid_until_game=130),
                _offer_row(env, epoch, dedup_key="ttl-boundary", valid_until_game=125),
                _offer_row(env, epoch, dedup_key="expired", created_game=124, valid_until_game=124),
                _offer_row(env, epoch, dedup_key="old-epoch", authority_epoch=epoch - 1),
                _offer_row(env, epoch, dedup_key="other-character", character_id=env.npc_id),
                _offer_row(env, epoch, dedup_key="other-world", world_id="other-world"),
                _offer_row(env, epoch, dedup_key="resolved", status="accepted"),
                _offer_row(env, epoch, dedup_key="cooling", status="deferred",
                           deferred_until_game=126),
                _offer_row(env, epoch, dedup_key="cooled", status="deferred",
                           deferred_until_game=124),
            ])
            session.commit()

        before = _persisted_state(env)
        commits = []

        def record_commit(_):
            commits.append(True)

        # Also catch an empty ORM commit, which leaves persisted rows unchanged.
        event.listen(env.factory, "after_commit", record_commit)
        event.listen(env.engine, "commit", record_commit)
        response = joined.client.get(_url(env, epoch))

        assert response.status_code == 200, response.text
        body = response.json()
        offers = body["offers"]
        assert body == {"authority_epoch": epoch, "game_timestamp": 125, "offers": offers}
        assert [
            (offer["wish_id"], offer["available"], offer["unavailable_reason"])
            for offer in offers
        ] == [
            (tied_newer_id.id, False, "unknown_action"),
            (newest_by_key.id, True, None),
            (third.id, True, None),
        ]
        assert offers[1] == {
            "wish_id": newest_by_key.id,
            "status": "proposed",
            "action_type": "EAT",
            "source_text": "I want to eat",
            "reason": "Hungry",
            "context_revision": 7,
            "created_game": 125,
            "valid_until_game": 126,
            "available": True,
            "unavailable_reason": None,
        }
        assert all({"params", "dedup_key"}.isdisjoint(offer) for offer in offers)
        assert not commits
        assert _persisted_state(env) == before


def test_offers_report_busy_and_unavailable_character(arbiter_env):
    env = arbiter_env
    with _joined(env) as joined:
        _seed_task(env, task_type="IDLE", status="active", started_at=124, ends_at=130)
        with env.factory() as session:
            session.get(WorldClock, env.world_id).game_timestamp = 125
            row = _offer_row(env, joined.epoch, dedup_key="hunger")
            session.add(row)
            session.commit()

        url = _url(env, joined.epoch)
        for expected in ("busy", "character_unavailable"):
            if expected == "character_unavailable":
                with env.factory() as session:
                    session.get(Character, env.character_id).alive = False
                    session.commit()
            response = joined.client.get(url)
            assert response.status_code == 200, response.text
            offer, = response.json()["offers"]
            assert (offer["wish_id"], offer["available"], offer["unavailable_reason"]) == (
                row.id, False, expected,
            )
