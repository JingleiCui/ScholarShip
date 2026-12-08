"""Three-layer hybrid conversation memory (L0 recent turns, L1 rolling summary, L2 semantic episodic recall)."""

from __future__ import annotations

import json
import math
import httpx

from scholarship.adapters.synthetic import vector as synthetic_vector

# USER CONFIGURATION
OLLAMA_CHAT_URL = "http://127.0.0.1:11434/api/chat"
OLLAMA_EMBED_URL = "http://127.0.0.1:11434/api/embed"
LOCAL_CHAT_MODEL = "qwen3.5:9b"
LOCAL_EMBED_MODEL = "qwen3-embedding:0.6b"


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


def _embed_text(text: str, *, use_local_embedding: bool = False) -> list[float]:
    if use_local_embedding:
        try:
            with httpx.Client(trust_env=False, timeout=5.0) as client:
                r = client.post(OLLAMA_EMBED_URL, json={"model": LOCAL_EMBED_MODEL, "input": text})
                r.raise_for_status()
                vecs = r.json().get("embeddings") or []
                if vecs:
                    return vecs[0]
        except Exception:
            pass
    return synthetic_vector(text)


def compress_rolling_summary(
    turns: list[dict], *, recent_turns: int = 4, use_local_llm: bool = False, max_bytes: int = 1200
) -> dict:
    """L0 + L1: keep recent_turns verbatim and compress older turns into a structured rolling summary."""
    if len(turns) <= recent_turns:
        return {"recent": list(turns), "rolling_summary": ""}

    older = turns[:-recent_turns]
    recent = turns[-recent_turns:]

    if use_local_llm:
        transcript = "\n".join(f"{t.get('role', 'user')}: {str(t.get('content', ''))[:300]}" for t in older[-12:])
        try:
            with httpx.Client(trust_env=False, timeout=15.0) as client:
                resp = client.post(
                    OLLAMA_CHAT_URL,
                    json={
                        "model": LOCAL_CHAT_MODEL,
                        "stream": False,
                        "messages": [
                            {
                                "role": "user",
                                "content": (
                                    "Summarize the key research goals, constraints, and verified findings "
                                    f"from these earlier turns in <= 80 words:\n{transcript}"
                                ),
                            }
                        ],
                    },
                )
                resp.raise_for_status()
                summary = resp.json()["message"]["content"].strip()
                return {"recent": recent, "rolling_summary": summary.encode()[:max_bytes].decode("utf-8", "ignore")}
        except Exception:
            pass

    # Deterministic extractive fallback for offline/unit-test execution
    snippets = []
    for t in older:
        content = str(t.get("content", "")).strip()
        if content:
            snippets.append(f"[{t.get('role', 'user')}] {content[:140]}")
    joined = " | ".join(snippets)
    return {"recent": recent, "rolling_summary": joined.encode()[:max_bytes].decode("utf-8", "ignore")}


class EpisodicMemoryStore:
    """L2: semantic recall of verified past Q&A conclusions and query-expansion lessons."""

    def __init__(self, *, use_local_embedding: bool = False):
        self.use_local_embedding = use_local_embedding
        self._items: list[dict] = []

    def add(self, *, query: str, conclusion: str, rewrites: list[str] | None = None, score: float = 1.0) -> None:
        text = f"{query}\n{conclusion}\n{' '.join(rewrites or [])}"
        self._items.append(
            {
                "query": query,
                "conclusion": conclusion,
                "rewrites": rewrites or [],
                "score": score,
                "vector": _embed_text(text, use_local_embedding=self.use_local_embedding),
            }
        )

    def recall(self, query: str, *, top_k: int = 3, min_similarity: float = 0.15) -> list[dict]:
        if not self._items or not query.strip():
            return []
        q_vec = _embed_text(query, use_local_embedding=self.use_local_embedding)
        scored = []
        for item in self._items:
            sim = _cosine(q_vec, item["vector"])
            if sim >= min_similarity:
                scored.append((sim * item["score"], sim, item))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [
            {
                "query": it["query"],
                "conclusion": it["conclusion"],
                "rewrites": it["rewrites"],
                "similarity": round(sim, 4),
            }
            for _, sim, it in scored[:top_k]
        ]


def hybrid_memory_view(root: dict, *, episodic_store: EpisodicMemoryStore | None = None) -> dict:
    """Assemble L0+L1 rolling summary and L2 semantic episodic recall within bounded budget."""
    session_ctx = dict(root.get("context", {}).get("session_context") or {})
    turns = session_ctx.get("turns") or []
    recent_limit = int(root.get("policy", {}).get("recent_turns", 4))
    compressed = compress_rolling_summary(turns, recent_turns=recent_limit)

    episodes = []
    if episodic_store is not None:
        episodes = episodic_store.recall(root.get("goal", ""), top_k=3)
    else:
        raw_eps = session_ctx.get("episodes") or []
        if raw_eps:
            store = EpisodicMemoryStore(use_local_embedding=False)
            for ep in raw_eps:
                store.add(
                    query=ep.get("query", ""),
                    conclusion=ep.get("conclusion", ""),
                    rewrites=ep.get("rewrites"),
                    score=float(ep.get("score", 1.0)),
                )
            episodes = store.recall(root.get("goal", ""), top_k=3)

    payload = {
        "rolling_summary": compressed["rolling_summary"],
        "recent_turns": compressed["recent"],
        "episodic_recall": episodes,
    }
    limit = int(root.get("policy", {}).get("memory_bytes", 3000))
    if len(json.dumps(payload, ensure_ascii=False).encode()) > limit:
        payload["episodic_recall"] = episodes[:1]
    return payload
