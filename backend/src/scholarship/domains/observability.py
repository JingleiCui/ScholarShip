"""Fine-grained stage latency telemetry (`parse_ms`, `embed_ms`, `qdrant_ms`, `rerank_ms`, `llm_ttft_ms`, `e2e_ms`) and project-level observability analytics."""

from __future__ import annotations

import math
from uuid import UUID
import sqlalchemy as sa

from scholarship.domains.runs import emit
from scholarship.infrastructure.database import tenant_transaction
from scholarship.infrastructure.schema import tables as T

# USER CONFIGURATION
STAGE_KEYS = ("parse_ms", "embed_ms", "qdrant_ms", "rerank_ms", "llm_ttft_ms", "e2e_ms")
DEFAULT_RECENT_RUN_LIMIT = 20
MAX_AGGREGATION_RUNS = 200


def normalize_timings(raw: dict | None) -> dict[str, float]:
    src = raw or {}
    out: dict[str, float] = {}
    for key in STAGE_KEYS:
        val = src.get(key, 0.0)
        try:
            fval = float(val)
            if not math.isfinite(fval) or fval < 0.0:
                fval = 0.0
        except (TypeError, ValueError):
            fval = 0.0
        out[key] = round(fval, 3)
    return out


def extract_ttft_ms(raw_response: dict | None, elapsed_ms: float) -> tuple[float, str]:
    """Extract Time-To-First-Token (ms) from Ollama `prompt_eval_duration` (ns) or fall back cleanly."""
    if isinstance(raw_response, dict):
        prompt_ns = raw_response.get("prompt_eval_duration")
        load_ns = raw_response.get("load_duration") or 0
        eval_ns = raw_response.get("eval_duration")
        if isinstance(prompt_ns, (int, float)) and prompt_ns > 0:
            ttft = prompt_ns / 1_000_000.0
            # Include cold load overhead only if total elapsed reflects it, bounded by elapsed_ms
            if isinstance(eval_ns, (int, float)) and elapsed_ms > 0:
                non_gen = max(ttft, elapsed_ms - (eval_ns / 1_000_000.0))
                return round(min(float(elapsed_ms), non_gen), 3), "ollama_prompt_eval_ns"
            if isinstance(load_ns, (int, float)) and load_ns > 0 and elapsed_ms > ttft:
                return round(min(float(elapsed_ms), ttft + load_ns / 1_000_000.0), 3), "ollama_prompt_eval_ns"
            return round(min(float(elapsed_ms), ttft) if elapsed_ms > 0 else ttft, 3), "ollama_prompt_eval_ns"
    return round(max(0.0, float(elapsed_ms)), 3), "non_streaming_elapsed"


def record_run_telemetry(
    owner: UUID,
    run_id: UUID,
    timings: dict,
    *,
    operation: str,
    extra: dict | None = None,
) -> dict[str, float]:
    """Append a `telemetry` event to `run_events` and merge `telemetry_ms` into `runs.result_json` if present."""
    normalized = normalize_timings(timings)
    payload = {
        "stage": "telemetry",
        "operation": operation,
        "timings_ms": normalized,
        **(extra or {}),
    }
    with tenant_transaction(owner) as conn:
        row = (
            conn.execute(sa.select(T["runs"].c.id, T["runs"].c.result_json).where(T["runs"].c.id == run_id).with_for_update())
            .mappings()
            .first()
        )
        if not row:
            return normalized
        emit(conn, run_id, "telemetry", payload)
        if isinstance(row["result_json"], dict):
            updated = {**row["result_json"], "telemetry_ms": normalized}
            conn.execute(T["runs"].update().where(T["runs"].c.id == run_id).values(result_json=updated))
    return normalized


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))
    return round(ordered[idx], 3)


