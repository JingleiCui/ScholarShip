"""Tests for Stage 2 & Stage 3: 20+ sample RAG evaluation and Bad Case collector."""

import json
from evaluation.collect_bad_cases import append_verified_to_benchmark, classify_failure
from evaluation.rag_eval import evaluate, to_markdown_table


def test_rag_eval_20_plus_samples_and_markdown_table():
    report = evaluate()
    assert set(report) == {"bm25_only", "dense_only", "hybrid_rrf", "hybrid_rrf_rerank"}
    for metrics in report.values():
        assert 0.0 <= metrics["recall@1"] <= metrics["recall@3"] <= metrics["recall@5"] <= 1.0
        assert 0.0 <= metrics["citation_precision"] <= 1.0
        assert 0.0 <= metrics["faithfulness"] <= 1.0
        assert 0.0 <= metrics["refusal_acc"] <= 1.0
    assert report["hybrid_rrf_rerank"]["recall@3"] >= 0.85
    md = to_markdown_table(report)
    assert "| `hybrid_rrf_rerank` |" in md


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
