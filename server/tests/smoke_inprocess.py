"""In-process smoke test: starts the real FastAPI app on localhost, exercises
health + WebSocket session lifecycle with a dummy Mistral key (connect fails
cleanly), then shuts down. No background processes, no external calls except
the (failing) Mistral handshake attempted by the app itself.

Run from server/:  .venv/bin/python tests/smoke_inprocess.py
"""

import asyncio
import json
import os
import sys
import urllib.request

os.environ.setdefault("MISTRAL_API_KEY", "dummy")
os.environ.setdefault("MISTRAL_AGENT_ID", "ag_dummy")
os.environ.setdefault("SATELLITE_AUTH_TOKEN", "smoke-token")
os.environ.setdefault("LOG_LEVEL", "WARNING")
# Hermetic: point the Mistral client at a dead local port so the WebSocket
# connect fails fast with "connection refused" (no external network needed).
os.environ.setdefault("MISTRAL_SERVER_URL", "http://127.0.0.1:9")

PORT = 8437

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import uvicorn
import websockets

from app.main import app


async def fetch_health() -> dict:
    # Blocking urllib must not run on the event loop that serves the app.
    def _get():
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=5) as resp:
            return json.loads(resp.read())

    return await asyncio.to_thread(_get)


async def run_checks() -> list[str]:
    failures: list[str] = []
    base = f"ws://127.0.0.1:{PORT}"

    health = await fetch_health()
    print("health:", health)
    if health["status"] != "ok":
        failures.append(f"health not ok: {health}")

    # Auth enabled: no token -> rejected.
    try:
        async with websockets.connect(f"{base}/api/ws"):
            failures.append("auth: connection without token was accepted")
    except Exception as exc:
        print("auth rejected as expected:", type(exc).__name__)

    # With token: session_start, then clean error end (dummy Mistral key).
    async with websockets.connect(f"{base}/api/ws?token=smoke-token") as ws:
        first = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
        print("first message:", first)
        if first.get("type") != "session_start":
            failures.append(f"expected session_start, got {first}")
        await ws.send(b"\x00\x01" * 320)  # 20 ms PCM16 @ 16 kHz

        messages = []
        try:
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=20)
                messages.append(
                    ("bytes", len(raw)) if isinstance(raw, bytes) else json.loads(raw)
                )
        except websockets.exceptions.ConnectionClosed:
            pass
        print("session messages:", messages)
        dicts = [m for m in messages if isinstance(m, dict)]
        types = [m["type"] for m in dicts]
        if "end" not in types:
            failures.append(f"no end message: {types}")
        else:
            end = next(m for m in dicts if m["type"] == "end")
            print("end reason:", end["reason"])
            if end["reason"] != "mistral_connect_failed":
                failures.append(f"unexpected end reason: {end['reason']}")

    health = await fetch_health()
    print("health after session:", health)
    if health["active_sessions"] != 0:
        failures.append(f"zombie sessions: {health}")

    return failures


async def main() -> int:
    config = uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        failures = await run_checks()
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)

    if failures:
        print("FAILURES:")
        for f in failures:
            print(" -", f)
        return 1
    print("SMOKE TEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
