"""#441 M1: only live wishes prevent a new proposal for the same key."""

import pytest
from tests.m400.test_wish_acceptance import (
    _accept,
    _accept_idle_and_activate,
    _defer,
    _join,
    _propose,
    wish_env,
)

from app.db.models import CharacterWish
from app.presence.lease import leave, serialized

__all__ = ["wish_env"]


def _history(env):
    with env.factory() as session:
        return {
            row.id: {col.name: getattr(row, col.name) for col in CharacterWish.__table__.columns}
            for row in session.query(CharacterWish).all()
        }


def _rejoin(env, old_epoch, game):
    with env.factory() as session:
        with serialized(session):
            leave(
                session, character_id=env.character_id, owner_id=env.owner_id,
                session_generation=env.owner_generation, client_instance_id="tab-a",
                runtime_generation="runtime-1", game_timestamp=game, event_cursor=10,
                clock=env.clock,
            )
            session.commit()
    epoch = _join(env)
    assert epoch > old_epoch
    return epoch


@pytest.mark.parametrize("stale_by", ["ttl-boundary", "prior-epoch"])
def test_stale_proposal_does_not_block_or_rewrite_history(wish_env, stale_by):
    env = wish_env
    epoch = _join(env)
    old_id = _propose(env, epoch=epoch, game=100, valid_until_game=110)
    before = _history(env)
    assert before[old_id]["status"] == "proposed"

    game = 110
    if stale_by == "prior-epoch":
        game = 105  # still within the old proposal's TTL
        epoch = _rejoin(env, epoch, game)
    else:
        assert _propose(env, epoch=epoch, game=game - 1) is None

    new_id = _propose(env, epoch=epoch, game=game)
    assert new_id is not None and new_id != old_id
    after = _history(env)
    assert set(after) == {old_id, new_id}
    assert after[old_id] == before[old_id]
    new = after[new_id]
    assert (new["dedup_key"], new["status"], new["authority_epoch"], new["created_game"]) == (
        before[old_id]["dedup_key"], "proposed", epoch, game,
    )


@pytest.mark.parametrize("status", ["accepted", "running", "deferred"])
def test_live_wish_still_blocks_same_key_without_rewriting_history(wish_env, status):
    env = wish_env
    epoch = _join(env)
    if status == "running":
        wish_id, _ = _accept_idle_and_activate(env, epoch=epoch)
    else:
        wish_id = _propose(env, epoch=epoch)
        if status == "accepted":
            _accept(env, wish_id, epoch=epoch)
        else:
            _defer(env, wish_id, epoch=epoch)

    before = _history(env)
    row = before[wish_id]
    assert row["status"] == status
    if status == "deferred":
        game = row["deferred_until_game"] - 1
    else:
        game = row["valid_until_game"] + 1
    epoch = _rejoin(env, epoch, game)
    assert _propose(env, epoch=epoch, game=game) is None
    assert _history(env) == before
    if status == "deferred":
        new_id = _propose(env, epoch=epoch, game=game + 1)
        assert new_id is not None and new_id != wish_id
        assert _history(env)[wish_id] == row
