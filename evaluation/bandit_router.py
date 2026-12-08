"""UCB1 Multi-Armed Bandit strategy router by query category."""

from __future__ import annotations

import math
import httpx

from scholarship.domains.retrieval.quality import query_plan

# USER CONFIGURATION
ARMS = ("direct", "bilingual_expand", "hyde_local", "step_back")
CATEGORIES = ("prose", "formula", "table", "figure", "multi_hop")
EXPLORATION_C = 1.2
OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
LOCAL_MODEL = "qwen3.5:9b"

_CATEGORY_HINTS = {
    "formula": "equation derivation variable notation mathematical definition",
    "table": "comparison table metrics benchmark results columns",
    "figure": "architecture diagram figure components layers connections",
    "multi_hop": "architecture encoder decoder layers heads configuration",
    "prose": "method mechanism motivation training optimization",
}


def apply_strategy(question: str, category: str, arm: str, *, use_local_llm: bool = False) -> str:
    """Transform a query using the selected retrieval strategy arm."""
    if arm == "direct":
        return question
    if arm == "bilingual_expand":
        plan = query_plan(question)
        hint = _CATEGORY_HINTS.get(category, "")
        return f"{question} {' '.join(plan['queries'][1:])} {hint}".strip()
    if arm == "hyde_local":
        if use_local_llm:
            try:
                with httpx.Client(trust_env=False, timeout=12.0) as client:
                    r = client.post(
                        OLLAMA_URL,
                        json={
                            "model": LOCAL_MODEL,
                            "stream": False,
                            "messages": [
                                {
                                    "role": "user",
                                    "content": f"Write one concise 25-word academic sentence answering: {question}",
                                }
                            ],
                        },
                    )
                    r.raise_for_status()
                    return f"{question} {r.json()['message']['content'].strip()[:200]}"
            except Exception:
                pass
        return f"{question} {_CATEGORY_HINTS.get(category, '')}".strip()
    if arm == "step_back":
        return f"{question} {category} section overview core principle".strip()
    return question


class UCB1Router:
    """Maintains per-category UCB1 statistics over retrieval augmentation arms."""

    def __init__(self, arms: tuple[str, ...] = ARMS, c: float = EXPLORATION_C):
        self.arms = arms
        self.c = c
        self.counts: dict[str, dict[str, int]] = {}
        self.values: dict[str, dict[str, float]] = {}

    def _ensure(self, category: str) -> None:
        if category not in self.counts:
            self.counts[category] = {a: 0 for a in self.arms}
            self.values[category] = {a: 0.0 for a in self.arms}

    def select(self, category: str) -> str:
        self._ensure(category)
        counts = self.counts[category]
        for arm in self.arms:
            if counts[arm] == 0:
                return arm
        total = sum(counts.values())
        return max(
            self.arms,
            key=lambda a: self.values[category][a] + self.c * math.sqrt(math.log(total) / counts[a]),
        )

    def update(self, category: str, arm: str, reward: float) -> None:
        self._ensure(category)
        n = self.counts[category][arm] + 1
        self.counts[category][arm] = n
        old = self.values[category][arm]
        self.values[category][arm] = old + (reward - old) / n

    def best_arms(self) -> dict[str, str]:
        return {
            cat: max(self.arms, key=lambda a: (self.values[cat][a], self.counts[cat][a]))
            for cat in self.counts
        }

    def snapshot(self) -> dict:
        return {
            cat: {
                "best_arm": max(self.arms, key=lambda a: self.values[cat][a]),
                "arms": {
                    a: {"pulls": self.counts[cat][a], "mean_reward": round(self.values[cat][a], 4)}
                    for a in self.arms
                },
            }
            for cat in sorted(self.counts)
        }
