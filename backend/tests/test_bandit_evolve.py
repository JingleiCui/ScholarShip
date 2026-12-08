"""Tests for UCB1 Bandit router and Critic + Beam Search + Pareto self-evolution."""

from evaluation.bandit_router import UCB1Router, apply_strategy
from evaluation.evolve_loop import composite_score, critic_reflect, pareto_valid, run_evolution


def test_ucb1_router_explores_all_arms_and_converges():
    router = UCB1Router(arms=("direct", "bilingual_expand", "hyde_local", "step_back"))
    seen = set()
    for _ in range(4):
        arm = router.select("formula")
        seen.add(arm)
        reward = 0.95 if arm == "bilingual_expand" else 0.70
        router.update("formula", arm, reward)
    assert seen == {"direct", "bilingual_expand", "hyde_local", "step_back"}
    for _ in range(6):
        arm = router.select("formula")
        router.update("formula", arm, 0.95 if arm == "bilingual_expand" else 0.70)
    assert router.best_arms()["formula"] == "bilingual_expand"
    expanded = apply_strategy("Why divide by sqrt(d_k)?", "formula", "bilingual_expand")
    assert "equation" in expanded


def test_critic_beam_search_and_pareto_gate(tmp_path):
    hint = critic_reflect(
        {
            "question": "What is the main novelty?",
            "retrieved_top1_text": "Recurrent models factor computation sequentially.",
        },
        "Transformer architecture dispensing with recurrence and convolutions entirely.",
    )
    assert "dispensing" in hint or "convolutions" in hint
    assert pareto_valid({"refusal_acc": 1.0, "avg_latency_ms": 5.0}, max_latency_ms=100.0)
    assert not pareto_valid({"refusal_acc": 0.0, "avg_latency_ms": 5.0}, max_latency_ms=100.0)
    assert not pareto_valid({"refusal_acc": 1.0, "avg_latency_ms": 150.0}, max_latency_ms=100.0)

    log_file = tmp_path / "evo.json"
    pol_file = tmp_path / "best_policy.json"
    summary = run_evolution(log_path=log_file, policy_path=pol_file, use_local_llm=False)
    assert log_file.is_file() and pol_file.is_file()
    assert summary["best_score"] >= summary["baseline_score"]
    assert summary["best_metrics"]["refusal_acc"] == 1.0
    assert composite_score(summary["best_metrics"]) == summary["best_score"]
