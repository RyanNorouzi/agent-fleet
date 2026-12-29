# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp>=1.2,<2"]
# ///
"""Quick end-to-end test of the Hive MCP server over stdio (as OpenCode will use it)."""
import asyncio
import shutil
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

UV = shutil.which("uv") or "uv"
SERVER = str(Path(__file__).with_name("hive-server.py"))


def text(result):
    try:
        return result.content[0].text
    except Exception:
        return str(result)


async def main():
    params = StdioServerParameters(command=UV, args=["run", SERVER])
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = await s.list_tools()
            print("TOOLS:", sorted(t.name for t in tools.tools))
            print("--- queen registers ---")
            print(text(await s.call_tool("register", {"agent": "queen", "role": "coordinator"})))
            print("--- backend posts ---")
            print(text(await s.call_tool("post", {"agent": "backend", "summary": "scaffolded the API routes"})))
            print("--- queen broadcasts ---")
            print(text(await s.call_tool("broadcast", {"agent": "queen", "message": "Backend: add auth. Frontend: build login page."})))
            print("--- backend reads inbox ---")
            print(text(await s.call_tool("inbox", {"agent": "backend"})))
            print("--- backend requests audit ---")
            print(text(await s.call_tool("request_audit", {"agent": "backend", "note": "review my auth code"})))
            print("--- reviewer sees pending audits ---")
            print(text(await s.call_tool("pending_audits", {})))
            print("--- reviewer submits audit ---")
            print(text(await s.call_tool("submit_audit", {"agent": "reviewer", "target": "backend", "findings": "Token expiry not checked on refresh."})))
            print("--- final board ---")
            print(text(await s.call_tool("board", {})))


asyncio.run(main())
