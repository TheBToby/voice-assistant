"""End-to-end tests of the session pipeline with a fake Voice Agents session.

The production path uses the real SDK (`client.audio.sessions.init`); these
tests replace the network-facing pieces (agent session, satellite WS) with
scriptable fakes and verify the bridge logic: audio resampling into/out of
the SDK's 48 kHz format, phase mapping from agent states, streaming playback
gating, barge-in, follow-up/max-duration timeouts and clean cleanup.
"""

import asyncio
import inspect
import json
import logging
import time
import types
from collections import defaultdict

import pytest

from app.config import Settings
from app.session import VoiceSession
from app.voice_agent import PcmResampler


# --------------------------------------------------------------------- fakes


def ev(**kwargs):
    return types.SimpleNamespace(**kwargs)


class FakeAgentSession:
    """Stands in for mistralai.extra.voice_agents.session.VoiceAgentSession."""

    def __init__(self, audio_interface):
        self._audio_interface = audio_interface
        self._handlers: dict[str, list] = defaultdict(list)
        self.id = "va_session_fake"
        self.connected = False
        self.closed = False
        self.fatal_error: Exception | None = None
        # What the SDK transport would have sent to the agent (48 kHz PCM).
        self.received_audio: list[bytes] = []
        self._input_task: asyncio.Task | None = None

    def on(self, event, handler):
        self._handlers[event].append(handler)
        return lambda: None

    async def emit(self, event, payload):
        for handler in list(self._handlers.get(event, [])):
            result = handler(payload)
            if inspect.isawaitable(result):
                await result

    async def connect(self):
        self.connected = True
        # The real SDK starts the interface, then pumps input -> transport.
        await self._audio_interface.start()
        self._input_task = asyncio.create_task(self._pump_input())
        await self.emit("connected", ev(session_id=self.id))

    async def _pump_input(self):
        try:
            async for chunk in self._audio_interface.input_audio():
                self.received_audio.append(chunk)
        except asyncio.CancelledError:
            raise

    async def wait(self):
        while not self.closed:
            await asyncio.sleep(0.005)
        if self.fatal_error is not None:
            raise self.fatal_error

    async def close(self, reason=None):
        if self.closed:
            return
        self.closed = True
        if self._input_task is not None:
            self._input_task.cancel()
            await asyncio.gather(self._input_task, return_exceptions=True)
        await self._audio_interface.stop()
        await self.emit("disconnected", ev(session_id=self.id, reason=reason))


class FakeSessions:
    def __init__(self):
        self.init_kwargs: dict | None = None
        self.session: FakeAgentSession | None = None
        self.fail_with: Exception | None = None

    async def init(self, **kwargs):
        self.init_kwargs = kwargs
        if self.fail_with is not None:
            raise self.fail_with
        self.session = FakeAgentSession(kwargs["audio_interface"])
        return self.session


class FakeClient:
    def __init__(self):
        self.audio = types.SimpleNamespace(sessions=FakeSessions())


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
    return [json.loads(raw)["type"] for raw in ws.sent_text]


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


def run_session(ws: FakeWS, settings: Settings, client: FakeClient):
    session = VoiceSession(ws=ws, settings=settings, client=client, session_id="test1")
    return asyncio.create_task(session.run()), session


async def start_connected(ws: FakeWS, settings: Settings, client: FakeClient):
    """Run a session until the fake agent session is connected."""
    task, session = run_session(ws, settings, client)
    await wait_until(lambda: client.audio.sessions.session is not None)
    agent = client.audio.sessions.session
    await wait_until(lambda: agent.connected)
    await wait_until(lambda: len(ws.sent_text) >= 2)  # session_start + phase
    return task, session, agent


# --------------------------------------------------------------------- tests


@pytest.mark.asyncio
async def test_full_turn_pipeline_and_follow_up_timeout():
    client = FakeClient()
    settings = make_settings(barge_in=True)
    ws = FakeWS(incoming=[{"bytes": b"\x00\x01" * 320}])  # one 20 ms chunk @16 kHz
    task, session, agent = await start_connected(ws, settings, client)

    assert json.loads(ws.sent_text[0])["type"] == "session_start"
    assert sent_phases(ws) == ["listening"]
    # Session init used the saved agent with the custom audio interface.
    init_kwargs = client.audio.sessions.init_kwargs
    assert init_kwargs["agent_id"] == "ag_test"
    assert "agent_version" not in init_kwargs
    assert "tts" not in init_kwargs
    assert "turn" not in init_kwargs  # barge_in=true -> inherit agent config

    # Uplink: satellite PCM 16 kHz -> SDK 48 kHz (320 samples -> ~957).
    await wait_until(lambda: len(agent.received_audio) >= 1)
    assert abs(len(agent.received_audio[0]) - 957 * 2) <= 2

    # No downlink while the agent is not speaking.
    await session._audio.output_audio(b"\x01\x02" * 960)  # 20 ms @48 kHz
    assert ws.sent_bytes == []

    # Agent turn: thinking -> speaking -> audio flows (48 kHz -> 24 kHz).
    await agent.emit("agent_state_changed", ev(state="thinking", old_state="listening"))
    await agent.emit("agent_state_changed", ev(state="speaking", old_state="thinking"))
    await session._audio.output_audio(b"\x01\x02" * 960)
    await wait_until(lambda: len(ws.sent_bytes) == 1)
    assert len(ws.sent_bytes[0]) == 480 * 2  # 20 ms @24 kHz
    assert sent_phases(ws) == ["listening", "thinking", "speaking"]

    # Agent finished speaking -> follow-up window -> clean end.
    await agent.emit("agent_state_changed", ev(state="listening", old_state="speaking"))
    await asyncio.wait_for(task, timeout=2)
    assert sent_end_reason(ws) == "follow_up_timeout"
    assert agent.closed
    assert sent_phases(ws)[-1] == "idle"


