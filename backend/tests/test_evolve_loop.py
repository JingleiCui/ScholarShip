"""Tests for automated Eval -> Improve -> Re-Eval self-evolution loop."""

from evaluation.evolve_loop import composite_score, run_evolution


def test_evolve_loop_improves_or_preserves_and_enforces_refusal_gate(tmp_path):
    log_file = tmp_path / "evolution_log.json"
    pol_file = tmp_path / "best_policy.json"
    summary = run_evolution(log_path=log_file, policy_path=pol_file, use_local_llm=False)
    assert log_file.is_file()
    assert summary["best_score"] >= summary["baseline_score"]
    assert summary["best_metrics"]["refusal_acc"] == 1.0
    assert composite_score(summary["best_metrics"]) == summary["best_score"]
    assert summary["total_trials"] >= 3
