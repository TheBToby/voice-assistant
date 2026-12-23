"""Agent access via the (beta) Conversations API.

One conversation per satellite session: the first turn starts it with
`start_stream_async(agent_id=...)`, follow-up turns continue it with
`append_stream_async(conversation_id=...)`. The API keeps the history
server-side and runs the agent's tools (including MCP connectors) server-side,
so the bridge never implements MCP itself.

Streaming events (SDK models, discriminated by `data.type`):
  conversation.response.started  -> carries the (new) conversation_id
  message.output.delta           -> answer text delta (str or content chunks)
  tool.execution.* / function.call.delta -> server-side tool activity (logged)
  conversation.response.done     -> stream finished
  conversation.response.error    -> failure
"""

import logging
from collections.abc import AsyncIterator
from typing import Any

from mistralai.client import Mistral

from .config import Settings

log = logging.getLogger("bridge.agent")


def _extract_text(content: Any) -> str:
    """Normalize message.output.delta content (plain string or chunk list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for chunk in content:
            # TextChunk carries .text; thinking chunks are skipped.
            text = getattr(chunk, "text", None)
            chunk_type = getattr(chunk, "type", None)
            if text and (chunk_type in (None, "text")):
                parts.append(text)
        return "".join(parts)
    return ""


def _error_text(data: Any) -> str:
    for attr in ("error", "message"):
        value = getattr(data, attr, None)
        if isinstance(value, str):
            return value
        if value is not None:
            inner = getattr(value, "message", None)
            if isinstance(inner, str):
                return inner
    return str(data)


class AgentConversation:
    """Streaming conversation with the configured Mistral agent."""

    def __init__(self, client: Mistral, settings: Settings) -> None:
        self._client = client
        self._settings = settings
        self.conversation_id: str | None = None

    async def stream_turn(self, transcript: str) -> AsyncIterator[str]:
        """Yield answer text deltas for one user turn.

        Raises on API errors; CancelledError propagates (barge-in).
        """
        inputs = [{"role": "user", "content": transcript}]
        if self.conversation_id is None:
            stream = await self._client.beta.conversations.start_stream_async(
                agent_id=self._settings.mistral_agent_id,
                inputs=inputs,
            )
        else:
            stream = await self._client.beta.conversations.append_stream_async(
                conversation_id=self.conversation_id,
                inputs=inputs,
            )

        # `async with` ensures the HTTP response is closed even when the turn
        # is cancelled mid-stream (barge-in).
        async with stream:
            async for event in stream:
                data = event.data
                event_type = getattr(data, "type", None)
                if event_type == "conversation.response.started":
                    # A new conversation id is issued at every append.
                    new_id = getattr(data, "conversation_id", None)
                    if new_id:
                        self.conversation_id = new_id
                elif event_type == "message.output.delta":
                    text = _extract_text(getattr(data, "content", None))
                    if text:
                        yield text
                elif event_type in (
                    "tool.execution.started",
                    "tool.execution.delta",
                    "tool.execution.done",
                    "function.call.delta",
                    "agent.handoff.started",
                    "agent.handoff.done",
                ):
                    log.debug("agent event: %s", event_type)
                elif event_type == "conversation.response.done":
                    return
                elif event_type == "conversation.response.error":
                    raise RuntimeError(f"agent stream error: {_error_text(data)}")
