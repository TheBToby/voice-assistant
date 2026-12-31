"""One VoiceSession per satellite WebSocket connection (= one wake-word event).

Pipeline (no own STT/TTS/VAD/turn/bot logic — everything comes from the
Mistral Voice Agents session):

  satellite WS (PCM16LE mono, uplink rate)
    -> SatelliteAudioInterface (resample to 48 kHz)
    -> Mistral Voice Agents session (client.audio.sessions.init with the saved
       Studio agent: STT, turn detection, LLM, TTS, tools/MCP all run
       server-side at Mistral)
    -> SatelliteAudioInterface (resample to downlink rate)
    -> satellite WS (PCM chunks forwarded immediately = streaming playback)

Barge-in: optional and disabled by default. When enabled, the session's turn
configuration (turn.allow_interruptions, inherited from the saved agent) and
user transcripts while speaking interrupt playback; the bridge tells the
satellite to stop playback and drops outgoing chunks until the agent speaks
again. When disabled, interruptions are forced off and transcripts cannot
flush or truncate the reply. No own VAD/interrupt handling.

Lifecycle: init() -> register handlers -> connect() -> wait()/done -> close()
in finally. The session ends on follow-up timeout (paused during active tool
calls), max duration, satellite bye/disconnect, agent-side session end or a
fatal agent error; every path
closes the Voice Agents session (it disappears from the Studio session
overview) and all tasks.
"""

import asyncio
import logging
import time
from collections.abc import Coroutine
from typing import Any

from fastapi import WebSocket
from mistralai.client import Mistral

from . import protocol
from .config import Settings
from .voice_agent import SatelliteAudioInterface

log = logging.getLogger("bridge.session")

ERROR_END_REASONS = {
    "agent_error",
    "mistral_connect_failed",
}

