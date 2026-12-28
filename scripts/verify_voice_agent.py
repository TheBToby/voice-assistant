import asyncio
import os
import sys
from mistralai.client import Mistral

async def main() -> None:
    api_key = os.environ.get("MISTRAL_API_KEY")
    agent_id = os.environ.get("MISTRAL_AGENT_ID")
    if not api_key:
        sys.exit("MISTRAL_API_KEY ist nicht gesetzt.")
    if not agent_id:
        sys.exit("MISTRAL_AGENT_ID ist nicht gesetzt.")

    async with Mistral(api_key=api_key) as client:
        agents = await client.audio.agents.list_async()
        data = agents.result.data if agents.result else []
        found = [a for a in data if a.id == agent_id]
        if found:
            print(f"OK: Agent sichtbar -> {found[0].id} | {found[0].name}")
        else:
            print(f"FEHLER: Agent {agent_id} nicht im Workspace sichtbar.")
            print("Sichtbare Voice Agents:")
            for a in data:
                print(f"  {a.id} | {a.name}")
            if not data:
                print("  (keine)")
            sys.exit(1)

asyncio.run(main())
