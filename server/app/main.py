"""FastAPI bridge server.

Endpoints:
  GET  /health   - liveness/readiness + active session count (Docker healthcheck)
  WS   /api/ws   - satellite link, one WebSocket connection per conversation
                   (opened by the satellite immediately after wake-word detection)

The Mistral pipeline (STT -> agent -> TTS) lives in session.py; this module
only handles HTTP/WS plumbing, auth and the session registry.
"""

import logging
import secrets
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from mistralai.client import Mistral

from .config import get_settings
from .session import VoiceSession

log = logging.getLogger("bridge")

settings = get_settings()

# Active sessions, for the health endpoint and shutdown cleanup.
active_sessions: set[VoiceSession] = set()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.validate_required()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log.info("bridge starting (agent_id=%s)", settings.mistral_agent_id)
    yield
    # Shutdown: end every active session cleanly (closes Mistral sockets).
    for session in list(active_sessions):
        session._request_end("server_shutdown")
    log.info("bridge stopped")


app = FastAPI(title="Voice Assistant Bridge", lifespan=lifespan)

# One SDK client shared by all sessions (httpx-based, safe for concurrent use).
mistral_client = Mistral(
    api_key=settings.mistral_api_key,
    server_url=settings.mistral_server_url,
)


@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "active_sessions": len(active_sessions),
        "agent_configured": bool(settings.mistral_agent_id),
    }


@app.get("/")
async def root() -> dict:
    return {
        "service": "voice-assistant-bridge",
        "satellite_endpoint": "/api/ws",
        "health": "/health",
    }


@app.websocket("/api/ws")
async def satellite_ws(ws: WebSocket, token: str = "") -> None:
    if settings.satellite_auth_token:
        if not secrets.compare_digest(token, settings.satellite_auth_token):
            await ws.close(code=4401, reason="unauthorized")
            return
    await ws.accept()
    session = VoiceSession(
        ws=ws,
        settings=settings,
        client=mistral_client,
        session_id=uuid.uuid4().hex[:12],
    )
    active_sessions.add(session)
    try:
        await session.run()
    except WebSocketDisconnect:
        pass
    except Exception:
        log.exception("session %s crashed", session.session_id)
    finally:
        active_sessions.discard(session)
        try:
            await ws.close()
        except Exception:
            pass