# Agent states (VoiceAgentStateChangedEvent.state) mapped to satellite phases.
_STATE_PHASES = {
    "listening": protocol.PHASE_LISTENING,
    "thinking": protocol.PHASE_THINKING,
    "speaking": protocol.PHASE_SPEAKING,
    # "idle": conversation still open, microphone hot -> keep listening phase.
    "idle": protocol.PHASE_LISTENING,
}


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

        self._done = asyncio.Event()
        self._end_reason = ""
        self._phase = ""

        self._audio: SatelliteAudioInterface | None = None
        self._agent_session: Any = None

        self._tasks: list[asyncio.Task] = []
        self._spawned: set[asyncio.Task] = set()
        self._follow_up_task: asyncio.Task | None = None

        self._speaking = False
        self._interrupted = False
        self._active_tool_calls: set[str] = set()
        self._agent_state = "listening"

        self._t0 = 0.0
        self._turn_end_time: float | None = None
        self._first_audio_sent = False
        self._first_audio_ms = 0.0
        # Per-session override sent by the satellite in its "hello" message.
        self._follow_up_override_ms: int | None = None

    # ------------------------------------------------------------------ run

    async def run(self) -> None:
        self._t0 = time.monotonic()
        log.info("session %s started (wake word)", self.session_id)
        await self._send_text(
            protocol.session_start(
                self._settings.satellite_downlink_sample_rate,
                self._settings.satellite_sample_rate,
            )
        )

        self._audio = SatelliteAudioInterface(
            uplink_rate=self._settings.satellite_sample_rate,
            downlink_rate=self._settings.satellite_downlink_sample_rate,
            on_output=self._on_agent_audio,
        )

        init_kwargs: dict[str, Any] = {
            "agent_id": self._settings.mistral_agent_id,
            "audio_interface": self._audio,
        }
        if self._settings.agent_version is not None:
            init_kwargs["agent_version"] = self._settings.agent_version
        if self._settings.mistral_voice_id:
            init_kwargs["tts"] = {"voice_id": self._settings.mistral_voice_id}
        if not self._settings.barge_in:
            init_kwargs["turn"] = {"allow_interruptions": False}

        try:
            self._agent_session = await self._client.audio.sessions.init(
                **init_kwargs
            )
            self._register_handlers(self._agent_session)
            await self._agent_session.connect()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error(
                "session %s: voice agent session start failed: %s",
                self.session_id,
                exc,
            )
            await self._set_phase(protocol.PHASE_ERROR)
            await self._send_text(protocol.error(f"voice agent start failed: {exc}"))
            self._request_end("mistral_connect_failed")
            await self._finish()
            return

        log.info(
            "session %s: voice agent session %s connected",
            self.session_id,
            getattr(self._agent_session, "id", "?"),
        )
        await self._set_phase(protocol.PHASE_LISTENING)

        self._tasks = [
            asyncio.create_task(self._pump_satellite()),
            asyncio.create_task(self._max_duration_timer()),
            asyncio.create_task(self._wait_agent_session(self._agent_session)),
        ]

        await self._done.wait()
        await self._finish()

    def _register_handlers(self, session: Any) -> None:
        session.on("connected", self._on_connected)
        session.on("disconnected", self._on_disconnected)
        session.on("error", self._on_error)
        session.on("agent_state_changed", self._on_state_changed)
        session.on("transcript", self._on_transcript)
        session.on("tool_call_started", self._on_tool_call_started)
        session.on("tool_call_ended", self._on_tool_call_ended)

    async def _finish(self) -> None:
        """Cancel everything, close the Voice Agents session, notify satellite."""
        tasks = list(self._tasks) + list(self._spawned)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        try:
            if self._agent_session is not None:
                # Idempotent; also releases a session that never connected.
                # Stops the audio interface and closes the remote session.
                await self._agent_session.close()
        except Exception as exc:
            log.debug("session %s: agent session close failed: %s", self.session_id, exc)
        self._agent_session = None
        self._audio = None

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
            "metric session_end session=%s reason=%s duration_ms=%.0f "
            "wake_to_first_audio_ms=%s",
            self.session_id,
            reason,
            duration_ms,
            first_audio,
        )

    # ------------------------------------------------------------- satellite

    async def _pump_satellite(self) -> None:
        """Satellite -> bridge: binary PCM chunks into the audio interface."""
        try:
            while True:
                message = await self._ws.receive()
                if message.get("type") == "websocket.disconnect":
                    log.info(
                        "session %s: satellite websocket disconnected (code=%s reason=%r)",
                        self.session_id,
                        message.get("code"),
                        message.get("reason"),
                    )
                    self._request_end("satellite_disconnected")
                    return
                chunk = message.get("bytes")
                if chunk is not None:
                    if self._audio is not None and not self._done.is_set():
                        self._audio.feed_input(chunk)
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
            log.exception("session %s: satellite receive failed", self.session_id)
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
        except Exception as exc:
            log.warning(
                "session %s: satellite audio send failed: %s", self.session_id, exc
            )
            self._request_end("satellite_disconnected")
            return False

    # --------------------------------------------------------- agent events

    def _on_connected(self, event: Any) -> None:
        log.debug("session %s: agent event connected (%s)", self.session_id, event)

    def _on_disconnected(self, event: Any) -> None:
        # The waiter task maps the actual session end to an end reason.
        log.info(
            "session %s: agent disconnected (reason=%s)",
            self.session_id,
            getattr(event, "reason", None),
        )

    def _on_error(self, event: Any) -> None:
        fatal = getattr(event, "fatal", False)
        message = getattr(event, "message", event)
        code = getattr(event, "code", "?")
        log.log(
            logging.ERROR if fatal else logging.WARNING,
            "session %s: agent error (fatal=%s code=%s): %s",
            self.session_id,
            fatal,
            code,
            message,
        )
        if fatal:
            self._request_end("agent_error")

    def _arm_follow_up_if_idle(self) -> None:
        if (
            not self._active_tool_calls
            and not self._speaking
            and self._agent_state in ("listening", "idle")
            and not self._done.is_set()
        ):
            self._arm_follow_up()

    def _on_tool_call_started(self, event: Any) -> None:
        self._active_tool_calls.add(getattr(event, "id", ""))
        self._cancel_follow_up()
        log.info(
            "session %s: tool %s started (%d active)",
            self.session_id,
            getattr(event, "name", "?"),
            len(self._active_tool_calls),
        )

    def _on_tool_call_ended(self, event: Any) -> None:
        self._active_tool_calls.discard(getattr(event, "id", ""))
        log.info(
            "session %s: tool %s ended (%d active, status=%s)",
            self.session_id,
            getattr(event, "name", "?"),
            len(self._active_tool_calls),
            getattr(event, "status", "?"),
        )
        self._arm_follow_up_if_idle()

    async def _on_state_changed(self, event: Any) -> None:
        new = getattr(event, "state", None)
        old = getattr(event, "old_state", None)
        if new is not None:
            self._agent_state = new
        log.debug(
            "session %s: agent state %s -> %s", self.session_id, old, new
        )
        if new == "speaking":
            self._speaking = True
            self._interrupted = False
            self._cancel_follow_up()
        elif old == "speaking":
            # Assistant stopped speaking (normal end or interrupt).
            self._speaking = False
            if not self._interrupted and new in ("listening", "idle"):
                self._arm_follow_up_if_idle()
        if new == "thinking":
            # Proxy for turn end: user finished speaking, agent starts working.
            self._turn_end_time = time.monotonic()
            self._cancel_follow_up()
        phase = _STATE_PHASES.get(new)
        if phase is not None and not self._done.is_set():
            await self._set_phase(phase)

    async def _on_transcript(self, event: Any) -> None:
        role = getattr(event, "role", "?")
        content = getattr(event, "content", "")
        final = getattr(event, "final", False)
        log.debug(
            "session %s: transcript role=%s final=%s: %r",
            self.session_id,
            role,
            final,
            content,
        )
        if role != "user":
            return
        # User speech activity cancels a running follow-up window.
        self._cancel_follow_up()
        if (
            self._settings.barge_in
            and self._speaking
            and not self._interrupted
            and not self._done.is_set()
        ):
            # Barge-in: the session's turn handling stops the agent's reply
            # server-side; here we stop satellite playback and drop the
            # remaining outgoing chunks until the agent speaks again.
            log.info("session %s: barge-in, interrupting assistant", self.session_id)
            self._interrupted = True
            await self._send_text(protocol.barge_in())
            await self._set_phase(protocol.PHASE_LISTENING)

    async def _wait_agent_session(self, session: Any) -> None:
        """End the conversation when the agent-side session terminates."""
        try:
            await session.wait()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._done.is_set():
                log.error(
                    "session %s: voice agent session failed: %s", self.session_id, exc
                )
                self._request_end("agent_error")
            return
        if not self._done.is_set():
            log.info("session %s: agent ended the session", self.session_id)
            self._request_end("agent_ended")

    # ----------------------------------------------------------- agent audio

    async def _on_agent_audio(self, chunk: bytes) -> None:
        """Downlink: forward agent audio only while the agent is speaking."""
        if self._done.is_set() or self._interrupted or not self._speaking:
            return  # silence between turns / stale chunks after a barge-in
        if not self._first_audio_sent:
            self._first_audio_sent = True
            now = time.monotonic()
            self._first_audio_ms = (now - self._t0) * 1000
            log.info(
                "metric wake_to_first_audio_ms=%.0f session=%s",
                self._first_audio_ms,
                self.session_id,
            )
        if self._turn_end_time is not None:
            log.info(
                "metric turn_end_to_first_audio_ms=%.0f session=%s",
                (time.monotonic() - self._turn_end_time) * 1000,
                self.session_id,
            )
            self._turn_end_time = None
        await self._send_bytes(chunk)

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
