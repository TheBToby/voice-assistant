"""Wire protocol between satellite (ESP32) and bridge, over one WebSocket
connection per conversation (`/api/ws`).

Satellite -> bridge:
  - binary frames: PCM16LE mono audio chunks at `satellite_sample_rate`
  - text JSON:     {"type": "bye"}  (satellite ends the conversation)

Bridge -> satellite:
  - binary frames: TTS PCM16LE mono audio chunks at `tts_sample_rate`
                  (streaming playback: play every chunk as it arrives)
  - text JSON control messages (see below)

Control messages bridge -> satellite:
  {"type": "session_start", "tts_sample_rate": int, "audio_sample_rate": int}
  {"type": "phase", "phase": "listening"|"thinking"|"speaking"|"idle"|"error"}
  {"type": "barge_in"}                       (stop playback, clear buffers)
  {"type": "end", "reason": str}             (conversation over, close WS)
  {"type": "error", "message": str}
"""

import json
from typing import Any

# Phases drive the LED state machine on the satellite.
PHASE_LISTENING = "listening"
PHASE_THINKING = "thinking"
PHASE_SPEAKING = "speaking"
PHASE_IDLE = "idle"
PHASE_ERROR = "error"


def encode(message: dict[str, Any]) -> str:
    return json.dumps(message)


def session_start(tts_sample_rate: int, audio_sample_rate: int) -> str:
    return encode(
        {
            "type": "session_start",
            "tts_sample_rate": tts_sample_rate,
            "audio_sample_rate": audio_sample_rate,
        }
    )


def phase(name: str) -> str:
    return encode({"type": "phase", "phase": name})


def barge_in() -> str:
    return encode({"type": "barge_in"})


def end(reason: str) -> str:
    return encode({"type": "end", "reason": reason})


def error(message: str) -> str:
    return encode({"type": "error", "message": message})


def decode_text(raw: str) -> dict[str, Any] | None:
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None
