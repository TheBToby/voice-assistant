"""End-to-end tests of the session pipeline with fake Mistral connections.

The production path uses the real SDK clients; these tests replace the
network-facing pieces (STT/TTS WebSockets, agent stream, satellite WS) with
scriptable fakes and verify the bridge logic: turn handling, streaming
playback, barge-in, follow-up/max-duration timeouts and clean cleanup.
"""

import asyncio
import base64
import json
import time
import types

import pytest

import app.session as session_module
from app.config import Settings
from app.session import VoiceSession


# --------------------------------------------------------------------- fakes


def ev(type_, **kwargs):
    return types.SimpleNamespace(type=type_, **kwargs)


class FakeSTT:
    def __init__(self):
        self.sent_audio: list[bytes] = []
        self.closed = False
        self.flush_now_calls = 0
        self._queue: asyncio.Queue = asyncio.Queue()

    def push(self, event):
        self._queue.put_nowait(event)

    async def send_audio(self, chunk: bytes):
        self.sent_audio.append(chunk)

    async def flush_now(self):
        self.flush_now_calls += 1
        self.push(ev("transcription.flush_done"))

    async def events(self):
        while True:
            event = await self._queue.get()
            if event is None:
                return
            yield event

    async def close(self):
        self.closed = True
        self._queue.put_nowait(None)


class FakeTTS:
    # Simulated synthesis latency per text delta (seconds). Tests that need
    # the generation to still be active raise this.
    delta_delay: float = 0.0

    def __init__(self):
        self.received_text: list[str] = []
        self.flushes = 0
        self.closed = False
        self._queue: asyncio.Queue = asyncio.Queue()

    async def send_text(self, text: str):
        self.received_text.append(text)
        if self.delta_delay:
            await asyncio.sleep(self.delta_delay)
        # Simulate streaming synthesis: one audio delta per text delta.
        payload = base64.b64encode(b"\x01\x02\x03\x04").decode()
        self._queue.put_nowait(ev("speech.audio.delta", audio_data=payload))

    async def flush(self):
        self.flushes += 1
        self._queue.put_nowait(ev("speech.audio.done"))

    async def events(self):
        while True:
            event = await self._queue.get()
            if event is None:
                return
            yield event

    async def close(self):
        self.closed = True
        self._queue.put_nowait(None)


class FakeConversation:
    """Replaces app.session.AgentConversation."""

    answers: list[list[str]] = []
    instances: list["FakeConversation"] = []

    def __init__(self, client, settings):
        self.turns: list[str] = []
        self.conversation_id: str | None = None
        FakeConversation.instances.append(self)

    async def stream_turn(self, transcript: str):
        self.turns.append(transcript)
        if self.conversation_id is None:
            self.conversation_id = "conv_fake_1"
        answer = FakeConversation.answers.pop(0) if FakeConversation.answers else ["ok"]
        for part in answer:
            yield part


class FakeWS:
    def __init__(self, incoming: list):
        self._incoming: asyncio.Queue = asyncio.Queue()
        for message in incoming:
            self._incoming.put_nowait(message)
        self.sent_text: list[str] = []
        self.sent_bytes: list[bytes] = []
        self.closed = False

    def feed(self, message):
        self._incoming.put_nowait(message)

    async def receive(self):
        message = await self._incoming.get()
        if message is None:
            return {"type": "websocket.disconnect"}
        return message

    async def send_text(self, payload: str):
        self.sent_text.append(payload)

    async def send_bytes(self, payload: bytes):
        self.sent_bytes.append(payload)

    async def close(self, code: int = 1000):
        self.closed = True


# ------------------------------------------------------------------- helpers


def make_settings(**overrides) -> Settings:
    defaults = dict(
        mistral_api_key="test-key",
        mistral_agent_id="ag_test",
        follow_up_timeout_ms=80,
        max_session_duration_ms=10000,
        turn_flush_timeout_ms=50,
        mistral_connect_attempts=1,
        mistral_connect_backoff_base_ms=1,
    )
    defaults.update(overrides)
    return Settings(**defaults)


