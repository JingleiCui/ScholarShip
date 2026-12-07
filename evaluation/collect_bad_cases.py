"""Bad Case collector and closed-loop benchmark flywheel for ScholarShip."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlalchemy as sa

from scholarship.infrastructure.database import engine, tenant_transaction
from scholarship.infrastructure.schema import tables as T

# USER CONFIGURATION
ROOT = Path(__file__).resolve().parents[1]
BAD_CASES_PATH = ROOT / "evaluation/bad_cases.json"
BENCHMARK_PATH = ROOT / "evaluation/rag_benchmark.json"


def classify_failure(run_row: dict, events: list[dict]) -> str:
    err = run_row.get("error_json") or {}
    code = str(err.get("contract_code") or err.get("code") or "")
    if "timeout" in code:
        return "timeout"
    if "parse" in code or "ocr" in code:
        return "parse_error"
    if "citation" in code or "evidence" in code:
        return "hallucination"
    res = run_row.get("result_json") or {}
    if res.get("insufficient_evidence"):
        return "retrieval_miss"
    if any("rerank" in str(e.get("public_payload") or "") for e in events):
        return "rerank_drop"
    return "unknown_failure"


def collect_bad_cases(*, limit: int = 50) -> list[dict]:
    """Extract anonymized bad cases from PostgreSQL runs/run_events without leaking credentials or owner IDs."""
    cases: list[dict] = []
    with engine("auth").connect() as ac:
        uids = [r[0] for r in ac.execute(sa.select(T["users"].c.id)).fetchall()]

    for uid in uids:
        with tenant_transaction(uid) as conn:
            runs = (
                conn.execute(
                    sa.select(T["runs"])
                    .where(T["runs"].c.kind.in_(["research_qa", "research_studio"]))
                    .order_by(T["runs"].c.created_at.desc())
                    .limit(limit)
                )
                .mappings()
                .all()
            )
            for r in runs:
                res = r.get("result_json") or {}
                is_bad = r["status"] in {"failed", "waiting_user"} or bool(res.get("insufficient_evidence"))
                if not is_bad:
                    continue
                events = (
                    conn.execute(
                        sa.select(T["run_events"])
                        .where(T["run_events"].c.run_id == r["id"])
                        .order_by(T["run_events"].c.seq)
                    )
                    .mappings()
                    .all()
                )
                inp = r.get("input_json") or {}
                question = inp.get("question") or inp.get("arguments", {}).get("operation") or r["kind"]
                cases.append(
                    {
                        "case_id": f"bc-{str(r['id'])[:8]}",
                        "kind": r["kind"],
                        "status": r["status"],
                        "root_cause": classify_failure(dict(r), [dict(e) for e in events]),
                        "question": str(question)[:500],
                        "error": r.get("error_json"),
                        "verified": False,
                    }
                )
    return cases


def append_verified_to_benchmark(
    bad_cases_path: Path = BAD_CASES_PATH, benchmark_path: Path = BENCHMARK_PATH
) -> int:
    """Append human-verified bad cases with gold_block_ids into rag_benchmark.json."""
    if not bad_cases_path.is_file():
        return 0
    bad_cases = json.loads(bad_cases_path.read_text(encoding="utf-8"))
    bench = json.loads(benchmark_path.read_text(encoding="utf-8"))
    existing = {q["id"] for q in bench["queries"]}
    added = 0
    for bc in bad_cases:
        if not bc.get("verified") or bc["case_id"] in existing:
            continue
        bench["queries"].append(
            {
                "id": bc["case_id"],
                "category": bc.get("category", "bad_case"),
                "question": bc["question"],
                "gold_block_ids": bc.get("gold_block_ids", []),
                "reference_answer": bc.get("reference_answer", ""),
            }
        )
        added += 1
    if added:
        benchmark_path.write_text(json.dumps(bench, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return added


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--append", action="store_true", help="Append verified bad cases to rag_benchmark.json")
    args = parser.parse_args()
    if args.append:
        count = append_verified_to_benchmark()
        print(json.dumps({"appended": count}))
    else:
        found = collect_bad_cases()
        BAD_CASES_PATH.write_text(json.dumps(found, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps({"collected": len(found), "output": str(BAD_CASES_PATH)}))
