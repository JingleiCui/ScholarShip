"""Offline & LLM-as-a-Judge RAG ablation and evaluation gate (RAGAS-style)."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import httpx

from scholarship.adapters.synthetic import overlap as synthetic_overlap, vector as synthetic_vector
from scholarship.domains.retrieval.chunking_v2 import index_multimodal_block
from scholarship.domains.retrieval.profile import lexical

# USER CONFIGURATION
ROOT = Path(__file__).resolve().parents[1]
BENCHMARK_PATH = ROOT / "evaluation/rag_benchmark.json"
TOP_K_RECALL = [1, 3, 5]
TOP_M_RERANK = 3
RRF_K = 60
USE_LOCAL_LLM_JUDGE = False  # Set True or pass --judge to score Faithfulness & Relevance via Ollama qwen3.5:9b
OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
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


def _llm_judge_scores(question: str, context: str, answer: str) -> tuple[float, float]:
    """Call local Ollama qwen3.5:9b as RAGAS-style Faithfulness & AnswerRelevance judge."""
    prompt = (
        "Score the answer from 0.0 to 1.0 on two metrics:\n"
        "1. faithfulness: is every claim supported by the context?\n"
        "2. relevance: does the answer directly address the question?\n"
        f"Question: {question}\nContext: {context[:3000]}\nAnswer: {answer}\n"
        'Return JSON only: {"faithfulness": 0.0, "relevance": 0.0}'
    )
    try:
        with httpx.Client(trust_env=False, timeout=30.0) as client:
            resp = client.post(
                OLLAMA_URL,
                json={
                    "model": JUDGE_MODEL,
                    "stream": False,
                    "format": "json",
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
            resp.raise_for_status()
            parsed = json.loads(resp.json()["message"]["content"])
            return float(parsed.get("faithfulness", 0.0)), float(parsed.get("relevance", 0.0))
    except Exception:
        return 0.0, 0.0


def _offline_faithfulness_proxy(context: str, reference_answer: str) -> float:
    ref_terms = set(lexical(reference_answer).split())
    ctx_terms = set(lexical(context).split())
    if not ref_terms:
        return 1.0
    return min(1.0, len(ref_terms & ctx_terms) / max(1, len(ref_terms) * 0.6))


def evaluate(benchmark_path: Path = BENCHMARK_PATH, *, use_llm_judge: bool = USE_LOCAL_LLM_JUDGE) -> dict:
    data = json.loads(benchmark_path.read_text(encoding="utf-8"))

    docs: list[dict] = []
    for raw in data["corpus"]:
        meta = {"section_path": raw.get("section_path", [])}
        if "figure_description" in raw:
            meta["figure_description"] = raw["figure_description"]
        block = {"kind": raw["kind"], "canonical_text": raw["text"], "structured_json": meta}
        for ch in index_multimodal_block(block):
            docs.append({"block_id": raw["block_id"], "text": ch["embedding_text"], "canonical": ch["canonical_text"]})

    doc_vecs = [synthetic_vector(d["text"]) for d in docs]

    strategies = ("bm25_only", "dense_only", "hybrid_rrf", "hybrid_rrf_rerank")
    results: dict[str, dict] = {}

    for mode in strategies:
        recalls = {k: [] for k in TOP_K_RECALL}
        mrrs: list[float] = []
        ndcgs: list[float] = []
        precisions: list[float] = []
        cit_precisions: list[float] = []
        cit_recalls: list[float] = []
        faithfulness_scores: list[float] = []
        refusal_hits = 0
        refusal_total = 0

        for q in data["queries"]:
            gold = set(q["gold_block_ids"])
            q_vec = synthetic_vector(q["question"])

            bm25_ranked = sorted(
                range(len(docs)), key=lambda i: _bm25_overlap_score(q["question"], docs[i]["text"]), reverse=True
            )
            dense_ranked = sorted(range(len(docs)), key=lambda i: _cosine(q_vec, doc_vecs[i]), reverse=True)

            if mode == "bm25_only":
                ranked_idx = bm25_ranked
            elif mode == "dense_only":
                ranked_idx = dense_ranked
            else:
                rrf: dict[int, float] = {}
                for group in (bm25_ranked, dense_ranked):
                    for rank, idx in enumerate(group):
                        rrf[idx] = rrf.get(idx, 0.0) + 1.0 / (RRF_K + rank + 1)
                ranked_idx = sorted(rrf, key=lambda i: rrf[i], reverse=True)
                if mode == "hybrid_rrf_rerank":
                    cand = ranked_idx[: max(TOP_M_RERANK * 2, 6)]
                    ranked_idx = sorted(cand, key=lambda i: (-synthetic_overlap(q["question"], docs[i]["text"]), i))

            ranked_blocks: list[str] = []
            top_context_parts: list[str] = []
            for i in ranked_idx:
                bid = docs[i]["block_id"]
                if bid not in ranked_blocks:
                    ranked_blocks.append(bid)
                    if len(top_context_parts) < TOP_M_RERANK:
                        top_context_parts.append(docs[i]["text"])

            if not gold:
                refusal_total += 1
                # Refusal check: top-1 must lack key requested terms (coverage < 0.45)
                q_terms = set(lexical(q["question"]).split())
                c_terms = set(lexical(top_context_parts[0]).split()) if top_context_parts else set()
                coverage = len(q_terms & c_terms) / max(1, len(q_terms))
                if coverage < 0.45:
                    refusal_hits += 1
                continue

            for k in TOP_K_RECALL:
                hits = len(gold.intersection(ranked_blocks[:k]))
                recalls[k].append(hits / len(gold))

            rr = next((1.0 / (pos + 1) for pos, bid in enumerate(ranked_blocks) if bid in gold), 0.0)
            mrrs.append(rr)

            rels = [1 if bid in gold else 0 for bid in ranked_blocks]
            ideal = sorted(rels, reverse=True)
            idcg = _dcg(ideal, TOP_M_RERANK)
            ndcgs.append(_dcg(rels, TOP_M_RERANK) / idcg if idcg > 0 else 0.0)
            precisions.append(sum(rels[:TOP_M_RERANK]) / min(TOP_M_RERANK, len(ranked_blocks)))

            cited = set(ranked_blocks[: len(gold)])
            cit_precisions.append(len(cited & gold) / max(1, len(cited)))
            cit_recalls.append(len(cited & gold) / len(gold))

            ctx = "\n".join(top_context_parts)
            if use_llm_judge:
                faith, _ = _llm_judge_scores(q["question"], ctx, q.get("reference_answer", ""))
            else:
                faith = _offline_faithfulness_proxy(ctx, q.get("reference_answer", ""))
            faithfulness_scores.append(faith)

        results[mode] = {
            **{f"recall@{k}": round(sum(vals) / len(vals), 4) for k, vals in recalls.items()},
            "mrr": round(sum(mrrs) / len(mrrs), 4),
            f"ndcg@{TOP_M_RERANK}": round(sum(ndcgs) / len(ndcgs), 4),
            f"precision@{TOP_M_RERANK}": round(sum(precisions) / len(precisions), 4),
            "citation_precision": round(sum(cit_precisions) / len(cit_precisions), 4),
            "citation_recall": round(sum(cit_recalls) / len(cit_recalls), 4),
            "faithfulness": round(sum(faithfulness_scores) / len(faithfulness_scores), 4),
            "refusal_acc": round(refusal_hits / refusal_total, 4) if refusal_total else 1.0,
        }
    return results


def to_markdown_table(report: dict) -> str:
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
    parser.add_argument("--judge", action="store_true", help="Enable local Ollama LLM-as-a-Judge")
    parser.add_argument("--markdown", action="store_true", help="Print Markdown ablation table")
    args = parser.parse_args()
    out = evaluate(use_llm_judge=args.judge)
    if args.markdown:
        print(to_markdown_table(out))
    else:
        print(json.dumps(out, indent=2, ensure_ascii=False))