@pytest.mark.asyncio
async def test_tool_calls_pause_follow_up_until_final_response(caplog):
    caplog.set_level(logging.INFO, logger="bridge.session")
    client = FakeClient()
    settings = make_settings(follow_up_timeout_ms=80)
    ws = FakeWS(incoming=[])
    task, session, agent = await start_connected(ws, settings, client)

    await agent.emit("agent_state_changed", ev(state="speaking", old_state="thinking"))
    await agent.emit("agent_state_changed", ev(state="listening", old_state="speaking"))
    await agent.emit(
        "tool_call_started", ev(id="tool-1", name="home_assistant")
    )
    await asyncio.sleep(0.12)
    assert not task.done(), "session ended while the first tool call was active"

    await agent.emit(
        "tool_call_ended",
        ev(id="tool-1", name="home_assistant", status="done"),
    )
    await agent.emit("agent_state_changed", ev(state="speaking", old_state="listening"))
    await agent.emit(
        "tool_call_started", ev(id="tool-2", name="home_assistant")
    )
    await agent.emit("agent_state_changed", ev(state="listening", old_state="speaking"))
    await asyncio.sleep(0.12)
    assert not task.done(), "session ended while the second tool call was active"

    await agent.emit(
        "tool_call_ended",
        ev(id="tool-2", name="home_assistant", status="done"),
    )
    await agent.emit("agent_state_changed", ev(state="speaking", old_state="listening"))
    await agent.emit("agent_state_changed", ev(state="listening", old_state="speaking"))
    await asyncio.wait_for(task, timeout=2)
    assert sent_end_reason(ws) == "follow_up_timeout"
    assert agent.closed
    messages = [record.getMessage() for record in caplog.records]
    assert any("tool home_assistant started (1 active)" in message for message in messages)
    assert any(
        "tool home_assistant ended (0 active, status=done)" in message
        for message in messages
    )


@pytest.mark.asyncio
async def test_barge_in_interrupts_playback():
    client = FakeClient()
    settings = make_settings(follow_up_timeout_ms=5000, barge_in=True)
    ws = FakeWS(incoming=[])
    task, session, agent = await start_connected(ws, settings, client)

    await agent.emit("agent_state_changed", ev(state="thinking", old_state="listening"))
    await agent.emit("agent_state_changed", ev(state="speaking", old_state="thinking"))
    await session._audio.output_audio(b"\x01\x02" * 960)
    await wait_until(lambda: len(ws.sent_bytes) == 1)

    # User speaks over the assistant -> barge-in.
    await agent.emit(
        "transcript", ev(id="u1", role="user", content="stopp", final=False)
    )
    await wait_until(lambda: "barge_in" in sent_types(ws))
    assert sent_phases(ws)[-1] == "listening"

    # Remaining chunks of the interrupted reply are dropped.
    await session._audio.output_audio(b"\x01\x02" * 960)
    await asyncio.sleep(0.05)
    assert len(ws.sent_bytes) == 1

    # The next agent reply is forwarded again.
    await agent.emit("agent_state_changed", ev(state="speaking", old_state="listening"))
    await session._audio.output_audio(b"\x01\x02" * 960)
    await wait_until(lambda: len(ws.sent_bytes) == 2)

    # End via satellite bye.
    ws.feed({"text": json.dumps({"type": "bye"})})
    await asyncio.wait_for(task, timeout=2)
    assert sent_end_reason(ws) == "satellite_bye"
    assert agent.closed


@pytest.mark.asyncio
async def test_barge_in_disabled_preserves_playback():
    client = FakeClient()
    settings = make_settings(follow_up_timeout_ms=5000, barge_in=False)
    ws = FakeWS(incoming=[])
    task, session, agent = await start_connected(ws, settings, client)

    assert client.audio.sessions.init_kwargs["turn"] == {"allow_interruptions": False}
    await agent.emit("agent_state_changed", ev(state="thinking", old_state="listening"))
    await agent.emit("agent_state_changed", ev(state="speaking", old_state="thinking"))
    await session._audio.output_audio(b"\x01\x02" * 960)
    await wait_until(lambda: len(ws.sent_bytes) == 1)

    await agent.emit(
        "transcript", ev(id="u1", role="user", content="background voice", final=False)
    )
    assert "barge_in" not in sent_types(ws)
    assert sent_phases(ws)[-1] == "speaking"

    await session._audio.output_audio(b"\x01\x02" * 960)
    await wait_until(lambda: len(ws.sent_bytes) == 2)

    ws.feed({"text": json.dumps({"type": "bye"})})
    await asyncio.wait_for(task, timeout=2)
    assert sent_end_reason(ws) == "satellite_bye"
    assert agent.closed


