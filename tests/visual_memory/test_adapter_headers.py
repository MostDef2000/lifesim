"""PR-3B: ComfyUI adapter provenance header mapping (effective_metadata)."""
from __future__ import annotations

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
if str(DEPLOY) not in sys.path:
    sys.path.insert(0, str(DEPLOY))

import comfy_adapter  # noqa: E402


def test_txt2img_headers():
    headers = comfy_adapter.effective_metadata("flux", "", False)
    assert headers == {
        "X-Lifesim-Workflow-Version": "observation-graph-v1",
        "X-Lifesim-Workflow-Kind": "txt2img",
        "X-Lifesim-Effective-Model": "flux1-dev-fp8.safetensors",
        "X-Lifesim-Effective-Lora": "none",
    }
    assert headers["X-Lifesim-Workflow-Version"] == (
        comfy_adapter.WORKFLOW_VERSION)


def test_kontext_headers():
    headers = comfy_adapter.effective_metadata("flux", "", True)
    assert headers["X-Lifesim-Workflow-Kind"] == "kontext"
    assert headers["X-Lifesim-Effective-Model"] == comfy_adapter.KONTEXT_UNET
    assert headers["X-Lifesim-Effective-Lora"] == "none"
    assert headers["X-Lifesim-Workflow-Version"] == "observation-graph-v1"


def test_effective_lora_mapping_known_basename_and_unknown():
    known = comfy_adapter.effective_metadata(
        "flux", "flux1-uncensored.safetensors", False)
    assert known["X-Lifesim-Effective-Lora"] == "flux1-uncensored.safetensors"
    # Only KNOWN_LORAS members are loaded by the graph; unknown or
    # path-prefixed names are not applied -> effective "none".
    unknown = comfy_adapter.effective_metadata(
        "flux", "other-lora.safetensors", False)
    assert unknown["X-Lifesim-Effective-Lora"] == "none"
    path_prefixed = comfy_adapter.effective_metadata(
        "flux", "loras/flux1-uncensored.safetensors", False)
    assert path_prefixed["X-Lifesim-Effective-Lora"] == "none"


def test_pony_and_checkpoint_alias_model_mapping():
    pony = comfy_adapter.effective_metadata("pony", "", False)
    assert pony["X-Lifesim-Effective-Model"] == "ponyDiffusionV6XL.safetensors"
    alias = comfy_adapter.effective_metadata(
        "flux1-dev-fp8.safetensors", "", False)
    assert alias["X-Lifesim-Effective-Model"] == "flux1-dev-fp8.safetensors"


def test_unknown_model_raises_value_error():
    with pytest.raises(ValueError):
        comfy_adapter.effective_metadata("unknown-model", "", False)
