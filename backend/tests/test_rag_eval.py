"""Tests for 24-sample cross-paper RAG evaluation, best_policy hot-reload, and Bad Case collector."""

import json
import time

from evaluation.collect_bad_cases import append_verified_to_benchmark, classify_failure
from evaluation.rag_eval import evaluate, to_markdown_table
from scholarship.domains.retrieval.policy_loader import (
    apply_online_category_arm,
    classify_query_category,
    load_best_policy,
)


def test_rag_eval_24_samples_cross_paper_and_markdown_table():
    report = evaluate()
    assert set(report) == {"bm25_only", "dense_only", "hybrid_rrf", "hybrid_rrf_rerank"}
    for metrics in report.values():
        assert metrics["sample_count"] >= 24
        assert 0.0 <= metrics["recall@1"] <= metrics["recall@3"] <= metrics["recall@5"] <= 1.0
        assert 0.0 <= metrics["context_precision"] <= 1.0
        assert 0.0 <= metrics["citation_precision"] <= 1.0
        assert 0.0 <= metrics["faithfulness"] <= 1.0
        assert 0.0 <= metrics["refusal_acc"] <= 1.0
        assert metrics["p95_latency_ms"] >= 0.0
    assert report["hybrid_rrf_rerank"]["recall@3"] >= 0.85
    assert report["hybrid_rrf_rerank"]["cross_paper_recall@5"] >= 0.85
    md = to_markdown_table(report)
    assert "| `hybrid_rrf_rerank` |" in md


def test_best_policy_hot_reload_and_category_arm_routing(tmp_path):
    pol_path = tmp_path / "best_policy.json"
    pol_path.write_text(
        json.dumps(
            {
                "rrf_k": 35,
                "dense_weight": 1.2,
                "bm25_weight": 0.9,
                "rerank_pool": 10,
                "category_arms": {"formula": "bilingual_expand", "multi_hop": "step_back"},
            }
        ),
        encoding="utf-8",
    )
    p1 = load_best_policy(pol_path)
    assert p1["rrf_k"] == 35 and p1["dense_weight"] == 1.2
    assert p1["category_arms"]["formula"] == "bilingual_expand"

    # Mutate file on disk -> hot reload picks up new rrf_k without process restart
    time.sleep(0.01)
    pol_path.write_text(
        json.dumps(
            {
                "rrf_k": 20,
                "dense_weight": 0.85,
                "bm25_weight": 1.35,
                "rerank_pool": 12,
                "category_arms": {"figure": "hyde_local"},
            }
        ),
        encoding="utf-8",
    )
    p2 = load_best_policy(pol_path)
    assert p2["rrf_k"] == 20 and p2["bm25_weight"] == 1.35
    assert p2["category_arms"] == {"figure": "hyde_local"}

    assert classify_query_category("What components appear in Figure 1?") == "figure"
    assert classify_query_category("Compare BLEU scores in Table 2") == "table"
    assert classify_query_category("Derive softmax(QK^T / sqrt(d_k)) equation") == "formula"
    assert classify_query_category("How do these two papers differ?", source_count=2) == "multi_hop"

    queries, arm = apply_online_category_arm(
        "What components appear in Figure 1?",
        ["What components appear in Figure 1?"],
        category="figure",
        policy=p2,
        max_queries=4,
    )
    assert arm == "hyde_local"
    assert len(queries) == 2 and "architecture diagram" in queries[1]


def test_bad_case_classifier_and_benchmark_append(tmp_path):
    assert classify_failure({"error_json": {"contract_code": "local_ocr_timeout"}}, []) == "timeout"
    assert classify_failure({"result_json": {"insufficient_evidence": True}}, []) == "retrieval_miss"
    assert classify_failure({"error_json": {"code": "citation_mismatch"}}, []) == "hallucination"

    bc_file = tmp_path / "bad_cases.json"
    bench_file = tmp_path / "bench.json"
    bc_file.write_text(
        json.dumps([{"case_id": "bc-1", "question": "Q?", "verified": True, "gold_block_ids": ["b01"]}]),
        encoding="utf-8",
    )
    bench_file.write_text(json.dumps({"corpus": [], "queries": []}), encoding="utf-8")
    assert append_verified_to_benchmark(bc_file, bench_file) == 1
    assert append_verified_to_benchmark(bc_file, bench_file) == 0
