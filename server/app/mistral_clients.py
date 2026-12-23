"""Mistral realtime WebSocket clients (STT + TTS) with exponential backoff.

Thin wrappers around the official SDK realtime extra
(`mistralai[realtime]`: `client.audio.realtime` / `client.audio.realtime_speech`).
All model IDs, voice and turn-detection tuning come from Settings.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TypeVar

from mistralai.client import Mistral
from mistralai.client.models import AudioFormat, TurnDetectionConfig

from .config import Settings

log = logging.getLogger("bridge.mistral")

T = TypeVar("T")


async def with_backoff(
    factory: Callable[[], Awaitable[T]],
    attempts: int,
    backoff_base_ms: int,
    what: str,
) -> T:
    """Retry an async connect with exponential backoff (0.5s, 1s, 2s, ...)."""
    delay = backoff_base_ms / 1000.0
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return await factory()
        except Exception as exc:  # SDK raises its own exception types
            last_exc = exc
            log.warning("%s connect attempt %d/%d failed: %s", what, attempt, attempts, exc)
            if attempt < attempts:
                await asyncio.sleep(delay)
                delay *= 2
    assert last_exc is not None
    raise last_exc


async def connect_stt(client: Mistral, settings: Settings):
    """Open a Voxtral realtime transcription WebSocket with turn detection."""
    turn_detection = TurnDetectionConfig(
        start_threshold=settings.turn_start_threshold,
        eager_end_threshold=settings.turn_eager_end_threshold,
        end_threshold=settings.turn_end_threshold,
        min_silence_ms=settings.turn_min_silence_ms,
        end_timeout_ms=settings.turn_end_timeout_ms,
    )

    async def _connect():
        kwargs: dict = {
            "model": settings.mistral_stt_model,
            "audio_format": AudioFormat(
                encoding="pcm_s16le", sample_rate=settings.satellite_sample_rate
            ),
            "target_streaming_delay_ms": settings.stt_target_streaming_delay_ms,
            "turn_detection": turn_detection,
        }
        if settings.stt_language:
            kwargs["language"] = settings.stt_language
        if settings.mistral_server_url != "https://api.mistral.ai":
            kwargs["server_url"] = settings.mistral_server_url
        return await client.audio.realtime.connect(**kwargs)

    return await with_backoff(
        _connect,
        settings.mistral_connect_attempts,
        settings.mistral_connect_backoff_base_ms,
        "STT",
    )


async def connect_tts(client: Mistral, settings: Settings):
    """Open a Voxtral realtime speech WebSocket."""

    async def _connect():
        kwargs: dict = {
            "model": settings.mistral_tts_model,
            "response_format": settings.mistral_tts_response_format,
        }
        if settings.mistral_tts_voice_id:
            kwargs["voice_id"] = settings.mistral_tts_voice_id
        if settings.mistral_server_url != "https://api.mistral.ai":
            kwargs["server_url"] = settings.mistral_server_url
        return await client.audio.realtime_speech.connect(**kwargs)

    return await with_backoff(
        _connect,
        settings.mistral_connect_attempts,
        settings.mistral_connect_backoff_base_ms,
        "TTS",
    )