def project_observability_summary(owner: UUID, project_id: UUID, *, limit: int = MAX_AGGREGATION_RUNS) -> dict:
    """Compute tenant-isolated stage latency distributions (Avg/P50/P95/Max), bottlenecks, and recent traces."""
    from fastapi import HTTPException
    from scholarship.domains.retrieval.policy_loader import load_best_policy

    bounded_limit = max(1, min(500, int(limit)))
    with tenant_transaction(owner) as conn:
        exists = conn.scalar(
            sa.select(T["projects"].c.id).where(
                T["projects"].c.id == project_id, T["projects"].c.deleted_at.is_(None)
            )
        )
        if not exists:
            raise HTTPException(404, "project_not_found")

        run_rows = (
            conn.execute(
                sa.select(
                    T["runs"].c.id,
                    T["runs"].c.kind,
                    T["runs"].c.status,
                    T["runs"].c.config_json,
                    T["runs"].c.result_json,
                    T["runs"].c.created_at,
                    T["runs"].c.finished_at,
                )
                .where(T["runs"].c.project_id == project_id)
                .order_by(T["runs"].c.created_at.desc())
                .limit(bounded_limit)
            )
            .mappings()
            .all()
        )

        telemetry_events = (
            conn.execute(
                sa.select(
                    T["run_events"].c.run_id,
                    T["run_events"].c.seq,
                    T["run_events"].c.public_payload,
                    T["run_events"].c.created_at,
                )
                .where(
                    T["run_events"].c.project_id == project_id,
                    T["run_events"].c.event_type == "telemetry",
                )
                .order_by(T["run_events"].c.created_at.desc(), T["run_events"].c.seq.desc())
                .limit(bounded_limit)
            )
            .mappings()
            .all()
        )

    event_by_run: dict[str, dict] = {}
    for ev in telemetry_events:
        rid = str(ev["run_id"])
        if rid not in event_by_run:
            event_by_run[rid] = ev["public_payload"] or {}

    stage_samples: dict[str, list[float]] = {k: [] for k in STAGE_KEYS}
    status_counts: dict[str, int] = {}
    kind_counts: dict[str, int] = {}
    recent_traces: list[dict] = []

    for r in run_rows:
        rid = str(r["id"])
        status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1
        op = (r["config_json"] or {}).get("operation") or r["kind"]
        kind_counts[op] = kind_counts.get(op, 0) + 1

        res = r["result_json"] if isinstance(r["result_json"], dict) else {}
        ev_payload = event_by_run.get(rid) or {}
        timings_raw = res.get("telemetry_ms") or ev_payload.get("timings_ms")
        if not isinstance(timings_raw, dict):
            # Fallback wall-clock e2e_ms for historical completed runs predating telemetry events
            if r["created_at"] and r["finished_at"]:
                wall_ms = max(0.0, (r["finished_at"] - r["created_at"]).total_seconds() * 1000.0)
                if wall_ms > 0:
                    stage_samples["e2e_ms"].append(round(wall_ms, 3))
            continue

        norm = normalize_timings(timings_raw)
        for k in STAGE_KEYS:
            if norm[k] > 0.0:
                stage_samples[k].append(norm[k])
        if len(recent_traces) < DEFAULT_RECENT_RUN_LIMIT:
            recent_traces.append(
                {
                    "run_id": rid,
                    "kind": r["kind"],
                    "operation": op,
                    "status": r["status"],
                    "timings_ms": norm,
                    "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                }
            )

    stage_stats: dict[str, dict] = {}
    for k in STAGE_KEYS:
        vals = stage_samples[k]
        stage_stats[k] = {
            "samples": len(vals),
            "avg_ms": round(sum(vals) / len(vals), 3) if vals else 0.0,
            "p50_ms": _percentile(vals, 0.50),
            "p95_ms": _percentile(vals, 0.95),
            "max_ms": round(max(vals), 3) if vals else 0.0,
        }

    sub_stages = [k for k in STAGE_KEYS if k != "e2e_ms" and stage_stats[k]["samples"] > 0]
    bottleneck = max(sub_stages, key=lambda k: stage_stats[k]["p95_ms"]) if sub_stages else None

    return {
        "project_id": str(project_id),
        "inspected_runs": len(run_rows),
        "telemetry_runs": len(recent_traces),
        "status_breakdown": status_counts,
        "operation_breakdown": kind_counts,
        "stages": stage_stats,
        "bottleneck_stage": bottleneck,
        "active_retrieval_policy": load_best_policy(),
        "recent_traces": recent_traces,
    }
