"""In-process smoke test: starts the real FastAPI app on localhost, exercises
health + WebSocket session guard with a dummy Mistral key (startup agent
verification fails cleanly against a dead API URL), then shuts down. No
background processes, no external calls.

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
# Hermetic: point the Mistral client at a dead local port so the startup
# agent verification fails fast with "connection refused" (no external
# network needed). The app must keep running with agent_reachable=false.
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
    if health.get("agent_reachable") is not False:
        failures.append(f"expected agent_reachable=false: {health}")

    # Auth enabled: no token -> rejected.
    try:
        async with websockets.connect(f"{base}/api/ws"):
            failures.append("auth: connection without token was accepted")
    except Exception as exc:
        print("auth rejected as expected:", type(exc).__name__)

    async def read_messages(ws):
        messages = []
        try:
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=5)
                messages.append(
                    ("bytes", len(raw)) if isinstance(raw, bytes) else json.loads(raw)
                )
        except websockets.exceptions.ConnectionClosed:
            pass
        return messages

    def check_agent_unreachable(messages, label):
        dicts = [m for m in messages if isinstance(m, dict)]
        types = [m["type"] for m in dicts]
        if "error" not in types:
            failures.append(f"{label}: no error message: {types}")
        if "end" not in types:
            failures.append(f"{label}: no end message: {types}")
        else:
            end = next(m for m in dicts if m["type"] == "end")
            print(label, "end reason:", end["reason"])
            if end["reason"] != "agent_unreachable":
                failures.append(f"{label}: unexpected end reason: {end['reason']}")

    async with websockets.connect(
        f"{base}/api/ws",
        additional_headers={"Authorization": "Bearer smoke-token"},
    ) as ws:
        messages = await read_messages(ws)
    print("header session messages:", messages)
    check_agent_unreachable(messages, "header")

    async with websockets.connect(f"{base}/api/ws?token=smoke-token") as ws:
        legacy_messages = await read_messages(ws)
    check_agent_unreachable(legacy_messages, "legacy query")

    try:
        async with websockets.connect(
            f"{base}/api/ws?token=smoke-token",
            additional_headers={"Authorization": "Bearer wrong-token"},
        ):
            failures.append("auth: invalid header was accepted with a valid legacy query")
    except Exception as exc:
        print("invalid header rejected as expected:", type(exc).__name__)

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
