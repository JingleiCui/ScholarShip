"""Zero-downtime mtime-cached hot loader for offline-evolved retrieval policy (`evaluation/best_policy.json`)."""

from __future__ import annotations

import json
from pathlib import Path
import re

from scholarship.config import PROJECT_ROOT
from scholarship.domains.retrieval.quality import query_plan

# USER CONFIGURATION
BEST_POLICY_PATH = PROJECT_ROOT / "evaluation/best_policy.json"
ENABLE_HOT_RELOAD = True
DEFAULT_POLICY = {
    "rrf_k": 60,
    "dense_weight": 1.0,
    "bm25_weight": 1.0,
    "rerank_pool": 20,
    "category_arms": {},
}

_VALID_CATEGORIES = {"prose", "formula", "table", "figure", "multi_hop"}
_VALID_ARMS = {"direct", "bilingual_expand", "hyde_local", "step_back"}
_CATEGORY_HINTS = {
    "formula": "equation derivation variable notation mathematical definition",
    "table": "comparison table metrics benchmark results columns",
    "figure": "architecture diagram figure components layers connections",
    "multi_hop": "architecture comparison cross-section synthesis layers mechanism",
    "prose": "method mechanism motivation training optimization",
}

_CACHE: dict[str, tuple[int, int, dict]] = {}


def _sanitize_policy(raw: dict) -> dict:
    rrf_k = raw.get("rrf_k", DEFAULT_POLICY["rrf_k"])
    if not isinstance(rrf_k, int) or isinstance(rrf_k, bool) or not (10 <= rrf_k <= 200):
        rrf_k = DEFAULT_POLICY["rrf_k"]

    def _weight(val, default=1.0) -> float:
        if isinstance(val, (int, float)) and not isinstance(val, bool) and 0.1 <= float(val) <= 5.0:
            return round(float(val), 4)
        return default

    rerank_pool = raw.get("rerank_pool", DEFAULT_POLICY["rerank_pool"])
    if not isinstance(rerank_pool, int) or isinstance(rerank_pool, bool) or not (4 <= rerank_pool <= 40):
        rerank_pool = DEFAULT_POLICY["rerank_pool"]

    arms_raw = raw.get("category_arms")
    category_arms = {}
    if isinstance(arms_raw, dict):
        for k, v in arms_raw.items():
            if k in _VALID_CATEGORIES and v in _VALID_ARMS:
                category_arms[k] = v

    return {
        "rrf_k": rrf_k,
        "dense_weight": _weight(raw.get("dense_weight"), 1.0),
        "bm25_weight": _weight(raw.get("bm25_weight"), 1.0),
        "rerank_pool": rerank_pool,
        "category_arms": category_arms,
    }


def load_best_policy(path: Path | None = None) -> dict:
    """Hot-load `evaluation/best_policy.json` when file mtime/size changes; fallback safely to defaults."""
    if not ENABLE_HOT_RELOAD and path is None:
        return dict(DEFAULT_POLICY)
    target = Path(path or BEST_POLICY_PATH)
    key = str(target)
    try:
        st = target.stat()
    except OSError:
        return dict(DEFAULT_POLICY)
    cached = _CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return dict(cached[2])
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            return dict(DEFAULT_POLICY)
        policy = _sanitize_policy(parsed)
    except (OSError, ValueError, TypeError):
        return dict(DEFAULT_POLICY)
    _CACHE[key] = (st.st_mtime_ns, st.st_size, policy)
    return dict(policy)


def classify_query_category(question: str, *, source_count: int = 1) -> str:
    """Classify online research questions into UCB1 bandit categories."""
    q = question.lower()
    if re.search(r"\bfigure\b|\bdiagram\b|\bheatmap\b|\bchart\b|架构图|流程图|示意图|图\s*\d", q):
        return "figure"
    if re.search(r"\btable\b|\bbleu\b|\bbenchmark\b|对比表|三线表|表格|表\s*\d", q):
        return "table"
    if re.search(r"\bformula\b|\bequation\b|\bsoftmax\b|\bsqrt\b|\bffn\b|\bsin\b|\bcos\b|公式|推导|数学表达", q):
        return "formula"
    if source_count > 1 or re.search(r"\bcompare\b|\bversus\b|\bvs\.?\b|\bdifference\b|对比|异同|跨论文|多篇", q):
        return "multi_hop"
    return "prose"


def apply_online_category_arm(
    question: str,
    base_queries: list[str],
    *,
    category: str,
    policy: dict,
    max_queries: int = 5,
) -> tuple[list[str], str]:
    """Augment query list according to the hot-loaded UCB1 category arm without blocking on external I/O."""
    arm = (policy.get("category_arms") or {}).get(category, "direct")
    queries = list(dict.fromkeys(q.strip() for q in base_queries if q and q.strip()))
    if not queries:
        queries = [question]
    hint = _CATEGORY_HINTS.get(category, "")
    if arm == "bilingual_expand":
        plan = query_plan(question)
        extra = f"{question} {' '.join(plan['queries'][1:2])} {hint}".strip()
        if extra not in queries:
            queries.insert(1, extra[:600])
    elif arm == "hyde_local" and hint:
        extra = f"{question} {hint}".strip()
        if extra not in queries:
            queries.insert(1, extra[:600])
    elif arm == "step_back":
        extra = f"{question} {category} section overview core principle".strip()
        if extra not in queries:
            queries.insert(1, extra[:600])
    return queries[: max(1, max_queries)], arm
