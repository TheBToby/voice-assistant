"""Bridge configuration — all values come from container environment variables (12-factor).

Productive values are injected by a secret manager; `.env.example` documents every
variable and never contains real values.

STT/TTS/LLM models, voice, instructions, tools/MCP and turn detection are NOT
configured here: they live in the saved Mistral Studio Voice Agent and are
versioned there. The bridge only selects the agent (and optionally overrides
voice/version per session).
"""

from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Mistral ------------------------------------------------------------
    mistral_api_key: str = ""
    mistral_agent_id: str = ""
    mistral_server_url: str = "https://api.mistral.ai"
    # Optional per-session override of the saved agent's voice; empty = saved
    # agent configuration.
    mistral_voice_id: str = ""
    # Optional pin of the saved agent version; empty = latest version.
    mistral_agent_version: str = ""

    # --- Satellite link ------------------------------------------------------
    host: str = "0.0.0.0"
    port: int = 8000
    # Sample rate of the satellite uplink (PCM16LE mono). The bridge resamples
    # to the 48 kHz format of the Voice Agents SDK.
    satellite_sample_rate: int = 16000
    # Sample rate of the downlink to the satellite (PCM16LE mono), announced in
    # `session_start` so its resampler can be configured. The SDK emits 48 kHz;
    # the bridge resamples to this rate.
    satellite_downlink_sample_rate: int = 24000
    # Optional shared token sent as "Authorization: Bearer <token>".
    # Legacy query tokens are accepted during migration and redacted in logs.
    # Empty disables authentication (trusted LAN).
    satellite_auth_token: str = ""

    # --- Session behaviour ---------------------------------------------------
    # Conversation closes when no new turn starts within this window after the
    # final response. Active tool calls pause the follow-up timer.
    follow_up_timeout_ms: int = 8000
    # Hard budget for one conversation, independent of activity.
    max_session_duration_ms: int = 120000
    # Full-duplex barge-in. True = inherit the saved agent's
    # turn.allow_interruptions; false = force interruptions off and keep
    # reply audio playing despite user transcripts.
    barge_in: bool = False

    # --- Logging -------------------------------------------------------------
    # Python logging level. Case-insensitive; the Dockerfile normalizes the
    # value to lowercase for the uvicorn CLI (which only accepts lowercase).
    log_level: str = "INFO"

    @field_validator("log_level")
    @classmethod
    def _normalize_log_level(cls, value: str) -> str:
        level = value.strip().upper()
        if not level:
            return "INFO"
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if level not in allowed:
            raise ValueError(
                "LOG_LEVEL must be one of "
                f"{sorted(allowed)} (case-insensitive), got {value!r}"
            )
        return level

    @property
    def agent_version(self) -> int | None:
        """Parsed MISTRAL_AGENT_VERSION; None = latest saved version."""
        raw = self.mistral_agent_version.strip()
        return int(raw) if raw else None

    def validate_required(self) -> None:
        missing = [
            name
            for name, value in (
                ("MISTRAL_API_KEY", self.mistral_api_key),
                ("MISTRAL_AGENT_ID", self.mistral_agent_id),
            )
            if not value
        ]
        if missing:
            raise RuntimeError(
                "Missing required environment variables: " + ", ".join(missing)
            )


@lru_cache
def get_settings() -> Settings:
    return Settings()
