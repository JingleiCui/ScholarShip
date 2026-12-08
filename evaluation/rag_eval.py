"""Offline & Live-Local End-to-End RAG Ablation and Evaluation Gate (RAGAS-style).

Edit the USER CONFIGURATION block below for IDE direct runs; CLI flags (--live-local, --judge, --markdown)
act as optional overrides.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
import time
import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scholarship.adapters.synthetic import overlap as synthetic_overlap, vector as synthetic_vector  # noqa: E402
from scholarship.domains.retrieval.chunking_v2 import index_multimodal_block  # noqa: E402
from scholarship.domains.retrieval.policy_loader import load_best_policy  # noqa: E402
from scholarship.domains.retrieval.profile import lexical  # noqa: E402

# USER CONFIGURATION
BENCHMARK_PATH = ROOT / "evaluation/rag_benchmark.json"
BEST_POLICY_PATH = ROOT / "evaluation/best_policy.json"
LIVE_REPORT_PATH = ROOT / "evaluation/live_local_report.json"
TOP_K_RECALL = [1, 3, 5]
TOP_M_RERANK = 3
RRF_K = 60
LIVE_LOCAL_MODE = False  # Set True or pass --live-local to run real qwen3-embedding:0.6b + 18083 Reranker + qwen3.5:9b
USE_LOCAL_LLM_JUDGE = False  # Set True or pass --judge to score Faithfulness & Relevance via Ollama qwen3.5:9b
USE_HOT_POLICY_IN_LIVE = True

OLLAMA_BASE_URL = "http://127.0.0.1:11434"
OLLAMA_CHAT_URL = f"{OLLAMA_BASE_URL}/api/chat"
OLLAMA_EMBED_URL = f"{OLLAMA_BASE_URL}/api/embed"
LOCAL_RERANK_URL = "http://127.0.0.1:18083/rerank"

EMBED_MODEL = "qwen3-embedding:0.6b"
EMBED_DIMENSIONS = 1024
RERANK_MODEL = "Qwen/Qwen3-Reranker-0.6B"
JUDGE_MODEL = "qwen3.5:9b"


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


def _bm25_overlap_score(query: str, doc: str) -> float:
    q_terms = set(lexical(query).split())
    d_terms = lexical(doc).split()
    if not q_terms or not d_terms:
        return 0.0
    hits = sum(1 for t in d_terms if t in q_terms)
    return hits / (len(d_terms) ** 0.5)


def _dcg(rels: list[int], k: int) -> float:
    return sum((rel / math.log2(idx + 2)) for idx, rel in enumerate(rels[:k]))


def _context_precision_at_k(rels: list[int], k: int) -> float:
    """RAGAS-style rank-weighted ContextPrecision@K."""
    top = rels[:k]
    total_rel = sum(top)
    if total_rel == 0:
        return 0.0
    acc = 0.0
    running_hits = 0
    for idx, r in enumerate(top, 1):
        if r:
            running_hits += 1
            acc += running_hits / idx
    return acc / total_rel


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))
    return round(ordered[idx], 3)


def _live_embed_texts(client: httpx.Client, texts: list[str]) -> tuple[list[list[float]], float]:
    t0 = time.perf_counter()
    resp = client.post(
        OLLAMA_EMBED_URL,
        json={
            "model": EMBED_MODEL,
            "input": texts,
            "truncate": True,
            "dimensions": EMBED_DIMENSIONS,
            "options": {"num_ctx": 2048},
        },
    )
    resp.raise_for_status()
    vecs = resp.json()["embeddings"]
    return vecs, (time.perf_counter() - t0) * 1000.0


def _live_rerank(client: httpx.Client, query: str, documents: list[str], top_n: int) -> tuple[list[dict], float]:
    t0 = time.perf_counter()
    resp = client.post(
        LOCAL_RERANK_URL,
        json={"model": RERANK_MODEL, "query": query, "documents": documents, "top_n": top_n},
    )
    resp.raise_for_status()
    rows = sorted(resp.json()["results"], key=lambda r: r["relevance_score"], reverse=True)
    return rows, (time.perf_counter() - t0) * 1000.0


def _live_generate_answer(client: httpx.Client, question: str, context: str) -> tuple[dict, float]:
    """Generate a grounded answer (or explicit abstention) via local Ollama qwen3.5:9b."""
    prompt = (
        "Answer the question strictly using ONLY the supplied context.\n"
        "If the context does NOT contain the exact answer, set insufficient_evidence=true and answer='INSUFFICIENT_EVIDENCE'.\n"
        f"Question: {question}\n"
        f"Context:\n{context[:3200]}\n"
        'Return compact JSON only: {"answer": "concise factual answer", "insufficient_evidence": false}'
    )
    t0 = time.perf_counter()
    resp = client.post(
        OLLAMA_CHAT_URL,
        json={
            "model": JUDGE_MODEL,
            "stream": False,
            "think": False,
            "format": "json",
            "options": {"temperature": 0, "num_predict": 180, "num_ctx": 4096},
            "messages": [{"role": "user", "content": prompt}],
        },
    )
    resp.raise_for_status()
    elapsed = (time.perf_counter() - t0) * 1000.0
    parsed = json.loads(resp.json()["message"]["content"])
    return {
        "answer": str(parsed.get("answer", "")),
        "insufficient_evidence": bool(parsed.get("insufficient_evidence", False)),
    }, elapsed


def _llm_judge_scores(
    question: str, context: str, answer: str, *, client: httpx.Client | None = None
) -> tuple[float, float]:
    """Call local Ollama qwen3.5:9b as RAGAS-style Faithfulness & AnswerRelevance judge."""
    prompt = (
        "You are a strict RAGAS evaluator. Score the generated Answer from 0.0 to 1.0 on two metrics:\n"
        "1. faithfulness: fraction of claims in Answer that are directly supported by Context (1.0 if fully supported).\n"
        "2. relevance: how directly and completely Answer addresses Question (1.0 if accurate and complete).\n"
        f"Question: {question}\nContext: {context[:3200]}\nAnswer: {answer}\n"
        'Return JSON only: {"faithfulness": 1.0, "relevance": 1.0}'
    )
    owns_client = client is None
    http = client or httpx.Client(trust_env=False, timeout=45.0)
    try:
        resp = http.post(
            OLLAMA_CHAT_URL,
            json={
                "model": JUDGE_MODEL,
                "stream": False,
                "think": False,
                "format": "json",
                "options": {"temperature": 0, "num_predict": 96, "num_ctx": 4096},
                "messages": [{"role": "user", "content": prompt}],
            },
        )
        resp.raise_for_status()
        parsed = json.loads(resp.json()["message"]["content"])
        f_score = max(0.0, min(1.0, float(parsed.get("faithfulness", 0.0))))
        r_score = max(0.0, min(1.0, float(parsed.get("relevance", 0.0))))
        return f_score, r_score
    except Exception:
        return 0.0, 0.0
    finally:
        if owns_client:
            http.close()


def _offline_faithfulness_proxy(context: str, reference_answer: str) -> float:
    ref_terms = set(lexical(reference_answer).split())
    ctx_terms = set(lexical(context).split())
    if not ref_terms:
        return 1.0
    return min(1.0, len(ref_terms & ctx_terms) / max(1, len(ref_terms) * 0.6))


def evaluate(
    benchmark_path: Path = BENCHMARK_PATH,
    *,
    live_local: bool = LIVE_LOCAL_MODE,
    use_llm_judge: bool = USE_LOCAL_LLM_JUDGE,
    rrf_k: int | None = None,
    dense_weight: float | None = None,
    bm25_weight: float | None = None,
    rerank_pool: int | None = None,
    query_rewrites: dict[str, str] | None = None,
    category_arms: dict[str, str] | None = None,
    return_details: bool = False,
) -> dict:
    data = json.loads(benchmark_path.read_text(encoding="utf-8"))

    hot = load_best_policy(BEST_POLICY_PATH) if (live_local and USE_HOT_POLICY_IN_LIVE) else {}
    raw_hot = (
        json.loads(BEST_POLICY_PATH.read_text(encoding="utf-8"))
        if (live_local and USE_HOT_POLICY_IN_LIVE and BEST_POLICY_PATH.is_file())
        else {}
    )
    eff_rrf_k = rrf_k if rrf_k is not None else int(hot.get("rrf_k", RRF_K))
    eff_dense_w = dense_weight if dense_weight is not None else float(hot.get("dense_weight", 1.0))
    eff_bm25_w = bm25_weight if bm25_weight is not None else float(hot.get("bm25_weight", 1.0))
    eff_rerank_pool = (
        rerank_pool if rerank_pool is not None else int(hot.get("rerank_pool", max(TOP_M_RERANK * 2, 8)))
    )
    eff_arms = category_arms if category_arms is not None else hot.get("category_arms")
    eff_rewrites = query_rewrites if query_rewrites is not None else (raw_hot.get("query_rewrites") if live_local else None)

    docs: list[dict] = []
    for raw in data["corpus"]:
        meta = {"section_path": raw.get("section_path", [])}
        if "figure_description" in raw:
            meta["figure_description"] = raw["figure_description"]
        block = {"kind": raw["kind"], "canonical_text": raw["text"], "structured_json": meta}
        for ch in index_multimodal_block(block):
            docs.append(
                {
                    "block_id": raw["block_id"],
                    "doc_id": raw.get("doc_id", "transformer_2017"),
                    "text": ch["embedding_text"],
                    "canonical": ch["canonical_text"],
                }
            )

    strategies = ("bm25_only", "dense_only", "hybrid_rrf", "hybrid_rrf_rerank")
    results: dict[str, dict] = {}

    http_client = httpx.Client(trust_env=False, timeout=60.0) if live_local else None
    try:
        corpus_embed_ms = 0.0
        if live_local:
            assert http_client is not None
            doc_vecs = []
            for start in range(0, len(docs), 16):
                batch_vecs, dt = _live_embed_texts(http_client, [d["text"] for d in docs[start : start + 16]])
                doc_vecs.extend(batch_vecs)
                corpus_embed_ms += dt
        else:
            doc_vecs = [synthetic_vector(d["text"]) for d in docs]

        # Pre-compute per-query real embeddings once so ablation compares strategies fairly & records true query embed_ms
        query_embed_cache: dict[str, tuple[list[float], float]] = {}
        gen_judge_cache: dict[tuple[str, tuple[str, ...]], tuple[dict, float, float, float]] = {}

        for mode in strategies:
            recalls = {k: [] for k in TOP_K_RECALL}
            mrrs: list[float] = []
            ndcgs: list[float] = []
            precisions: list[float] = []
            ctx_precisions: list[float] = []
            cit_precisions: list[float] = []
            cit_recalls: list[float] = []
            faithfulness_scores: list[float] = []
            relevance_scores: list[float] = []
            cross_paper_recalls: list[float] = []
            refusal_hits = 0
            refusal_total = 0

            retrieve_latencies_ms: list[float] = []
            rerank_latencies_ms: list[float] = []
            e2e_latencies_ms: list[float] = []
            failures: list[dict] = []

            for q in data["queries"]:
                t_start = time.perf_counter()
                gold = set(q["gold_block_ids"])
                base_q = q["question"]
                if eff_arms and q.get("category") in eff_arms:
                    from evaluation.bandit_router import apply_strategy

                    base_q = apply_strategy(base_q, q["category"], eff_arms[q["category"]])
                effective_q = (
                    f"{base_q} {eff_rewrites[q['id']]}".strip()
                    if eff_rewrites and q["id"] in eff_rewrites
                    else base_q
                )

                embed_ms = 0.0
                if live_local:
                    assert http_client is not None
                    if effective_q not in query_embed_cache:
                        vecs, emb_dt = _live_embed_texts(http_client, [effective_q])
                        query_embed_cache[effective_q] = (vecs[0], emb_dt)
                    q_vec, embed_ms = query_embed_cache[effective_q]
                else:
                    q_vec = synthetic_vector(effective_q)

                t_search = time.perf_counter()
                bm25_ranked = sorted(
                    range(len(docs)), key=lambda i: _bm25_overlap_score(effective_q, docs[i]["text"]), reverse=True
                )
                dense_ranked = sorted(range(len(docs)), key=lambda i: _cosine(q_vec, doc_vecs[i]), reverse=True)
                search_ms = (time.perf_counter() - t_search) * 1000.0
                rerank_ms = 0.0

                if mode == "bm25_only":
                    ranked_idx = bm25_ranked
                    ret_ms = search_ms
                elif mode == "dense_only":
                    ranked_idx = dense_ranked
                    ret_ms = embed_ms + search_ms
                else:
                    rrf: dict[int, float] = {}
                    for w, group in ((eff_bm25_w, bm25_ranked), (eff_dense_w, dense_ranked)):
                        for rank, idx in enumerate(group):
                            rrf[idx] = rrf.get(idx, 0.0) + w / (eff_rrf_k + rank + 1)
                    ranked_idx = sorted(rrf, key=lambda i: rrf[i], reverse=True)
                    ret_ms = embed_ms + search_ms
                    if mode == "hybrid_rrf_rerank":
                        cand = ranked_idx[: max(TOP_M_RERANK, min(len(ranked_idx), eff_rerank_pool))]
                        if live_local:
                            assert http_client is not None
                            reranked, rerank_ms = _live_rerank(
                                http_client,
                                q["question"],
                                [docs[i]["text"][:3500] for i in cand],
                                len(cand),
                            )
                            ranked_idx = [cand[r["index"]] for r in reranked] + [
                                idx for idx in ranked_idx if idx not in set(cand)
                            ]
                        else:
                            ranked_idx = sorted(
                                cand, key=lambda i: (-synthetic_overlap(effective_q, docs[i]["text"]), i)
                            ) + [idx for idx in ranked_idx if idx not in set(cand)]
                        ret_ms += rerank_ms
                        rerank_latencies_ms.append(rerank_ms)

                if not live_local:
                    ret_ms = (time.perf_counter() - t_start) * 1000.0
                retrieve_latencies_ms.append(ret_ms)

                ranked_blocks: list[str] = []
                top_context_parts: list[str] = []
                ctx_window = max(TOP_M_RERANK, len(gold))
                for i in ranked_idx:
                    bid = docs[i]["block_id"]
                    if bid not in ranked_blocks:
                        ranked_blocks.append(bid)
                        if len(top_context_parts) < ctx_window:
                            top_context_parts.append(docs[i]["text"])

                ctx = "\n\n".join(top_context_parts)
                top_key = (q["id"], tuple(ranked_blocks[:ctx_window]))

                if not gold:
                    refusal_total += 1
                    if live_local:
                        assert http_client is not None
                        if top_key not in gen_judge_cache:
                            gen_out, gen_ms = _live_generate_answer(http_client, q["question"], ctx)
                            gen_judge_cache[top_key] = (gen_out, gen_ms, 1.0, 1.0)
                        gen_out, gen_ms, _, _ = gen_judge_cache[top_key]
                        e2e_latencies_ms.append(ret_ms + gen_ms)
                        ans_low = gen_out["answer"].lower()
                        abstained = gen_out["insufficient_evidence"] or any(
                            kw in ans_low
                            for kw in (
                                "insufficient_evidence",
                                "insufficient evidence",
                                "not report",
                                "does not report",
                                "not mention",
                                "does not mention",
                                "not provided",
                                "not specified",
                            )
                        )
                        if abstained:
                            refusal_hits += 1
                    else:
                        q_terms = set(lexical(q["question"]).split())
                        c_terms = set(lexical(top_context_parts[0]).split()) if top_context_parts else set()
                        coverage = len(q_terms & c_terms) / max(1, len(q_terms))
                        if coverage < 0.45:
                            refusal_hits += 1
                        e2e_latencies_ms.append(ret_ms)
                    continue

                for k in TOP_K_RECALL:
                    hits = len(gold.intersection(ranked_blocks[:k]))
                    recalls[k].append(hits / len(gold))
                if q.get("cross_paper"):
                    cross_paper_recalls.append(len(gold.intersection(ranked_blocks[:5])) / len(gold))

                rr = next((1.0 / (pos + 1) for pos, bid in enumerate(ranked_blocks) if bid in gold), 0.0)
                mrrs.append(rr)

                rels = [1 if bid in gold else 0 for bid in ranked_blocks]
                ideal = sorted(rels, reverse=True)
                eval_k = max(TOP_M_RERANK, len(gold))
                idcg = _dcg(ideal, eval_k)
                ndcgs.append(_dcg(rels, eval_k) / idcg if idcg > 0 else 0.0)
                precisions.append(sum(rels[:TOP_M_RERANK]) / min(TOP_M_RERANK, len(ranked_blocks)))
                ctx_precisions.append(_context_precision_at_k(rels, eval_k))

                cited = set(ranked_blocks[: len(gold)])
                cit_precisions.append(len(cited & gold) / max(1, len(cited)))
                cit_recalls.append(len(cited & gold) / len(gold))

                if live_local:
                    assert http_client is not None
                    if top_key not in gen_judge_cache:
                        gen_out, gen_ms = _live_generate_answer(http_client, q["question"], ctx)
                        ans_text = gen_out["answer"]
                        if gen_out["insufficient_evidence"] or not ans_text.strip():
                            faith, rel_sc = 0.0, 0.0
                        else:
                            faith, rel_sc = _llm_judge_scores(q["question"], ctx, ans_text, client=http_client)
                        gen_judge_cache[top_key] = (gen_out, gen_ms, faith, rel_sc)
                    gen_out, gen_ms, faith, rel_sc = gen_judge_cache[top_key]
                    faithfulness_scores.append(faith)
                    relevance_scores.append(rel_sc)
                    e2e_latencies_ms.append(ret_ms + gen_ms)
                elif use_llm_judge:
                    faith, rel_sc = _llm_judge_scores(q["question"], ctx, q.get("reference_answer", ""))
                    faithfulness_scores.append(faith)
                    relevance_scores.append(rel_sc)
                    e2e_latencies_ms.append(ret_ms)
                else:
                    faith = _offline_faithfulness_proxy(ctx, q.get("reference_answer", ""))
                    faithfulness_scores.append(faith)
                    relevance_scores.append(faith)
                    e2e_latencies_ms.append(ret_ms)

                if return_details and ranked_blocks and ranked_blocks[0] not in gold:
                    failures.append(
                        {
                            "query_id": q["id"],
                            "category": q.get("category", "prose"),
                            "question": q["question"],
                            "retrieved_top1_id": ranked_blocks[0],
                            "retrieved_top1_text": top_context_parts[0] if top_context_parts else "",
                            "gold_block_ids": sorted(gold),
                        }
                    )

            results[mode] = {
                **{f"recall@{k}": round(sum(vals) / len(vals), 4) for k, vals in recalls.items()},
                "mrr": round(sum(mrrs) / len(mrrs), 4),
                f"ndcg@{TOP_M_RERANK}": round(sum(ndcgs) / len(ndcgs), 4),
                f"precision@{TOP_M_RERANK}": round(sum(precisions) / len(precisions), 4),
                "context_precision": round(sum(ctx_precisions) / len(ctx_precisions), 4),
                "citation_precision": round(sum(cit_precisions) / len(cit_precisions), 4),
                "citation_recall": round(sum(cit_recalls) / len(cit_recalls), 4),
                "faithfulness": round(sum(faithfulness_scores) / len(faithfulness_scores), 4),
                "answer_relevance": round(sum(relevance_scores) / len(relevance_scores), 4),
                "cross_paper_recall@5": (
                    round(sum(cross_paper_recalls) / len(cross_paper_recalls), 4) if cross_paper_recalls else 1.0
                ),
                "refusal_acc": round(refusal_hits / refusal_total, 4) if refusal_total else 1.0,
                "avg_latency_ms": round(sum(retrieve_latencies_ms) / max(1, len(retrieve_latencies_ms)), 3),
                "p95_latency_ms": _percentile(retrieve_latencies_ms, 0.95),
                "rerank_avg_ms": (
                    round(sum(rerank_latencies_ms) / len(rerank_latencies_ms), 3) if rerank_latencies_ms else 0.0
                ),
                "e2e_avg_ms": round(sum(e2e_latencies_ms) / max(1, len(e2e_latencies_ms)), 3),
                "e2e_p95_ms": _percentile(e2e_latencies_ms, 0.95),
                "mode_kind": "live_local" if live_local else "offline_ci",
                "sample_count": len(data["queries"]),
                "corpus_embed_ms": round(corpus_embed_ms, 2) if live_local else 0.0,
            }
            if return_details:
                results[mode]["failures"] = failures
    finally:
        if http_client is not None:
            http_client.close()

    if live_local:
        LIVE_REPORT_PATH.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return results


def to_markdown_table(report: dict) -> str:
    is_live = any(m.get("mode_kind") == "live_local" for m in report.values())
    if is_live:
        headers = [
            "Strategy",
            "Recall@1",
            "Recall@3",
            "Recall@5",
            "MRR",
            "Ctx.Prec",
            "Faithfulness",
            "Refusal",
            "Ret.P95(ms)",
            "E2E.P95(ms)",
        ]
        lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"]
        for mode, m in report.items():
            lines.append(
                f"| `{mode}` | {m['recall@1']:.3f} | {m['recall@3']:.3f} | {m['recall@5']:.3f} "
                f"| {m['mrr']:.3f} | {m['context_precision']:.3f} | {m['faithfulness']:.3f} "
                f"| {m['refusal_acc']:.3f} | {m['p95_latency_ms']:.1f} | {m['e2e_p95_ms']:.1f} |"
            )
        return "\n".join(lines)

    headers = ["Strategy", "Recall@1", "Recall@3", "Recall@5", "MRR", "NDCG@3", "Cit.Prec", "Faithfulness", "Refusal"]
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"]
    for mode, m in report.items():
        lines.append(
            f"| `{mode}` | {m['recall@1']:.3f} | {m['recall@3']:.3f} | {m['recall@5']:.3f} "
            f"| {m['mrr']:.3f} | {m['ndcg@3']:.3f} | {m['citation_precision']:.3f} "
            f"| {m['faithfulness']:.3f} | {m['refusal_acc']:.3f} |"
        )
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--live-local",
        action="store_true",
        default=LIVE_LOCAL_MODE,
        help="Run end-to-end live local evaluation (qwen3-embedding:0.6b + 18083 Reranker + qwen3.5:9b Judge)",
    )
    parser.add_argument("--judge", action="store_true", default=USE_LOCAL_LLM_JUDGE, help="Enable local LLM-as-a-Judge")
    parser.add_argument("--markdown", action="store_true", help="Print Markdown ablation table")
    args = parser.parse_args()
    out = evaluate(live_local=args.live_local, use_llm_judge=args.judge)
    if args.markdown:
        print(to_markdown_table(out))
    else:
        print(json.dumps(out, indent=2, ensure_ascii=False))
