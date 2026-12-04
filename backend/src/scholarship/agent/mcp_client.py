"""Scoped subprocess transport; no credentials in process arguments or logs."""

import sys
import json
from contextlib import asynccontextmanager
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


@asynccontextmanager
async def connect(owner, root, node):
    from dev import application_env

    trusted = application_env("mcp")
    # Tools need only scoped data access, never cloud or authentication secrets.
    allowed = {
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "POSTGRES_DB",
        "RUNTIME_PASSWORD",
        "SCHOLAR_DATA_DIR",
        "QDRANT_URL",
        "QDRANT_API_KEY",
        "QDRANT_HOST",
        "QDRANT_PORT",
        "REDIS_HOST",
        "REDIS_PORT",
        "SCHOLAR_ENV_ONLY",
        "PATH",
        "HOME",
        "USER",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "PYTHONUNBUFFERED",
    }
    env = {k: v for k, v in trusted.items() if k in allowed}
    env.update(SCHOLAR_AGENT_OWNER=str(owner), SCHOLAR_AGENT_ROOT=str(root), SCHOLAR_AGENT_NODE=str(node))
    params = StdioServerParameters(command=sys.executable, args=["-m", "scholarship.agent.mcp_server"], env=env)
    async with stdio_client(params) as streams:
        async with ClientSession(*streams) as session:
            await session.initialize()
            yield session


async def call(session, name, args):
    result = await session.call_tool(name, args, read_timeout_seconds=60)
    if result.is_error:
        from .harness import Pause

        raise Pause("tool_execution_rejected")
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    return json.loads("".join(x.text for x in result.content if getattr(x, "type", None) == "text"))
