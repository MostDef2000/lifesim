"""Wish service facade (W2-B, 026 §6).

The pinned contract names this module (``app.actions.wishes``); the
implementation lives in :mod:`app.actions.lifecycle`, the runtime seam that
may touch the #399 command fence. This module only re-exports.
"""

from app.actions.lifecycle import (
    WISH_DEFER_COOLDOWN_GAME_MINUTES,
    WISH_TTL_GAME_MINUTES,
    accept_wish,
    defer_wish,
    expire_wish,
    propose_wish,
)

__all__ = [
    "WISH_DEFER_COOLDOWN_GAME_MINUTES",
    "WISH_TTL_GAME_MINUTES",
    "accept_wish",
    "defer_wish",
    "expire_wish",
    "propose_wish",
]
