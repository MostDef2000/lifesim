"""M6 T6: file asset store — local filesystem (§5), traversal-safe paths."""
from __future__ import annotations

import os
import re
import uuid
from pathlib import Path

from app.config.config import VisualConfig

# #472 visual memory PR-3B: observation files are flat names under the same
# visual storage root (obs-<token>.png / fragment-<token>.png). Tokens are
# server-generated uuid4 hex; the regex is defense in depth next to the
# traversal guard in _resolve (no '/', '..', or leading dot can pass).
_OBSERVATION_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")


class AssetStore:
    """Saves/reads asset bytes under storage_dir. Paths stored in DB are relative."""

    def __init__(self, config: VisualConfig):
        self._root = Path(config.storage_dir).resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    def save(self, asset_id: int, data: bytes) -> str:
        relative = f"{asset_id}.png"
        target = self._resolve(relative)
        target.write_bytes(data)
        return relative

    # ---- #472 visual memory observation storage (additive helpers) ----
    @staticmethod
    def _check_observation_token(token: str) -> str:
        if not isinstance(token, str) or not _OBSERVATION_TOKEN_RE.match(token):
            raise ValueError(f"unsafe observation token: {token!r}")
        return token

    def _atomic_write(self, relative: str, data: bytes) -> str:
        """Write bytes to a sibling temp file then os.replace (same root).

        A crashed/partial write never leaves a half-written target at the
        final path; the temp name is itself validated by _resolve.
        """
        target = self._resolve(relative)
        temp_relative = f"{relative}.tmp-{uuid.uuid4().hex}"
        temp = self._resolve(temp_relative)
        try:
            with open(temp, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, target)
        except BaseException:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return relative

    def save_observation_png(self, token: str, data: bytes) -> str:
        """Store an observation render PNG as flat ``obs-<token>.png``."""
        token = self._check_observation_token(token)
        return self._atomic_write(f"obs-{token}.png", data)

    def save_observation_fragment(self, token: str, data: bytes) -> str:
        """Store an observation fragment PNG as ``fragment-<token>.png``."""
        token = self._check_observation_token(token)
        return self._atomic_write(f"fragment-{token}.png", data)

    def read(self, storage_path: str) -> bytes:
        return self._resolve(storage_path).read_bytes()

    def exists(self, storage_path: str) -> bool:
        return self._resolve(storage_path).exists()

    def remove(self, storage_path: str) -> None:
        """Delete an asset file (#138 account deletion). Same traversal guard."""
        self._resolve(storage_path).unlink(missing_ok=True)

    def _resolve(self, relative: str) -> Path:
        if "/" in relative or ".." in relative or relative.startswith("."):
            raise ValueError(f"unsafe storage path: {relative!r}")
        target = (self._root / relative).resolve()
        if target.parent != self._root:
            raise ValueError(f"unsafe storage path: {relative!r}")
        return target
