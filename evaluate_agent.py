"""Offline comparison of reviewed receipts; this script never dispatches models."""

from pathlib import Path
import json
from statistics import mean

# USER CONFIGURATION: edit these paths, then run from the IDE.
ROOT = Path(__file__).resolve().parent
SCENARIOS = ROOT / "evaluation/agent/scenarios.jsonl"
REVIEWED_RESULTS = ROOT / "var/evaluation/agent-reviewed-results.jsonl"
REPORT = ROOT / "var/reports/agent-evaluation.json"
ARMS = ("direct_model", "legacy_workflow", "agent_workbench")
METRICS = (
    "task_success",
    "evidence_recall_20",
    "claim_support",
    "citation_correctness",
    "repair_gain",
    "invalid_tool_calls",
    "human_interventions",
    "recovery_success",
    "queue_seconds",
    "execution_seconds",
    "actual_tokens",
    "request_count",
)


def main():
    cases = {c["id"]: c for c in map(json.loads, SCENARIOS.read_text().splitlines())}
    rows = list(map(json.loads, REVIEWED_RESULTS.read_text().splitlines())) if REVIEWED_RESULTS.exists() else []
    seen = set()
    for r in rows:
        identity = (r["case_id"], r["arm"])
        if identity in seen or r["case_id"] not in cases or r["arm"] not in ARMS:
            raise ValueError("invalid or duplicate evaluation receipt")
        if (
            not r.get("reviewer")
            or not r.get("source_manifest")
            or not r.get("model_snapshot")
            or not r.get("budget_snapshot")
        ):
            raise ValueError("review and comparable input snapshots required")
        seen.add(identity)
    result = {
        "scope": "reviewed recorded receipts only; missing results are not zero scores",
        "case_count": len(cases),
        "reviewed_count": len(rows),
        "arms": {},
    }
    for arm in ARMS:
        result["arms"][arm] = {}
        for split in ("development", "heldout"):
            selected = [r for r in rows if r["arm"] == arm and cases[r["case_id"]]["split"] == split]
            result["arms"][arm][split] = {
                "n": len(selected),
                "metrics": {
                    m: mean([r[m] for r in selected if isinstance(r.get(m), (int, float))])
                    if any(isinstance(r.get(m), (int, float)) for r in selected)
                    else None
                    for m in METRICS
                },
            }
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print("Offline evaluation saved:", REPORT)


if __name__ == "__main__":
    main()
