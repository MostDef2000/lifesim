"""R6 (#504): reuse the visual_memory world fixture for the real
observation-service tests (same env builder, no copy)."""

from tests.visual_memory.conftest import vm_env  # noqa: F401
