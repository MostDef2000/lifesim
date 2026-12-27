import pytest
from pydantic import ValidationError

from app.config.config import LlmConfig, Settings, VisualConfig, load_config


def test_visual_and_llm_config_defaults():
    visual = VisualConfig()
    assert visual.observations_enabled is False
    assert visual.observation_model == "flux"
    assert visual.observation_lora == ""
    assert visual.observation_image_size == "512x512"
    assert visual.observation_timeout_sec == 240
    assert visual.observation_rpm == 3
    assert visual.observation_max_pending == 16
    assert visual.observation_max_pending_per_user == 2
    assert visual.observation_max_bytes_per_user == 268435456
    assert visual.observation_max_result_bytes == 16777216
    assert visual.observation_claim_window_sec == 600

    llm = LlmConfig()
    assert llm.visual_prompt_enabled is False
    assert llm.visual_prompt_model is None
    assert llm.visual_prompt_timeout_sec == 20
    assert llm.visual_prompt_max_per_day == 200
    assert llm.visual_prompt_max_per_user_per_day == 30

    settings = load_config("config/default.yaml")
    assert isinstance(settings, Settings)
    assert settings.visual.observations_enabled is False
    assert settings.llm.visual_prompt_enabled is False


def test_visual_prompt_timeout_validation_bounds():
    assert LlmConfig(visual_prompt_timeout_sec=15).visual_prompt_timeout_sec == 15
    assert LlmConfig(visual_prompt_timeout_sec=30).visual_prompt_timeout_sec == 30
    for bad in (14, 31, 0, -1):
        with pytest.raises(ValidationError):
            LlmConfig(visual_prompt_timeout_sec=bad)


def test_visual_config_overrides_load():
    settings = load_config("config/default.yaml")
    updated = settings.model_copy(update={
        "visual": settings.visual.model_copy(update={
            "observations_enabled": True,
            "observation_rpm": 5,
        }),
        "llm": settings.llm.model_copy(update={
            "visual_prompt_enabled": True,
            "visual_prompt_model": "qwen-visual",
            "visual_prompt_timeout_sec": 25,
        }),
    })
    assert updated.visual.observations_enabled is True
    assert updated.visual.observation_rpm == 5
    assert updated.llm.visual_prompt_model == "qwen-visual"
    assert updated.llm.visual_prompt_timeout_sec == 25
