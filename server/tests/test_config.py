"""Tests for Settings validation, especially LOG_LEVEL normalization."""

import pytest

from app.config import Settings


def make_settings(**overrides) -> Settings:
    defaults = dict(mistral_api_key="test-key", mistral_agent_id="ag_test")
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("INFO", "INFO"),
        ("info", "INFO"),
        ("Info", "INFO"),
        ("debug", "DEBUG"),
        ("WARNING", "WARNING"),
        ("error", "ERROR"),
        ("critical", "CRITICAL"),
        ("  info  ", "INFO"),
        ("", "INFO"),
    ],
)
def test_log_level_normalization(raw, expected):
    assert make_settings(log_level=raw).log_level == expected


def test_log_level_default():
    assert make_settings().log_level == "INFO"


def test_barge_in_default_disabled():
    assert make_settings().barge_in is False


def test_log_level_invalid_raises_clear_error():
    with pytest.raises(ValueError, match="LOG_LEVEL must be one of"):
        make_settings(log_level="VERBOSE")
