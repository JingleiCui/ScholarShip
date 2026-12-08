"""Tests for LangGraph `Send` multi-paper Map-Reduce sub-agents and stage latency observability."""

import json
import time
from uuid import UUID

import pytest
import sqlalchemy as sa

from scholarship.agent import runtime, store
from scholarship.agent.map_reduce import submit_and_execute_map_reduce
from scholarship.domains.deep_parse import fixture_bundle, import_synthetic
from scholarship.domains.observability import STAGE_KEYS, extract_ttft_ms, record_run_telemetry
from scholarship.domains.offline_workflow import DEMO_DOCS, demo_versions
from scholarship.infrastructure.database import tenant_transaction
from scholarship.infrastructure.schema import tables as T
from scholarship.workers.offline import execute_offline


@pytest.fixture
def two_paper_scope(database, accounts, monkeypatch):
    from uuid import uuid4

    actor = accounts["researcher"]
    owner = actor["user"]["id"]
    with database.begin() as conn:
        project = conn.scalar(
            T["projects"]
            .insert()
            .values(owner_id=owner, name="mr-obs-test-" + uuid4().hex[:8], description="", preferences={})
            .returning(T["projects"].c.id)
        )
    monkeypatch.setattr(store, "require_local", lambda *a: None)
    versions = demo_versions(owner, project)
    for vid, (_, pages) in zip(versions, DEMO_DOCS, strict=True):
        import_synthetic(owner, vid, fixture_bundle(pages), set(range(1, len(pages) + 1)))
    return owner, project, versions


class MapReduceFakeGateway:
    simulated = True

    def __init__(self, owner, project, run, selection):
        self.selection = selection
        self.call_timings = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def invoke(self, intent, role, operation, arguments):
        time.sleep(0.01)
        user_payload = json.loads(arguments["messages"][1]["content"])
        self.call_timings.append(
            {"intent": intent, "role": role, "operation": operation, "elapsed_ms": 18.5, "ttft_ms": 7.2}
        )
        if intent.startswith("mr:map:"):
            ev = user_payload["evidence"][0]
            reply = {
                "problem": f"Evaluate {user_payload['paper_title']}",
                "methodology": "Controlled experimental baseline",
                "key_findings": ev["quote"],
                "limitations": "Synthetic corpus scope",
                "key_points": [
                    {
                        "aspect": "finding",
                        "statement": f"{user_payload['paper_title']} finding",
                        "evidence_ids": [ev["evidence_id"], "b:hallucinated:0:5"],
                    }
                ],
            }
        else:
            valid = user_payload["valid_evidence_ids"]
            reply = {
                "executive_summary": "Alpha achieves 91% accuracy whereas Beta achieves 87% accuracy.",
                "comparison_matrix": [
                    {
                        "dimension": "Accuracy & Sample Size",
                        "contrast": "Alpha (91%, 120 samples) outperforms Beta (87%, 80 samples).",
                        "evidence_ids": [*valid, "b:nonexistent:0:9"],
                    }
                ],
                "unresolved_gaps": ["Real-world generalization untested."],
            }
        return {
            "value": json.dumps(reply),
            "elapsed_ms": 18,
            "usage": {"input_tokens": 20, "output_tokens": 30, "total_tokens": 50},
            "simulated": True,
        }


