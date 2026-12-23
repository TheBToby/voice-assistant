"""One VoiceSession per satellite WebSocket connection (= one wake-word event).

Pipeline (no own VAD/turn/bot logic — all turn handling comes from the
Mistral session):

  satellite WS (PCM16LE mono)
    -> Voxtral realtime STT WebSocket (server-side turn detection)
    -> (beta) Conversations API streaming (the configured agent, tools/MCP
       run server-side at Mistral)
    -> Voxtral realtime TTS WebSocket (text deltas fed as they stream in)
    -> satellite WS (PCM chunks forwarded immediately = streaming playback)

Barge-in: `turn.start` while the assistant is thinking/speaking cancels the
running agent stream, closes the TTS WebSocket (cancels the generation
server-side) and tells the satellite to stop playback immediately.

Lifecycle: the session ends on follow-up timeout, max duration, satellite
bye/disconnect or a fatal Mistral error; every path closes both Mistral
WebSockets and all tasks (no zombie sessions).
"""

import asyncio
import logging
import time
from collections.abc import Coroutine
from typing import Any

from fastapi import WebSocket
from mistralai.client import Mistral
from mistralai.extra.realtime import audio_bytes

from . import protocol
from .agent import AgentConversation
from .config import Settings
from .mistral_clients import connect_stt, connect_tts

log = logging.getLogger("bridge.session")

ERROR_END_REASONS = {
    "stt_error",
    "tts_error",
    "agent_error",
    "mistral_connect_failed",
}


def _error_text(event: Any) -> str:
    for attr in ("error", "message"):
        value = getattr(event, attr, None)
        if isinstance(value, str):
            return value
        if value is not None:
            inner = getattr(value, "message", None)
            if isinstance(inner, str):
                return inner
    return str(event)


