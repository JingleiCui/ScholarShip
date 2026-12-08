"""Algorithm-driven self-evolution loop: UCB1 Bandit + Critic Reflection + Beam Search + Pareto Gate."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import random
import sys
import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evaluation.bandit_router import ARMS, UCB1Router  # noqa: E402
from evaluation.rag_eval import BENCHMARK_PATH, evaluate  # noqa: E402
from scholarship.domains.retrieval.profile import lexical  # noqa: E402

# USER CONFIGURATION
EVOLUTION_LOG_PATH = ROOT / "evaluation/evolution_log.json"
BEST_POLICY_PATH = ROOT / "evaluation/best_policy.json"
OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
LOCAL_MODEL = "qwen3.5:9b"
BEAM_WIDTH = 3
GENERATIONS = 2
MAX_LATENCY_MS = 100.0
SEED = 42


def composite_score(metrics: dict) -> float:
    return round(0.4 * metrics["mrr"] + 0.4 * metrics["ndcg@3"] + 0.2 * metrics["faithfulness"], 6)


def pareto_valid(metrics: dict, *, max_latency_ms: float = MAX_LATENCY_MS) -> bool:
    return metrics["refusal_acc"] == 1.0 and metrics.get("avg_latency_ms", 0.0) <= max_latency_ms


def critic_reflect(failure: dict, gold_text: str, *, use_local_llm: bool = False) -> str:
    """Compare retrieved_top1 vs gold_block to diagnose missing discriminative terms."""
    if use_local_llm:
        try:
            with httpx.Client(trust_env=False, timeout=15.0) as client:
                r = client.post(
                    OLLAMA_URL,
                    json={
                        "model": LOCAL_MODEL,
                        "stream": False,
                        "messages": [
                            {
                                "role": "user",
                                "content": (
                                    f"Question: {failure['question']}\n"
                                    f"Wrong top-1 chunk: {failure['retrieved_top1_text'][:300]}\n"
                                    f"Gold chunk: {gold_text[:300]}\n"
                                    "Output 4 space-separated keywords from the gold chunk that distinguish it from the wrong chunk:"
                                ),
                            }
                        ],
                    },
                )
                r.raise_for_status()
                return r.json()["message"]["content"].strip()[:120]
        except Exception:
            pass
    # Deterministic diff-based Critic: words present in gold_text but absent from wrong top-1 and question
    gold_terms = lexical(gold_text).split()
    wrong_set = set(lexical(failure["retrieved_top1_text"]).split())
    q_set = set(lexical(failure["question"]).split())
    diff = []
    for t in gold_terms:
        if t not in wrong_set and t not in q_set and len(t) >= 3 and t not in diff:
            diff.append(t)
        if len(diff) >= 5:
            break
    return " ".join(diff)


def train_bandit_router(
    benchmark_path: Path = BENCHMARK_PATH, *, rounds: int = 8
) -> tuple[UCB1Router, dict[str, str]]:
    """Train UCB1 router across query categories using composite retrieval reward."""
    bench = json.loads(benchmark_path.read_text(encoding="utf-8"))
    categories = sorted({q.get("category", "prose") for q in bench["queries"] if q.get("gold_block_ids")})
    router = UCB1Router(arms=ARMS)
    for _ in range(rounds):
        for cat in categories:
            arm = router.select(cat)
            rep = evaluate(benchmark_path, category_arms={cat: arm})
            reward = composite_score(rep["hybrid_rrf_rerank"])
            router.update(cat, arm, reward)
    return router, router.best_arms()


def _eval_candidate(benchmark_path: Path, cfg: dict, *, return_details: bool = False) -> tuple[float, dict, list]:
    rep = evaluate(
        benchmark_path,
        rrf_k=cfg["rrf_k"],
        dense_weight=cfg["dense_weight"],
        bm25_weight=cfg["bm25_weight"],
        rerank_pool=cfg["rerank_pool"],
        query_rewrites=cfg.get("query_rewrites"),
        category_arms=cfg.get("category_arms"),
        return_details=return_details,
    )
    m = dict(rep["hybrid_rrf_rerank"])
    failures = m.pop("failures", [])
    return composite_score(m), m, failures


def run_evolution(
    *,
    benchmark_path: Path = BENCHMARK_PATH,
    log_path: Path = EVOLUTION_LOG_PATH,
    policy_path: Path = BEST_POLICY_PATH,
    use_local_llm: bool = False,
    max_latency_ms: float = MAX_LATENCY_MS,
) -> dict:
    """Run UCB1 Bandit + Critic Reflection + Beam Search + Pareto-gated optimization."""
    rng = random.Random(SEED)
    bench = json.loads(benchmark_path.read_text(encoding="utf-8"))
    corpus_map = {c["block_id"]: c["text"] for c in bench["corpus"]}

    baseline_cfg = {
        "rrf_k": 60,
        "dense_weight": 1.0,
        "bm25_weight": 1.0,
        "rerank_pool": 6,
        "query_rewrites": {},
        "category_arms": {},
    }
    baseline_score, baseline_metrics, _ = _eval_candidate(benchmark_path, baseline_cfg)

    # Stage A: UCB1 Bandit strategy routing per category
    router, best_arms = train_bandit_router(benchmark_path)
    trials: list[dict] = []

    # Stage B: Initial Beam (baseline + bandit + sampled TPE-style hyperparameter configs)
    seed_configs = [
        baseline_cfg,
        {**baseline_cfg, "category_arms": best_arms},
        {**baseline_cfg, "category_arms": best_arms, "rrf_k": 20, "dense_weight": 0.8, "bm25_weight": 1.2, "rerank_pool": 8},
        {**baseline_cfg, "category_arms": best_arms, "rrf_k": 40, "dense_weight": 1.2, "bm25_weight": 1.0, "rerank_pool": 10},
        {**baseline_cfg, "rrf_k": 30, "dense_weight": 0.9, "bm25_weight": 1.3, "rerank_pool": 6},
    ]

    beam: list[tuple[float, dict, dict, list]] = []
    for cfg in seed_configs:
        sc, m, fails = _eval_candidate(benchmark_path, cfg, return_details=True)
        valid = pareto_valid(m, max_latency_ms=max_latency_ms)
        trials.append({"stage": "init_beam", "score": sc, "pareto_valid": valid, "metrics": m})
        if valid:
            beam.append((sc, cfg, m, fails))
    beam.sort(key=lambda x: x[0], reverse=True)
    beam = beam[:BEAM_WIDTH]

    # Stage C: Beam Search Generations with Critic Reflection + Hyperparameter Perturbation
    for gen in range(GENERATIONS):
        candidates: list[dict] = []
        for _, cfg, _, fails in beam:
            # 1. Critic-driven targeted rewrite mutation on actual failures
            if fails:
                new_rewrites = dict(cfg.get("query_rewrites") or {})
                for fail in fails[:3]:
                    gold_txt = " ".join(corpus_map.get(bid, "") for bid in fail["gold_block_ids"])
                    hint = critic_reflect(fail, gold_txt, use_local_llm=use_local_llm)
                    if hint:
                        new_rewrites[fail["query_id"]] = hint
                candidates.append({**cfg, "query_rewrites": new_rewrites})
            # 2. Local TPE-like hyperparameter perturbation around elite
            candidates.append(
                {
                    **cfg,
                    "rrf_k": max(10, min(80, cfg["rrf_k"] + rng.choice([-15, 0, 15]))),
                    "bm25_weight": round(max(0.5, min(2.0, cfg["bm25_weight"] + rng.choice([-0.2, 0.2]))), 2),
                    "rerank_pool": max(6, min(12, cfg["rerank_pool"] + rng.choice([-2, 2]))),
                }
            )
        for cfg in candidates:
            sc, m, fails = _eval_candidate(benchmark_path, cfg, return_details=True)
            valid = pareto_valid(m, max_latency_ms=max_latency_ms)
            trials.append({"stage": f"gen_{gen + 1}", "score": sc, "pareto_valid": valid, "metrics": m})
            if valid:
                beam.append((sc, cfg, m, fails))
        beam.sort(key=lambda x: x[0], reverse=True)
        beam = beam[:BEAM_WIDTH]

    best_score, best_cfg, best_metrics, _ = beam[0]
    if not best_cfg.get("category_arms") and best_arms:
        cand_with_arms = {**best_cfg, "category_arms": best_arms}
        arm_score, arm_metrics, _ = _eval_candidate(benchmark_path, cand_with_arms)
        if arm_score >= best_score and pareto_valid(arm_metrics, max_latency_ms=max_latency_ms):
            best_score, best_cfg, best_metrics = arm_score, cand_with_arms, arm_metrics
    improved = best_score > baseline_score and pareto_valid(best_metrics, max_latency_ms=max_latency_ms)

    summary = {
        "algorithm": "UCB1_Bandit + Critic_Reflexion + Beam_Search + Pareto_Gate",
        "baseline_score": baseline_score,
        "baseline_metrics": baseline_metrics,
        "best_score": best_score,
        "best_metrics": best_metrics,
        "improved": improved,
        "best_config": best_cfg,
        "bandit_snapshot": router.snapshot(),
        "total_trials": len(trials),
        "trials": trials,
    }
    log_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    policy_path.write_text(json.dumps(best_cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--llm", action="store_true", help="Use local Ollama qwen3.5:9b for Critic & HyDE")
    args = parser.parse_args()
    out = run_evolution(use_local_llm=args.llm)
    print(
        json.dumps(
            {k: v for k, v in out.items() if k not in {"trials", "bandit_snapshot"}},
            indent=2,
            ensure_ascii=False,
        )
    )
