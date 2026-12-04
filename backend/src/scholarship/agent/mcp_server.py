"""Official MCP stdio server. Scope comes from the trusted host, never the model."""

import os
from uuid import UUID
from mcp.server.mcpserver import MCPServer
from .tools import execute_tool

server = MCPServer("ScholarShip Research Tools", version="1")


def invoke(name, version_id=None, query="", block_id=None, artifact_id=None, evidence_ids=None):
    return execute_tool(
        UUID(os.environ["SCHOLAR_AGENT_OWNER"]),
        UUID(os.environ["SCHOLAR_AGENT_ROOT"]),
        UUID(os.environ["SCHOLAR_AGENT_NODE"]),
        name,
        {
            "version_id": version_id,
            "query": query,
            "block_id": block_id,
            "artifact_id": artifact_id,
            "evidence_ids": evidence_ids or [],
        },
    )


# Explicit signatures give MCP real argument schemas and named discovery.
@server.tool()
def list_sources():
    return invoke("list_sources")


@server.tool()
def read_sections(version_id: str | None = None, query: str = ""):
    return invoke("read_sections", version_id=version_id, query=query)


@server.tool()
def search_evidence(query: str, version_id: str | None = None):
    return invoke("search_evidence", version_id=version_id, query=query)


@server.tool()
def read_block(block_id: str, version_id: str | None = None):
    return invoke("read_block", version_id=version_id, block_id=block_id)


@server.tool()
def read_artifact(artifact_id: str):
    return invoke("read_artifact", artifact_id=artifact_id)


@server.tool()
def verify_citations(evidence_ids: list[str]):
    return invoke("verify_citations", evidence_ids=evidence_ids)


if __name__ == "__main__":
    server.run(transport="stdio")