class VoiceSession:
    def __init__(
        self,
        ws: WebSocket,
        settings: Settings,
        client: Mistral,
        session_id: str,
    ) -> None:
        self._ws = ws
        self._settings = settings
        self._client = client
        self.session_id = session_id
        self.conversation = AgentConversation(client, settings)

        self._done = asyncio.Event()
        self._end_reason = ""
        self._phase = ""

        self._stt: Any = None
        self._tts: Any = None
        self._tts_pump: asyncio.Task | None = None

        self._tasks: list[asyncio.Task] = []
        self._spawned: set[asyncio.Task] = set()
        self._turn_task: asyncio.Task | None = None
        self._follow_up_task: asyncio.Task | None = None

        self._transcript = ""
        self._pending: str | None = None
        self._turn_seq = 0
        self._flush_event = asyncio.Event()

        self._speaking = False
        self._tts_generation_active = False
        self._interrupted = False

        self._t0 = 0.0
        self._turn_end_time: float | None = None
        self._first_audio_sent = False
        self._first_audio_ms = 0.0
        self._turns = 0
        # Per-session override sent by the satellite in its "hello" message.
        self._follow_up_override_ms: int | None = None

    # ------------------------------------------------------------------ run

    async def run(self) -> None:
        self._t0 = time.monotonic()
        log.info("session %s started (wake word)", self.session_id)
        await self._send_text(
            protocol.session_start(
                self._settings.mistral_tts_sample_rate,
                self._settings.satellite_sample_rate,
            )
        )

        try:
            self._stt, self._tts = await asyncio.gather(
                connect_stt(self._client, self._settings),
                connect_tts(self._client, self._settings),
            )
        except Exception as exc:
            log.error("session %s: Mistral connect failed: %s", self.session_id, exc)
            await self._set_phase(protocol.PHASE_ERROR)
            await self._send_text(protocol.error(f"mistral connect failed: {exc}"))
            self._request_end("mistral_connect_failed")
            await self._finish()
            return

        self._tts_pump = self._spawn(self._pump_tts(self._tts))
        await self._set_phase(protocol.PHASE_LISTENING)

        self._tasks = [
            asyncio.create_task(self._pump_satellite()),
            asyncio.create_task(self._pump_stt()),
            asyncio.create_task(self._max_duration_timer()),
        ]

        await self._done.wait()
        await self._finish()

    async def _finish(self) -> None:
        """Cancel everything, close both Mistral WebSockets, notify satellite."""
        tasks = list(self._tasks) + list(self._spawned)
        if self._tts_pump is not None:
            tasks.append(self._tts_pump)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        for name, conn in (("STT", self._stt), ("TTS", self._tts)):
            if conn is not None:
                try:
                    await conn.close()
                except Exception as exc:
                    log.debug("session %s: %s close failed: %s", self.session_id, name, exc)
        self._stt = None
        self._tts = None

        reason = self._end_reason or "unknown"
        final_phase = (
            protocol.PHASE_ERROR if reason in ERROR_END_REASONS else protocol.PHASE_IDLE
        )
        await self._set_phase(final_phase)
        await self._send_text(protocol.end(reason))

        duration_ms = (time.monotonic() - self._t0) * 1000
        first_audio = (
            f"{self._first_audio_ms:.0f}" if self._first_audio_sent else "none"
        )
        log.info(
            "metric session_end session=%s reason=%s duration_ms=%.0f turns=%d "
            "wake_to_first_audio_ms=%s",
            self.session_id,
            reason,
            duration_ms,
            self._turns,
            first_audio,
        )

    # ------------------------------------------------------------- satellite

    async def _pump_satellite(self) -> None:
        """Satellite -> bridge: binary PCM chunks to STT, JSON control."""
        try:
            while True:
                message = await self._ws.receive()
                if message.get("type") == "websocket.disconnect":
                    self._request_end("satellite_disconnected")
                    return
                chunk = message.get("bytes")
                if chunk is not None:
                    if self._stt is not None and not self._done.is_set():
                        try:
                            await self._stt.send_audio(chunk)
                        except Exception as exc:
                            log.warning("session %s: STT send failed: %s", self.session_id, exc)
                            self._request_end("stt_error")
                            return
                else:
                    text = message.get("text")
                    if text:
                        msg = protocol.decode_text(text)
                        if not msg:
                            continue
                        msg_type = msg.get("type")
                        if msg_type == "bye":
                            self._request_end("satellite_bye")
                            return
                        if msg_type == "hello":
                            # Satellite announces its follow-up listening window.
                            value = msg.get("follow_up_timeout_ms")
                            if isinstance(value, int) and 0 <= value <= 60000:
                                self._follow_up_override_ms = value
                                log.debug(
                                    "session %s: follow-up override %d ms",
                                    self.session_id,
                                    value,
                                )
        except asyncio.CancelledError:
            raise
        except Exception:
            self._request_end("satellite_disconnected")

    async def _send_text(self, payload: str) -> bool:
        try:
            await self._ws.send_text(payload)
            return True
        except Exception:
            return False

    async def _send_bytes(self, payload: bytes) -> bool:
        try:
            await self._ws.send_bytes(payload)
            return True
        except Exception:
            self._request_end("satellite_disconnected")
            return False

    # ------------------------------------------------------------------- STT

    async def _pump_stt(self) -> None:
        try:
            async for event in self._stt.events():
                event_type = getattr(event, "type", None)
                if event_type == "turn.start":
                    await self._on_turn_start()
                elif event_type == "transcription.text.delta":
                    self._transcript += getattr(event, "text", "") or ""
                elif event_type == "turn.end":
                    self._on_turn_end()
                elif event_type == "transcription.flush_done":
                    self._flush_event.set()
                elif event_type == "error":
                    log.error(
                        "session %s: STT error: %s", self.session_id, _error_text(event)
                    )
                    self._request_end("stt_error")
                    return
                # session.created/updated, transcription.done, turn.eager_end,
                # turn.resume: no action needed.
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._done.is_set():
                log.error("session %s: STT stream failed: %s", self.session_id, exc)
                self._request_end("stt_error")

    async def _on_turn_start(self) -> None:
        self._turn_seq += 1
        self._cancel_follow_up()
        if self._pending is not None:
            # Previous turn still waiting for its flush: release it early.
            self._flush_event.set()
        busy = (
            (self._turn_task is not None and not self._turn_task.done())
            or self._speaking
            or self._tts_generation_active
        )
        self._transcript = ""
        if busy and self._settings.barge_in:
            self._spawn(self._barge_in())
        elif busy:
            log.info("session %s: turn.start while busy, barge_in disabled", self.session_id)
        await self._set_phase(protocol.PHASE_LISTENING)

    def _on_turn_end(self) -> None:
        snapshot = self._transcript.strip()
        self._transcript = ""
        if not snapshot:
            return
        if self._pending is not None:
            self._flush_event.set()  # release previous waiter
        self._pending = snapshot
        seq = self._turn_seq
        self._spawn(self._process_turn(seq))

    async def _process_turn(self, seq: int) -> None:
        """Collect late deltas (bounded), then start the agent turn."""
        self._flush_event.clear()
        try:
            await self._stt.flush_now()
        except Exception:
            pass
        try:
            await asyncio.wait_for(
                self._flush_event.wait(),
                timeout=self._settings.turn_flush_timeout_ms / 1000.0,
            )
        except asyncio.TimeoutError:
            pass

        snapshot = self._pending or ""
        self._pending = None
        if self._turn_seq == seq:
            # No new turn started meanwhile: late deltas belong to this turn.
            late = self._transcript.strip()
            self._transcript = ""
            if late:
                snapshot = f"{snapshot} {late}".strip()
        if not snapshot:
            return

        if self._turn_task is not None and not self._turn_task.done():
            self._turn_task.cancel()
        self._turns += 1
        self._turn_end_time = time.monotonic()
        log.info("session %s: turn %d transcript: %r", self.session_id, self._turns, snapshot)
        self._turn_task = self._spawn(self._run_turn(snapshot))

    # ------------------------------------------------------------ agent+TTS

    async def _run_turn(self, transcript: str) -> None:
        await self._set_phase(protocol.PHASE_THINKING)
        try:
            if self._tts is None:
                # Reconnect after a barge-in closed the previous TTS socket.
                self._tts = await connect_tts(self._client, self._settings)
                self._tts_pump = self._spawn(self._pump_tts(self._tts))
            self._interrupted = False
            first_text = True
            async for text in self.conversation.stream_turn(transcript):
                if first_text:
                    first_text = False
                    self._tts_generation_active = True
                await self._tts.send_text(text)
            if self._tts_generation_active:
                await self._tts.flush()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("session %s: agent turn failed: %s", self.session_id, exc)
            self._request_end("agent_error")

    async def _pump_tts(self, conn: Any) -> None:
        """TTS -> satellite: forward every audio chunk immediately."""
        try:
            async for event in conn.events():
                event_type = getattr(event, "type", None)
                if event_type == "speech.audio.delta":
                    if self._interrupted:
                        continue  # stale audio of an interrupted generation
                    chunk = audio_bytes(event)
                    if not chunk:
                        continue
                    if not self._speaking:
                        self._speaking = True
                        await self._set_phase(protocol.PHASE_SPEAKING)
                        now = time.monotonic()
                        if not self._first_audio_sent:
                            self._first_audio_sent = True
                            self._first_audio_ms = (now - self._t0) * 1000
                            log.info(
                                "metric wake_to_first_audio_ms=%.0f session=%s",
                                self._first_audio_ms,
                                self.session_id,
                            )
                        if self._turn_end_time is not None:
                            log.info(
                                "metric turn_end_to_first_audio_ms=%.0f session=%s",
                                (now - self._turn_end_time) * 1000,
                                self.session_id,
                            )
                            self._turn_end_time = None
                    if not await self._send_bytes(chunk):
                        return
                elif event_type == "speech.audio.done":
                    self._speaking = False
                    self._tts_generation_active = False
                    was_interrupted = self._interrupted
                    self._interrupted = False
                    if not was_interrupted and not self._done.is_set():
                        await self._set_phase(protocol.PHASE_LISTENING)
                        self._arm_follow_up()
                elif event_type == "error":
                    log.error(
                        "session %s: TTS error: %s", self.session_id, _error_text(event)
                    )
                    self._request_end("tts_error")
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._done.is_set():
                log.error("session %s: TTS stream failed: %s", self.session_id, exc)
                self._request_end("tts_error")

    async def _barge_in(self) -> None:
        log.info("session %s: barge-in, interrupting assistant", self.session_id)
        self._interrupted = True
        if self._turn_task is not None:
            self._turn_task.cancel()
            self._turn_task = None
        await self._close_tts()
        self._speaking = False
        self._tts_generation_active = False
        await self._send_text(protocol.barge_in())
        await self._set_phase(protocol.PHASE_LISTENING)

    async def _close_tts(self) -> None:
        pump = self._tts_pump
        self._tts_pump = None
        if pump is not None:
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)
        conn = self._tts
        self._tts = None
        if conn is not None:
            try:
                await conn.close()
            except Exception:
                pass

    # -------------------------------------------------------------- watchdogs

    def _arm_follow_up(self) -> None:
        self._cancel_follow_up()
        self._follow_up_task = self._spawn(self._follow_up_timer())

    def _cancel_follow_up(self) -> None:
        if self._follow_up_task is not None:
            self._follow_up_task.cancel()
            self._follow_up_task = None

    async def _follow_up_timer(self) -> None:
        try:
            timeout_ms = (
                self._follow_up_override_ms
                if self._follow_up_override_ms is not None
                else self._settings.follow_up_timeout_ms
            )
            await asyncio.sleep(timeout_ms / 1000.0)
            log.info("session %s: follow-up window expired", self.session_id)
            self._request_end("follow_up_timeout")
        except asyncio.CancelledError:
            pass

    async def _max_duration_timer(self) -> None:
        try:
            await asyncio.sleep(self._settings.max_session_duration_ms / 1000.0)
            log.info("session %s: max duration reached", self.session_id)
            self._request_end("max_duration")
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------ misc

    def _request_end(self, reason: str) -> None:
        if self._done.is_set():
            return
        log.info("session %s: ending (%s)", self.session_id, reason)
        self._end_reason = reason
        self._done.set()

    def _spawn(self, coro: Coroutine) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._spawned.add(task)
        task.add_done_callback(self._spawned.discard)
        return task

    async def _set_phase(self, phase: str) -> None:
        if phase == self._phase:
            return
        self._phase = phase
        await self._send_text(protocol.phase(phase))
