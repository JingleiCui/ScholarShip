"""Offline RAG ablation & evaluation harness (Recall@K, MRR, NDCG@M, Precision@M)."""

from __future__ import annotations

import json
import math
from pathlib import Path

from scholarship.adapters.synthetic import overlap as synthetic_overlap, vector as synthetic_vector
from scholarship.domains.retrieval.chunking_v2 import index_multimodal_block
from scholarship.domains.retrieval.profile import lexical

# USER CONFIGURATION
ROOT = Path(__file__).resolve().parents[1]
BENCHMARK_PATH = ROOT / "evaluation/rag_benchmark.json"
TOP_K_RECALL = [1, 3, 5]
TOP_M_RERANK = 3
RRF_K = 60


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


def evaluate(benchmark_path: Path = BENCHMARK_PATH) -> dict:
    data = json.loads(benchmark_path.read_text(encoding="utf-8"))

    # Build chunked index with contextualization
    docs: list[dict] = []
    for raw in data["corpus"]:
        block = {
            "kind": raw["kind"],
            "canonical_text": raw["text"],
            "structured_json": {"section_path": raw["section_path"]},
        }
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
                    cand = ranked_idx[: max(TOP_M_RERANK * 2, 5)]
                    ranked_idx = sorted(
                        cand, key=lambda i: (-synthetic_overlap(q["question"], docs[i]["text"]), i)
                    )

            ranked_blocks: list[str] = []
            for i in ranked_idx:
                bid = docs[i]["block_id"]
                if bid not in ranked_blocks:
                    ranked_blocks.append(bid)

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

        results[mode] = {
            **{f"recall@{k}": round(sum(vals) / len(vals), 4) for k, vals in recalls.items()},
            "mrr": round(sum(mrrs) / len(mrrs), 4),
            f"ndcg@{TOP_M_RERANK}": round(sum(ndcgs) / len(ndcgs), 4),
            f"precision@{TOP_M_RERANK}": round(sum(precisions) / len(precisions), 4),
        }
    return results


if __name__ == "__main__":
    print(json.dumps(evaluate(), indent=2, ensure_ascii=False))
