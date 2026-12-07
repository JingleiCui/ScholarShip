"""Tests for Step 3: offline RAG evaluation benchmark and ablation metrics."""

from evaluation.rag_eval import evaluate


def test_rag_eval_computes_ablation_metrics():
    report = evaluate()
    assert set(report) == {"bm25_only", "dense_only", "hybrid_rrf", "hybrid_rrf_rerank"}
    for metrics in report.values():
        assert 0.0 <= metrics["recall@1"] <= metrics["recall@3"] <= metrics["recall@5"] <= 1.0
        assert 0.0 <= metrics["mrr"] <= 1.0
    assert report["hybrid_rrf_rerank"]["recall@3"] >= 0.75