def test_langgraph_send_map_reduce_preserves_bbox_spans_and_observability(
    two_paper_scope, signed_client, accounts
):
    owner, project, versions = two_paper_scope
    res = submit_and_execute_map_reduce(
        owner,
        project,
        "mr-two-papers-1",
        "Compare accuracy and sample size across Alpha and Beta methods.",
        versions,
        max_concurrency=2,
        gateway_factory=MapReduceFakeGateway,
    )
    assert res["status"] == "succeeded" and not res["replayed"]
    out = res["result"]
    assert out["orchestration"] == "langgraph_send_asyncio_map_reduce"
    assert out["paper_count"] == 2
    assert len(out["paper_summaries"]) == 2
    # Hallucinated evidence IDs must be stripped while real citations across both papers survive
    cited_versions = {c["version_id"] for c in out["citations"]}
    assert cited_versions == {str(v) for v in versions}

    with tenant_transaction(owner) as conn:
        for cite in out["citations"]:
            assert cite["evidence_id"] != "b:nonexistent:0:9"
            assert isinstance(cite["bbox"], list) and len(cite["bbox"]) == 4
            block_text = conn.scalar(
                sa.select(T["document_blocks"].c.canonical_text).where(
                    T["document_blocks"].c.id == UUID(cite["block_id"])
                )
            )
            assert block_text[cite["start"] : cite["end"]] == cite["quote"]
        tel_events = conn.scalars(
            sa.select(T["run_events"].c.public_payload).where(
                T["run_events"].c.run_id == UUID(res["run_id"]),
                T["run_events"].c.event_type == "telemetry",
            )
        ).all()
        assert len(tel_events) == 1
        assert set(STAGE_KEYS).issubset(tel_events[0]["timings_ms"])
        assert tel_events[0]["timings_ms"]["e2e_ms"] > 0

    # Idempotent replay returns cached result
    replay = submit_and_execute_map_reduce(
        owner,
        project,
        "mr-two-papers-1",
        "Compare accuracy and sample size across Alpha and Beta methods.",
        versions,
        gateway_factory=MapReduceFakeGateway,
    )
    assert replay["replayed"] is True and replay["run_id"] == res["run_id"]

    # Record synthetic parse/embed/qdrant/rerank/ttft timings to verify P50/P95 observability aggregation API
    record_run_telemetry(
        owner,
        UUID(res["run_id"]),
        {
            "parse_ms": 120.5,
            "embed_ms": 24.2,
            "qdrant_ms": 8.4,
            "rerank_ms": 185.0,
            "llm_ttft_ms": 310.0,
            "e2e_ms": 1420.0,
        },
        operation="agent_map_reduce",
    )

    obs_agent = signed_client.get(f"/api/v1/agent/projects/{project}/observability")
    assert obs_agent.status_code == 200
    body = obs_agent.json()
    assert body["project_id"] == str(project)
    assert body["telemetry_runs"] >= 1
    assert body["stages"]["llm_ttft_ms"]["p95_ms"] >= 310.0
    assert body["stages"]["rerank_ms"]["avg_ms"] >= 185.0
    assert body["bottleneck_stage"] == "llm_ttft_ms"
    assert "rrf_k" in body["active_retrieval_policy"]

    obs_research = signed_client.get(f"/api/v1/research/projects/{project}/observability")
    assert obs_research.status_code == 200
    assert obs_research.json()["stages"]["qdrant_ms"]["p50_ms"] >= 8.4

    # Tenant isolation: reviewer project cannot be read by researcher
    reviewer_proj = accounts["reviewer"]["project"]["id"]
    assert signed_client.get(f"/api/v1/agent/projects/{reviewer_proj}/observability").status_code == 404


def test_ollama_ttft_extraction_and_parallel_workbench_map_tick(two_paper_scope, monkeypatch):
    ttft, src = extract_ttft_ms({"prompt_eval_duration": 145_000_000, "eval_duration": 800_000_000}, 960.0)
    assert src == "ollama_prompt_eval_ns" and 145.0 <= ttft <= 165.0

    owner, project, versions = two_paper_scope
    from test_agent_workbench import FakeGateway

    run = store.submit(owner, project, "parallel-dag-2p", "对比两篇论文的方法与实验综述", versions)
    original_advance = runtime.advance
    monkeypatch.setattr(runtime, "advance", lambda o, p, r: original_advance(o, p, r, FakeGateway))

    # Tick 1: initialize DAG (paper_0, paper_1, comparison, report, review)
    execute_offline.run(str(owner), str(project), str(run["id"]))
    # Tick 2: BOTH paper_0 and paper_1 researcher Map nodes must execute in parallel in a SINGLE tick!
    execute_offline.run(str(owner), str(project), str(run["id"]))
    mid_state = store.detail(owner, run["id"])
    node_states = {n["key"]: n["status"] for n in mid_state["nodes"]}
    assert node_states["paper_0"] == "succeeded" and node_states["paper_1"] == "succeeded"
