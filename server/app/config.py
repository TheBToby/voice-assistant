"""Bridge configuration — all values come from container environment variables (12-factor).

Productive values are injected by a secret manager; `.env.example` documents every
variable and never contains real values.
"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Mistral ------------------------------------------------------------
    mistral_api_key: str = ""
    mistral_agent_id: str = ""
    mistral_server_url: str = "https://api.mistral.ai"

    # STT (Voxtral realtime, WebSocket)
    mistral_stt_model: str = "voxtral-mini-transcribe-realtime-3"
    stt_language: str = ""  # ISO 639-1, e.g. "de"; empty = auto-detect
    stt_target_streaming_delay_ms: int = 480
    turn_min_silence_ms: int = 500
    turn_end_timeout_ms: int = 3000
    turn_start_threshold: float = 0.5
    turn_end_threshold: float = 0.33
    turn_eager_end_threshold: float = 0.5

    # TTS (Voxtral realtime, WebSocket)
    mistral_tts_model: str = "voxtral-mini-tts-3-0"
    mistral_tts_voice_id: str = ""  # empty = provider default voice
    mistral_tts_response_format: str = "pcm"
    # Sample rate of the TTS PCM downlink, announced to the satellite in
    # `session_start` so its resampler can be configured. Voxtral TTS emits
    # 24 kHz PCM by default.
    mistral_tts_sample_rate: int = 24000

    # --- Satellite link ------------------------------------------------------
    host: str = "0.0.0.0"
    port: int = 8000
    # Sample rate of the satellite uplink (PCM16LE mono).
    satellite_sample_rate: int = 16000
    # Optional shared token; the satellite passes it as ?token= on the WS URL.
    # Empty disables authentication (trusted LAN).
    satellite_auth_token: str = ""

    # --- Session behaviour ---------------------------------------------------
    # Conversation closes when no new turn starts within this window after the
    # assistant finished speaking (follow-up listening window).
    follow_up_timeout_ms: int = 8000
    # Hard budget for one conversation, independent of activity.
    max_session_duration_ms: int = 120000
    # Grace period after turn.end to collect late transcription deltas before
    # the turn is sent to the agent.
    turn_flush_timeout_ms: int = 1000
    # Full-duplex barge-in: user speech during the assistant reply interrupts
    # playback and the running generation.
    barge_in: bool = True
    # Initial Mistral WebSocket connect attempts with exponential backoff.
    mistral_connect_attempts: int = 3
    mistral_connect_backoff_base_ms: int = 500

    # --- Logging -------------------------------------------------------------
    log_level: str = "INFO"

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
