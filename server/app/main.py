"""FastAPI bridge server.

Endpoints:
  GET  /health   - liveness/readiness + agent verification status
                   (Docker healthcheck)
  WS   /api/ws   - satellite link, one WebSocket connection per conversation
                   (opened by the satellite immediately after wake-word detection)

The Mistral Voice Agents session (STT -> agent -> TTS, all server-side at
Mistral) lives in session.py; this module only handles HTTP/WS plumbing,
auth, the startup agent verification and the session registry.
"""

import logging
import secrets
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from mistralai.client import Mistral

from . import protocol
from .config import get_settings
from .log_filters import install_log_filters
from .session import VoiceSession

log = logging.getLogger("bridge")

settings = get_settings()

# Active sessions, for the health endpoint and shutdown cleanup.
active_sessions: set[VoiceSession] = set()

# Result of the startup agent verification (see lifespan). False disables
# new sessions but keeps the container running and the healthcheck alive.
agent_reachable: bool = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    global agent_reachable
    settings.validate_required()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    install_log_filters()
    log.info("bridge starting (agent_id=%s)", settings.mistral_agent_id)
    try:
        agent = await mistral_client.audio.agents.get_async(
            agent_id=settings.mistral_agent_id
        )
        agent_reachable = True
        log.info(
            "agent verification OK: %s | %s (version %s)",
            agent.id,
            agent.name,
            getattr(agent, "version", "?"),
        )
    except Exception as exc:
        agent_reachable = False
        log.error(
            "Agent nicht im Workspace sichtbar — API-Key/Workspace prüfen "
            "(MISTRAL_API_KEY/MISTRAL_AGENT_ID). Sessions sind deaktiviert, "
            "der Server läuft weiter. Fehler: %s",
            exc,
        )
    yield
    # Shutdown: end every active session cleanly (closes agent sessions).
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
        "agent_reachable": agent_reachable,
    }


@app.get("/")
async def root() -> dict:
    return {
        "service": "voice-assistant-bridge",
        "satellite_endpoint": "/api/ws",
        "health": "/health",
    }


def _satellite_token(ws: WebSocket) -> str:
    authorization = ws.headers.get("authorization")
    if authorization is not None:
        scheme, _, token = authorization.partition(" ")
        return token if scheme.lower() == "bearer" else ""
    return ws.query_params.get("token", "")


@app.websocket("/api/ws")
async def satellite_ws(ws: WebSocket) -> None:
    if settings.satellite_auth_token:
        if not secrets.compare_digest(_satellite_token(ws), settings.satellite_auth_token):
            await ws.close(code=4401, reason="unauthorized")
            return
    await ws.accept()
    if not agent_reachable:
        await ws.send_text(
            protocol.error("agent not reachable — check bridge log (API key/agent ID)")
        )
        await ws.send_text(protocol.end("agent_unreachable"))
        await ws.close()
        return
    session = VoiceSession(
        ws=ws,
        settings=settings,
        client=mistral_client,
        session_id=uuid.uuid4().hex[:12],
    )
    active_sessions.add(session)
    try:
        await session.run()
    except WebSocketDisconnect as exc:
        log.info(
            "session %s: satellite websocket closed (code=%s reason=%r)",
            session.session_id,
            exc.code,
            exc.reason,
        )
    except Exception:
        log.exception("session %s crashed", session.session_id)
    finally:
        active_sessions.discard(session)
        try:
            await ws.close()
        except Exception:
            pass
