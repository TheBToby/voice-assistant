"""Custom audio interface between the satellite WebSocket and the Voice Agents SDK.

The SDK's session audio format is fixed: 16-bit signed PCM, mono, 48 kHz in
both directions (docs.mistral.ai/studio/audio/voice-agents/custom-audio).
The satellite link keeps its own rates (uplink `satellite_sample_rate`,
downlink `satellite_downlink_sample_rate`), so this module resamples:

  satellite WS (PCM16 mono, uplink rate)   -> 48 kHz -> Voice Agents session
  Voice Agents session (48 kHz PCM16 mono) -> downlink rate -> satellite WS

No microphone/speaker code: `input_audio()` yields uplink chunks fed by the
session's satellite pump, `output_audio()` hands resampled agent audio to the
session's send callback. Gating (only forward while the agent is speaking,
drop chunks on barge-in) lives in the session, not here.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable

import numpy as np
from mistralai.extra.voice_agents import AudioInterface

log = logging.getLogger("bridge.voice_agent")

SDK_SAMPLE_RATE = 48_000


class PcmResampler:
    """Streaming linear-interpolation resampler for PCM16LE mono samples."""

    def __init__(self, src_rate: int, dst_rate: int) -> None:
        if src_rate <= 0 or dst_rate <= 0:
            raise ValueError("sample rates must be positive")
        self._step = src_rate / dst_rate  # input samples per output sample
        self._pending = np.zeros(0, dtype=np.int16)
        self._pos = 0.0  # read position relative to self._pending[0]

    def push(self, data: bytes) -> bytes:
        """Resample one chunk; returns b"" when more input is needed."""
        if not data:
            return b""
        samples = np.frombuffer(data, dtype=np.int16)
        self._pending = np.concatenate((self._pending, samples))
        n = len(self._pending)
        out: list[int] = []
        while self._pos + 1 < n:
            idx = int(self._pos)
            frac = self._pos - idx
            a = int(self._pending[idx])
            b = int(self._pending[idx + 1])
            value = round(a + (b - a) * frac)
            out.append(min(32767, max(-32768, value)))
            self._pos += self._step
        # Keep the interpolation anchor sample for the next chunk.
        keep_from = int(self._pos)
        self._pending = self._pending[keep_from:]
        self._pos -= keep_from
        if not out:
            return b""
        return np.array(out, dtype=np.int16).tobytes()


class SatelliteAudioInterface(AudioInterface):
    """AudioInterface that bridges one satellite conversation to the SDK session."""

    def __init__(
        self,
        *,
        uplink_rate: int,
        downlink_rate: int,
        on_output: Callable[[bytes], Awaitable[None]],
    ) -> None:
        self._on_output = on_output
        self._input_resampler = PcmResampler(uplink_rate, SDK_SAMPLE_RATE)
        self._output_resampler = PcmResampler(SDK_SAMPLE_RATE, downlink_rate)
        self._input_queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._running = False

    async def start(self) -> None:
        self._running = True

    def input_audio(self) -> AsyncIterator[bytes]:
        return self._read_input()

    async def _read_input(self) -> AsyncIterator[bytes]:
        while self._running:
            chunk = await self._input_queue.get()
            if chunk is None:
                return
            resampled = self._input_resampler.push(chunk)
            if resampled:
                yield resampled

    async def output_audio(self, audio: bytes) -> None:
        if not self._running:
            return
        resampled = self._output_resampler.push(audio)
        if resampled:
            await self._on_output(resampled)

    async def stop(self) -> None:
        self._running = False
        self._input_queue.put_nowait(None)

    def feed_input(self, chunk: bytes) -> None:
        """Called by the session's satellite pump for every uplink PCM chunk."""
        if self._running:
            self._input_queue.put_nowait(chunk)
