"""One managed MCP transport, only entered by expressly live operations."""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager

from site_config import require_local_service


@asynccontextmanager
async def session():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    project = require_local_service()
    server = StdioServerParameters(
        command=sys.executable,
        args=["-B", str(project / "scripts/local_release_launcher.py"), "mcp"],
        cwd=str(project),
        env=dict(os.environ),
    )
    async with stdio_client(server) as (rd, wr), ClientSession(rd, wr) as client:
        await asyncio.wait_for(client.initialize(), 60)
        yield client


async def call(client, tool_name, **kwargs):
    result = await client.call_tool(tool_name, kwargs)
    if result.isError:
        raise RuntimeError(result.content[0].text[:220])
    return result.structuredContent or json.loads(result.content[0].text)
