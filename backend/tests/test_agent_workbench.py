"""Critical runtime contracts only; no inference, upload or scientific score claims."""

import json
import httpx
import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import ValidationError
from scholarship.agent import store, runtime
from scholarship.agent.contracts import ResearchOutput, TaskGraph
from scholarship.agent.registry import recipe
from scholarship.agent.schema import executions
from scholarship.agent.harness import Harness, Pause
from scholarship.domains.offline_workflow import demo_versions, DEMO_DOCS
from scholarship.domains.deep_parse import fixture_bundle, import_synthetic
from scholarship.infrastructure.database import tenant_transaction


@pytest.fixture
def research_scope(accounts, monkeypatch):
    actor = accounts["researcher"]
    owner = actor["user"]["id"]
    project = actor["project"]["id"]
    monkeypatch.setattr(store, "require_local", lambda *a: None)
    versions = demo_versions(owner, project)
    for vid, (_, pages) in zip(versions, DEMO_DOCS, strict=True):
        import_synthetic(owner, vid, fixture_bundle(pages), set(range(1, len(pages) + 1)))
    return owner, project, versions


class FakeGateway:
    """Explicit test double, no HTTP transport and no model-semantic acceptance."""

    simulated = True

    def __init__(self, owner, run, selection):
        self.selection = selection

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def invoke(self, intent, role, operation, arguments):
        data = json.loads(arguments["messages"][1]["content"])
        if "template" in data:
            body = data["template"]
        else:
            ev = data["evidence"]
            body = {
                "title": "Synthetic contract artifact",
                "summary": "Synthetic test only, not a research result.",
                "claims": [
                    {"label": "fixture", "text": ev[0]["text"], "evidence_ids": [ev[0]["id"]], "status": "source"}
                ]
                if ev
                else [],
                "verdict": "supported",
                "unresolved": [],
                "risks": [],
                "issues": [],
            }
        return {
            "value": {"content": json.dumps(body), "tool_calls": []},
            "usage": {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20},
        }


def test_durable_dag_mcp_feedback_and_isolation(research_scope, accounts, monkeypatch):
    owner, project, versions = research_scope
    a = store.submit(owner, project, "agent-journey", "概括该方法", versions[:1])
    assert store.submit(owner, project, "agent-journey", "概括该方法", versions[:1])["id"] == a["id"]
    with pytest.raises(HTTPException):
        store.submit(owner, project, "agent-journey", "different", versions[:1])
    from scholarship.workers.offline import execute_offline

    original = runtime.advance
    monkeypatch.setattr(runtime, "advance", lambda owner, project, run: original(owner, project, run, FakeGateway))
    # Real checkpoint + official MCP stdio round trip + worker yield, 4 ticks.
    for _ in range(6):
        execute_offline.run(str(owner), str(project), str(a["id"]))
        if store.detail(owner, a["id"])["state"] == "succeeded":
            break
    state = store.detail(owner, a["id"])
    assert state["state"] == "succeeded", state["error"]
    assert state["status"] == "succeeded"
    assert len(state["artifacts"]) == 2
    assert all(d["sources"] for d in state["artifacts"])
    assert all(c["status"] == "succeeded" for c in state["calls"])
    before = (state["model_used"], state["tool_used"])
    execute_offline.run(str(owner), str(project), str(a["id"]))
    assert (store.detail(owner, a["id"])["model_used"], store.detail(owner, a["id"])["tool_used"]) == before
    other = next(v["user"]["id"] for v in accounts.values() if v["user"]["id"] != owner)
    with tenant_transaction(other) as c:
        assert not c.scalar(sa.select(executions.c.id).where(executions.c.id == a["id"]))
    b = store.feedback(owner, a["id"], "agent-feedback", "Use an 8GB GPU", {"memory_gb": 8})
    execute_offline.run(str(owner), str(project), str(b["id"]))
    revised = store.detail(owner, b["id"])
    assert revised["constraints"]["feedback"] == "Use an 8GB GPU"
    assert next(n for n in revised["nodes"] if n["key"] == "answer")["status"] == "succeeded"
    assert len(revised["artifacts"]) == 1  # Research evidence reused; review will rerun.
    assert revised["model_used"] == 0


def test_root_budget_unknown_and_exact_span(research_scope):
    owner, project, versions = research_scope
    run = store.submit(owner, project, "agent-budget", "方法", versions[:1])
    h = Harness(owner, run["id"])
    cid, _ = h.reserve("tool-once", "tool", "list_sources", {})
    h.settle(cid, {"safe": True})
    assert h.reserve("tool-once", "tool", "list_sources", {})[1] == {"safe": True}
    with tenant_transaction(owner) as c:
        root = dict(c.execute(sa.select(executions).where(executions.c.id == run["id"])).mappings().one())
        c.execute(
            executions.update().where(executions.c.id == run["id"]).values(policy={**root["policy"], "tool_limit": 1})
        )
    with pytest.raises(Pause, match="budget_exhausted"):
        h.reserve("second-tool", "tool", "read_sections", {})
    h.reserve("unknown-model", "model", "chat:decide", {})
    with pytest.raises(Pause, match="needs_reconciliation"):
        h.reserve("unknown-model", "model", "chat:decide", {})
    with pytest.raises(ValueError):
        runtime.validate_output(
            owner,
            root,
            {
                "title": "bad",
                "summary": "bad",
                "claims": [{"label": "x", "text": "invented", "evidence_ids": ["missing"], "status": "source"}],
            },
            {},
        )


def test_plan_and_architecture_contracts():
    plan = recipe("综述、融合、研究方向、实验、复现、架构", ["a"] * 20)
    assert len(plan.nodes) <= 40
    bad = plan.model_dump()
    bad["nodes"][0]["dependencies"] = ["review"]
    with pytest.raises(ValidationError):
        TaskGraph.model_validate(bad)
    from scholarship.agent.render import diagram

    body = ResearchOutput(
        title="IR",
        summary="Hypothesis",
        nodes=[{"id": "A", "label": "<script>alert(1)</script>", "origin": "hypothesis"}],
    ).model_dump()
    svg, _ = diagram(body)
    assert b"<script>" not in svg
    assert diagram(body, "png")[0].startswith(b"\x89PNG")
    body["edges"] = [{"source": "A", "target": "missing", "label": "bad", "status": "hypothesis"}]
    with pytest.raises(ValidationError):
        ResearchOutput.model_validate(body)


def test_native_tool_wire_preserves_legacy_contract():
    from scholarship.models.configuration import load_selection
    from scholarship.models.adapters import ProviderClient

    selection = load_selection("local")
    spec = selection.roles["chat"]

    def wire(request):
        body = json.loads(request.content)
        assert body["tools"][0]["function"]["name"] == "read_sections"
        return httpx.Response(
            200,
            json={
                "model": spec.model,
                "done": True,
                "done_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"function": {"name": "read_sections", "arguments": {"query": "method"}}}],
                },
                "prompt_eval_count": 10,
                "eval_count": 10,
            },
        )

    client = ProviderClient(spec, "chat", transport=httpx.MockTransport(wire))
    try:
        decision = client.decide(
            [{"role": "user", "content": "method"}],
            [{"name": "read_sections", "description": "Read scoped source", "parameters": {"type": "object"}}],
        )
        assert decision.value["tool_calls"][0]["arguments"] == {"query": "method"}
    finally:
        client.close()