@pytest.mark.asyncio
async def test_satellite_disconnect_closes_everything(caplog):
    client = FakeClient()
    settings = make_settings()
    ws = FakeWS(
        incoming=[
            {"type": "websocket.disconnect", "code": 1006, "reason": "test loss"}
        ]
    )
    task, session = run_session(ws, settings, client)
    with caplog.at_level(logging.INFO, logger="bridge.session"):
        await asyncio.wait_for(task, timeout=2)
    assert sent_end_reason(ws) == "satellite_disconnected"
    assert client.audio.sessions.session.closed
    assert "code=1006" in caplog.text
    assert "test loss" in caplog.text


@pytest.mark.asyncio
async def test_max_duration_budget():
    client = FakeClient()
    settings = make_settings(max_session_duration_ms=60, follow_up_timeout_ms=60000)
    ws = FakeWS(incoming=[])
    task, session = run_session(ws, settings, client)
    await asyncio.wait_for(task, timeout=2)
    assert sent_end_reason(ws) == "max_duration"


@pytest.mark.asyncio
async def test_agent_start_failure_ends_cleanly():
    client = FakeClient()
    client.audio.sessions.fail_with = RuntimeError("boom")
    settings = make_settings()
    ws = FakeWS(incoming=[])
    task, session = run_session(ws, settings, client)
    await asyncio.wait_for(task, timeout=2)
    assert sent_end_reason(ws) == "mistral_connect_failed"
    assert "error" in sent_phases(ws)
    assert any(json.loads(raw)["type"] == "error" for raw in ws.sent_text)


@pytest.mark.asyncio
async def test_fatal_agent_error_ends_session():
    client = FakeClient()
    settings = make_settings(follow_up_timeout_ms=60000)
    ws = FakeWS(incoming=[])
    task, session, agent = await start_connected(ws, settings, client)

    await agent.emit(
        "error", ev(message="tool exploded", fatal=True, code="agent_error")
    )
    await asyncio.wait_for(task, timeout=2)
    assert sent_end_reason(ws) == "agent_error"
    assert sent_phases(ws)[-1] == "error"
    assert agent.closed


@pytest.mark.asyncio
async def test_agent_side_session_end():
    client = FakeClient()
    settings = make_settings(follow_up_timeout_ms=60000)
    ws = FakeWS(incoming=[])
    task, session, agent = await start_connected(ws, settings, client)

    # Agent closes the session server-side (e.g. inactivity timeout).
    await agent.close()
    await asyncio.wait_for(task, timeout=2)
    assert sent_end_reason(ws) == "agent_ended"
    assert sent_phases(ws)[-1] == "idle"


@pytest.mark.asyncio
async def test_session_option_overrides():
    client = FakeClient()
    settings = make_settings(
        mistral_voice_id="voice_x",
        mistral_agent_version="3",
        barge_in=False,
    )
    ws = FakeWS(incoming=[])
    task, session, agent = await start_connected(ws, settings, client)
    init_kwargs = client.audio.sessions.init_kwargs
    assert init_kwargs["tts"] == {"voice_id": "voice_x"}
    assert init_kwargs["agent_version"] == 3
    assert init_kwargs["turn"] == {"allow_interruptions": False}
    ws.feed({"text": json.dumps({"type": "bye"})})
    await asyncio.wait_for(task, timeout=2)


# ---------------------------------------------------------------- resampler


def test_resampler_uplink_16k_to_48k():
    resampler = PcmResampler(16000, 48000)
    out = resampler.push(b"\x00\x01" * 320)  # 320 samples @16 kHz
    # ~3x samples; exact count varies by one with float position accumulation.
    assert abs(len(out) - 957 * 2) <= 2
    # Streaming total converges to the 3x ratio.
    total = len(out)
    for _ in range(9):
        total += len(resampler.push(b"\x00\x01" * 320))
    assert abs(total - 3 * 320 * 10 * 2) <= 3 * 2


def test_resampler_downlink_48k_to_24k():
    resampler = PcmResampler(48000, 24000)
    out = resampler.push(b"\x01\x02" * 960)  # 960 samples @48 kHz
    assert len(out) == 480 * 2  # exact 2:1 decimation


def test_resampler_chunked_equals_contiguous():
    data = b"".join(
        int(i % 1000).to_bytes(2, "little", signed=True) for i in range(2000)
    )
    whole = PcmResampler(16000, 48000).push(data)
    chunked = PcmResampler(16000, 48000)
    parts = b""
    for i in range(0, len(data), 640):
        parts += chunked.push(data[i : i + 640])
    # Chunk boundaries may shift the anchor by one sample, not more.
    assert abs(len(whole) - len(parts)) <= 2