async def wait_until(predicate, timeout: float = 2.0, interval: float = 0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("condition not met within timeout")


def sent_types(ws: FakeWS) -> list[str]:
    types_ = []
    for raw in ws.sent_text:
        types_.append(json.loads(raw)["type"])
    return types_


def sent_phases(ws: FakeWS) -> list[str]:
    return [
        json.loads(raw)["phase"]
        for raw in ws.sent_text
        if json.loads(raw)["type"] == "phase"
    ]


def sent_end_reason(ws: FakeWS) -> str | None:
    for raw in ws.sent_text:
        msg = json.loads(raw)
        if msg["type"] == "end":
            return msg["reason"]
    return None


@pytest.fixture
def fakes(monkeypatch):
    stt = FakeSTT()
    tts_connections: list[FakeTTS] = []

    async def fake_connect_stt(client, settings):
        return stt

    async def fake_connect_tts(client, settings):
        conn = FakeTTS()
        tts_connections.append(conn)
        return conn

    monkeypatch.setattr(session_module, "connect_stt", fake_connect_stt)
    monkeypatch.setattr(session_module, "connect_tts", fake_connect_tts)
    monkeypatch.setattr(session_module, "AgentConversation", FakeConversation)
    FakeConversation.answers = []
    FakeConversation.instances = []
    FakeTTS.delta_delay = 0.0
    return types.SimpleNamespace(stt=stt, tts_connections=tts_connections)


def run_session(ws: FakeWS, settings: Settings) -> tuple[asyncio.Task, VoiceSession]:
    session = VoiceSession(ws=ws, settings=settings, client=None, session_id="test1")
    return asyncio.create_task(session.run()), session


# --------------------------------------------------------------------- tests


@pytest.mark.asyncio
async def test_full_turn_pipeline_and_follow_up_timeout(fakes):
    settings = make_settings()
    ws = FakeWS(incoming=[{"bytes": b"\x00\x01" * 320}])  # one 20 ms chunk
    task, session = run_session(ws, settings)

    await wait_until(lambda: len(ws.sent_text) >= 1)
    assert json.loads(ws.sent_text[0])["type"] == "session_start"

    # User speaks: turn.start, text deltas, turn.end.
    fakes.stt.push(ev("turn.start", time_s=0.1))
    fakes.stt.push(ev("transcription.text.delta", text="Hallo"))
    fakes.stt.push(ev("transcription.text.delta", text=" Welt"))
    fakes.stt.push(ev("turn.end", time_s=1.0, end_reason="silence"))

    # Agent answer streams into TTS, audio flows to the satellite.
    FakeConversation.answers = [["Hallo", " zurück"]]
    await wait_until(lambda: len(ws.sent_bytes) >= 2)
    assert fakes.stt.sent_audio == [b"\x00\x01" * 320]
    conversation = FakeConversation.instances[0]
    await wait_until(lambda: conversation.turns == ["Hallo Welt"])
    tts = fakes.tts_connections[0]
    await wait_until(lambda: tts.received_text == ["Hallo", " zurück"])
    assert tts.flushes == 1
    assert sent_phases(ws) == ["listening", "thinking", "speaking", "listening"]

    # No new turn within the follow-up window -> clean end.
    await asyncio.wait_for(task, timeout=2)
    assert sent_end_reason(ws) == "follow_up_timeout"
    assert fakes.stt.closed and tts.closed


@pytest.mark.asyncio
async def test_barge_in_interrupts_playback(fakes):
    # Slow synthesis so the first generation is still active when the
    # user interrupts.
    FakeTTS.delta_delay = 0.05
    settings = make_settings(follow_up_timeout_ms=5000)
    ws = FakeWS(incoming=[])
    task, session = run_session(ws, settings)
    await wait_until(lambda: len(ws.sent_text) >= 1)

    # First turn: assistant starts speaking.
    FakeConversation.answers = [["Erste", " Antwort", " mit"]]
    fakes.stt.push(ev("turn.start", time_s=0.1))
    fakes.stt.push(ev("transcription.text.delta", text="erste frage"))
    fakes.stt.push(ev("turn.end", time_s=1.0, end_reason="silence"))
    await wait_until(lambda: len(ws.sent_bytes) >= 1)
    first_tts = fakes.tts_connections[0]
    assert sent_phases(ws)[-1] == "speaking"

    # User speaks over the assistant -> barge-in.
    fakes.stt.push(ev("turn.start", time_s=2.0))
    await wait_until(lambda: "barge_in" in sent_types(ws))
    assert first_tts.closed  # generation cancelled server-side
    assert sent_phases(ws)[-1] == "listening"

    # The new turn is answered on a fresh TTS connection.
    FakeConversation.answers = [["Zweite", " Antwort"]]
    fakes.stt.push(ev("transcription.text.delta", text="zweite frage"))
    fakes.stt.push(ev("turn.end", time_s=3.0, end_reason="silence"))
    await wait_until(lambda: len(fakes.tts_connections) == 2)
    second_tts = fakes.tts_connections[1]
    await wait_until(lambda: second_tts.received_text == ["Zweite", " Antwort"])
    conversation = FakeConversation.instances[0]
    assert conversation.turns == ["erste frage", "zweite frage"]

    # End via satellite bye.
    ws.feed({"text": json.dumps({"type": "bye"})})
    await asyncio.wait_for(task, timeout=2)
    assert sent_end_reason(ws) == "satellite_bye"
    assert second_tts.closed and fakes.stt.closed


@pytest.mark.asyncio
async def test_satellite_disconnect_closes_everything(fakes):
    settings = make_settings()
    ws = FakeWS(incoming=[None])  # immediate disconnect
    task, session = run_session(ws, settings)
    await asyncio.wait_for(task, timeout=2)
    assert sent_end_reason(ws) == "satellite_disconnected"
    assert fakes.stt.closed
    assert all(conn.closed for conn in fakes.tts_connections)


@pytest.mark.asyncio
async def test_max_duration_budget(fakes):
    settings = make_settings(max_session_duration_ms=60, follow_up_timeout_ms=60000)
    ws = FakeWS(incoming=[])
    task, session = run_session(ws, settings)
    await asyncio.wait_for(task, timeout=2)
    assert sent_end_reason(ws) == "max_duration"


@pytest.mark.asyncio
async def test_mistral_connect_failure_ends_cleanly(fakes, monkeypatch):
    async def failing_connect(client, settings):
        raise RuntimeError("boom")

    monkeypatch.setattr(session_module, "connect_stt", failing_connect)
    settings = make_settings()
    ws = FakeWS(incoming=[])
    task, session = run_session(ws, settings)
    await asyncio.wait_for(task, timeout=2)
    assert sent_end_reason(ws) == "mistral_connect_failed"
    assert "error" in sent_phases(ws)
    assert any(
        json.loads(raw)["type"] == "error" for raw in ws.sent_text
    )


@pytest.mark.asyncio
async def test_empty_turn_is_ignored(fakes):
    settings = make_settings(follow_up_timeout_ms=60)
    ws = FakeWS(incoming=[])
    task, session = run_session(ws, settings)
    await wait_until(lambda: len(ws.sent_text) >= 1)

    # Noise trigger: turn without any transcribed text.
    fakes.stt.push(ev("turn.start", time_s=0.1))
    fakes.stt.push(ev("turn.end", time_s=0.5, end_reason="silence"))
    await asyncio.sleep(0.1)
    assert FakeConversation.instances[0].turns == []
    assert fakes.tts_connections[0].received_text == []

    # No speech happened, so no follow-up timer is armed; the satellite
    # ends the session.
    ws.feed({"text": json.dumps({"type": "bye"})})
    await asyncio.wait_for(task, timeout=2)
    assert sent_end_reason(ws) == "satellite_bye"
