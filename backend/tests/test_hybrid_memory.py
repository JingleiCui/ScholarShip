"""Tests for 3-layer hybrid memory (L0 recent, L1 rolling summary, L2 episodic recall)."""

from scholarship.agent.hybrid_memory import (
    EpisodicMemoryStore,
    compress_rolling_summary,
    hybrid_memory_view,
)


def test_rolling_summary_compresses_older_turns_and_preserves_recent():
    turns = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"Turn {i} discusses method detail {i}."} for i in range(7)]
    res = compress_rolling_summary(turns, recent_turns=4, use_local_llm=False)
    assert len(res["recent"]) == 4
    assert res["recent"][0]["content"].startswith("Turn 3")
    assert "Turn 0" in res["rolling_summary"]
    assert "Turn 2" in res["rolling_summary"]


def test_episodic_memory_recalls_top_relevant_experiences():
    store = EpisodicMemoryStore(use_local_embedding=False)
    store.add(
        query="Why divide by sqrt(d_k) in scaled dot-product attention?",
        conclusion="Prevents large dot products from pushing softmax into small-gradient regions.",
        rewrites=["scaled dot-product attention variance sqrt(d_k)"],
        score=1.0,
    )
    store.add(
        query="What optimizer and warmup steps were used?",
        conclusion="Adam with beta1=0.9, beta2=0.98, warmup_steps=4000.",
        score=1.0,
    )
    hits = store.recall("Explain sqrt(d_k) scaling in attention", top_k=3)
    assert len(hits) >= 1
    assert "sqrt(d_k)" in hits[0]["query"]

    view = hybrid_memory_view(
        {
            "goal": "Explain sqrt(d_k) scaling in attention",
            "policy": {"recent_turns": 2, "memory_bytes": 3000},
            "context": {
                "session_context": {
                    "turns": [
                        {"role": "user", "content": "Earlier question about encoder."},
                        {"role": "assistant", "content": "Encoder has 6 layers."},
                        {"role": "user", "content": "Now explain attention."},
                        {"role": "assistant", "content": "Attention maps Q, K, V."},
                    ]
                }
            },
        },
        episodic_store=store,
    )
    assert "Earlier question" in view["rolling_summary"]
    assert len(view["recent_turns"]) == 2
    assert len(view["episodic_recall"]) >= 1
