"""Bounded retrieval feedback. Unknown calls are never treated as a reason to retry."""

import re
from typing import TypedDict
from uuid import UUID
import psycopg
from psycopg.rows import dict_row
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import StateGraph, START, END
import sqlalchemy as sa
from scholarship.adapters.providers import Evidence, ContractError
from scholarship.config import settings
from scholarship.domains.deep_parse import version_scope
from scholarship.domains.retrieval.indexing import hybrid, call_step, finish_call, block_rows
from scholarship.domains.offline_workflow import validate_selected, persist_answer
from scholarship.domains.retrieval.quality import substantive, query_plan, FACETS
from scholarship.domains.runs import emit
from scholarship.infrastructure.database import tenant_transaction
from scholarship.infrastructure.schema import tables as T


class State(TypedDict, total=False):
    structured: bool
    round: int
    plan: dict
    candidates: list
    trace: list
    usable: bool
    selected: list
    answer: dict
    retry: bool
    timings: dict
    result: dict


def clipped(text, limit):
    return text.encode()[: max(0, limit)].decode("utf-8", errors="ignore")


def parent_context(owner, project, candidates):
    """Replace a child hit with its bounded, exact parent paragraph; never concatenate sources."""
    result, seen = [], set()
    with tenant_transaction(owner) as conn:
        for c in candidates:
            if c["block_id"] in seen:
                continue
            b = (
                conn.execute(
                    sa.select(T["document_blocks"]).where(
                        T["document_blocks"].c.id == UUID(c["block_id"]),
                        T["document_blocks"].c.parse_id == UUID(c["parse_id"]),
                        T["document_blocks"].c.project_id == project,
                    )
                )
                .mappings()
                .one()
            )
            if not substantive(b["canonical_text"], b["kind"]):
                continue
            seen.add(c["block_id"])
            start = max(0, c["block_start"] - 200)
            text = clipped(b["canonical_text"][start:], 1800)
            result.append(
                {
                    **c,
                    "id": f"parent:{c['block_id']}:{start}",
                    "text": text,
                    "block_kind": b["kind"],
                    "block_start": start,
                    "retrieval_mode": "parent_paragraph",
                }
            )
    return result


def section_candidates(owner, project, scope, facets):
    """Scoped section browsing is a source-reading tool, not generated factual evidence."""
    result = []
    for g in scope:
        with tenant_transaction(owner) as conn:
            version_scope(conn, UUID(g["version_id"]))
            valid = conn.scalar(
                sa.select(T["index_generations"].c.id).where(
                    T["index_generations"].c.id == UUID(g["id"]),
                    T["index_generations"].c.project_id == project,
                    T["index_generations"].c.parse_id == UUID(g["parse_id"]),
                    T["index_generations"].c.version_id == UUID(g["version_id"]),
                    T["index_generations"].c.status == "ready",
                )
            )
            if not valid:
                raise ContractError("scope_generation_unavailable")
            rows = block_rows(conn, UUID(g["parse_id"]))
        section, used, references = "", set(), False
        for b in rows:
            text = b["canonical_text"].strip()
            if b["kind"] == "heading":
                section = text
                references = bool(re.search(r"references|bibliography", text, re.I))
                continue
            if references or not substantive(text, b["kind"]):
                continue
            matches = [
                name
                for name, _, _, headings in FACETS
                if name in facets and re.search(headings, section, re.I) and name not in used
            ]
            if not matches and b["page_no"] == 1 and len(text) > 180 and "abstract" not in used:
                matches = ["abstract"]
            if not matches:
                continue
            used.update(matches)
            result.append(
                {
                    "id": "section:" + str(b["id"]),
                    "text": clipped(b["canonical_text"], 1800),
                    "block_id": str(b["id"]),
                    "block_kind": b["kind"],
                    "block_start": 0,
                    "bbox": b["bbox"],
                    "page": b["page_no"],
                    "version_id": g["version_id"],
                    "parse_id": g["parse_id"],
                    "generation_id": g["id"],
                    "retrieval_mode": "section_browse",
                    "facets": matches,
                }
            )
    return result


def run_graph(owner, project, run, row, gateway, *, interrupt_after=None):
    if gateway is None or gateway.selection.snapshot() != row["config_json"]["models"]:
        raise ContractError("workflow_model_snapshot_mismatch")
    policy = row["config_json"]["qa_policy"]
    rounds, maximum, budget = (policy.get(k) for k in ("max_rounds", "max_queries", "context_bytes"))
    if (
        type(rounds) is not int
        or not 1 <= rounds <= 2
        or type(maximum) is not int
        or not 1 <= maximum <= 5
        or type(budget) is not int
        or not 2000 <= budget <= 12000
    ):
        raise ContractError("invalid_qa_policy")
    scope = row["input_scope_json"]["generations"]
    question = row["input_json"]["question"]
    contextual = row["input_json"].get("query_context", question)
    with tenant_transaction(owner) as conn:
        dimensions = conn.scalar(
            sa.select(T["index_profiles"].c.dimensions).where(T["index_profiles"].c.id == UUID(scope[0]["profile_id"]))
        )

    import time
    from scholarship.domains.observability import extract_ttft_ms, normalize_timings, record_run_telemetry

    t_e2e_start = time.perf_counter()

    def event(message):
        with tenant_transaction(owner) as conn:
            emit(conn, run, "progress", {"message": message})

    def invoke(key, role, operation, args):
        from dataclasses import asdict

        hashed = {**args, "evidence": [asdict(e) for e in args["evidence"]]} if "evidence" in args else args
        step = call_step(owner, project, run, key, hashed)
        t_call = time.perf_counter()
        reply = gateway.invoke(key, role, operation, args)
        call_ms = (time.perf_counter() - t_call) * 1000.0
        finish_call(
            owner,
            step,
            {
                "result": reply["value"],
                "usage": reply["usage"],
                "simulated": reply["simulated"],
                "model": reply["requested_model"],
            },
        )
        return reply["value"], call_ms, reply

    def plan(state):
        event("正在拆解研究问题，规划跨语言检索与原文章节阅读。")
        from scholarship.domains.retrieval.structured import author_evidence, table_comparison_evidence

        structured = author_evidence(owner, project, scope, question) or table_comparison_evidence(
            owner, project, scope, question
        )
        if structured:
            return {
                "structured": True,
                "answer": structured["answer"],
                "selected": structured["selected"],
                "trace": structured["trace"],
            }
        from scholarship.domains.retrieval.policy_loader import (
            apply_online_category_arm,
            classify_query_category,
            load_best_policy,
        )

        hot_policy = load_best_policy()
        q_category = classify_query_category(question, source_count=len(scope))
        value = query_plan(contextual)
        augmented_queries, selected_arm = apply_online_category_arm(
            contextual,
            value["queries"],
            category=q_category,
            policy=hot_policy,
            max_queries=maximum,
        )
        value = {**value, "queries": augmented_queries, "category": q_category, "arm": selected_arm}
        return {
            "round": 0,
            "plan": value,
            "trace": [
                {
                    "method": "query_plan",
                    "facets": value["facets"],
                    "queries": value["queries"],
                    "category": q_category,
                    "bandit_arm": selected_arm,
                    "hot_policy": {
                        "rrf_k": hot_policy["rrf_k"],
                        "dense_weight": hot_policy["dense_weight"],
                        "bm25_weight": hot_policy["bm25_weight"],
                        "rerank_pool": hot_policy["rerank_pool"],
                    },
                    "planner": "explicit_research_vocabulary_plus_hot_policy",
                }
            ],
        }

    def retrieve(state):
        n = state["round"]
        event(f"第 {n + 1}/{rounds} 轮：跨语言检索正文，并读取相邻段落。")
        queries = state["plan"]["queries"][:maximum]
        vectors, emb_ms, _ = invoke(
            f"query_embedding:{n}",
            "embedding",
            "embed",
            {"texts": queries, "input_kind": "query", "expected_dimensions": dimensions},
        )
        groups, traces = [], []
        qd_ms = 0.0
        for query, vector in zip(queries, vectors, strict=True):
            r = hybrid(owner, project, scope, query, vector, substantive_only=True)
            groups.append(r["candidates"])
            traces.append({"query": query, "retrieval": r["trace"]})
            qd_ms += float(r.get("qdrant_ms") or 0.0)
        found = [group[i] for i in range(20) for group in groups if i < len(group)]
        expanded = parent_context(owner, project, found)
        sections = (
            section_candidates(owner, project, scope, state["plan"]["facets"] or ["problem", "method", "experiment"])
            if n or len(state["plan"]["facets"]) >= 2
            else []
        )
        # Each query gets a fair share; duplicate parent blocks carry no extra weight.
        unique = {}
        for item in [*sections, *expanded]:
            unique.setdefault(item["block_id"], item)
        candidates = list(unique.values())[:20]
        validate_selected(owner, project, candidates)
        prev_t = dict(state.get("timings") or {})
        prev_t["embed_ms"] = round(prev_t.get("embed_ms", 0.0) + emb_ms, 3)
        prev_t["qdrant_ms"] = round(prev_t.get("qdrant_ms", 0.0) + qd_ms, 3)
        return {
            "candidates": candidates,
            "timings": prev_t,
            "trace": [
                *state["trace"],
                {
                    "method": "retrieval_round",
                    "round": n + 1,
                    "queries": traces,
                    "substantive_parents": len(expanded),
                    "section_blocks": len(sections),
                    "candidate_count": len(candidates),
                    "embed_ms": round(emb_ms, 3),
                    "qdrant_ms": round(qd_ms, 3),
                },
            ],
        }

    def assess(state):
        count = len(state["candidates"])
        needed = min(3, max(1, len(state["plan"]["facets"])))
        usable = count >= needed
        return {
            "usable": usable,
            "trace": [
                *state["trace"],
                {
                    "method": "evidence_quality_gate",
                    "round": state["round"] + 1,
                    "substantive_blocks": count,
                    "minimum_diverse_blocks": needed,
                    "passed": usable,
                    "semantic_sufficiency_verified": False,
                },
            ],
        }

    def rank(state):
        docs = state["candidates"]
        if not docs:
            return {"selected": []}
        event("正在重排正文证据，控制章节覆盖与上下文长度。")
        ranked, rrk_ms, _ = invoke(
            f"rerank:{state['round']}",
            "rerank",
            "rank",
            {"query": question, "documents": [d["text"] for d in docs], "top_n": min(8, len(docs))},
        )
        ranked_docs = [docs[r["index"]] for r in ranked]
        # Broad questions retain actual section evidence rather than eight variants of one abstract.
        anchors = [d for d in docs if d.get("facets")] if len(state["plan"]["facets"]) >= 2 else []
        selected, seen, used = [], set(), 0
        for d in [*anchors, *ranked_docs]:
            if d["block_id"] in seen or len(selected) >= 8:
                continue
            text = clipped(d["text"], budget - used) if used < budget else ""
            if not substantive(text, d.get("block_kind", "paragraph")):
                continue
            selected.append({**d, "text": text})
            seen.add(d["block_id"])
            used += len(text.encode())
        prev_t = dict(state.get("timings") or {})
        prev_t["rerank_ms"] = round(prev_t.get("rerank_ms", 0.0) + rrk_ms, 3)
        return {"selected": selected, "timings": prev_t}

    def _load_visual_evidence(selected):
        if getattr(gateway, "simulated", True):
            return []
        from pathlib import Path
        from scholarship.domains.retrieval.indexing import load_high_confidence_figures
        from scholarship.domains.retrieval.profile import digest
        from scholarship.models.figure_contract import MAX_IMAGE_BYTES, image_data

        visual = []
        root_dir = (Path(settings().scholar_data_dir) / "files").resolve()
        with tenant_transaction(owner) as conn:
            fig_cache: dict[str, dict] = {}
            for d in selected:
                b = (
                    conn.execute(
                        sa.select(T["document_blocks"])
                        .where(
                            T["document_blocks"].c.id == UUID(d["block_id"]),
                            T["document_blocks"].c.parse_id == UUID(d["parse_id"]),
                            T["document_blocks"].c.project_id == project,
                        )
                    )
                    .mappings()
                    .first()
                )
                if not b or b["kind"] != "figure" or not b["asset_file_id"]:
                    continue
                f = (
                    conn.execute(
                        sa.select(T["file_objects"]).where(
                            T["file_objects"].c.id == b["asset_file_id"], T["file_objects"].c.state == "ready"
                        )
                    )
                    .mappings()
                    .first()
                )
                if not f or f["byte_size"] > MAX_IMAGE_BYTES:
                    continue
                path = (root_dir / f["storage_key"]).resolve()
                if not path.is_relative_to(root_dir) or not path.is_file() or path.stat().st_size != f["byte_size"]:
                    continue
                raw = path.read_bytes()
                if digest(raw) != f["sha256"]:
                    continue
                pid_str = str(d["parse_id"])
                if pid_str not in fig_cache:
                    fig_cache[pid_str] = load_high_confidence_figures(conn, UUID(pid_str))
                desc = fig_cache[pid_str].get(str(d["block_id"])) or {}
                try:
                    data_url = image_data(raw, f["mime_type"])
                except ContractError:
                    continue
                visual.append(
                    {
                        "evidence_id": d["id"],
                        "block_id": str(d["block_id"]),
                        "page": d["page"],
                        "image_data_url": data_url,
                        "vlm_summary": desc.get("summary", ""),
                        "visible_labels": desc.get("visible_text", [])[:20],
                    }
                )
                if len(visual) >= 2:
                    break
        return visual

    def answer(state):
        selected = state["selected"]
        validate_selected(owner, project, selected)
        if not selected:
            return {
                "answer": {
                    "answer": "当前索引未提供可核验的正文证据，请检查解析与索引质量。",
                    "claims": [],
                    "insufficient_evidence": True,
                }
            }
        visual_evidence = _load_visual_evidence(selected)
        if visual_evidence:
            event(f"命中 {len(visual_evidence)} 张原图证据，正在结合原图视觉信息与正文生成带引用的回答。")
        else:
            event("正在依据正文生成带引用的回答；不支持的部分应明确说明。")
        answer_args = {
            "question": question,
            "evidence": [Evidence(d["id"], d["text"], d["page"]) for d in selected],
            "citation_mode": "quote_id_v2"
            if row["config_json"]["answer_contract"] == "quote-menu-v2"
            else "quote_id",
        }
        if visual_evidence:
            answer_args["visual_evidence"] = visual_evidence
        value, ans_ms, ans_receipt = invoke(
            f"answer:{state['round']}",
            "chat",
            "answer",
            answer_args,
        )
        gw_timings = getattr(gateway, "call_timings", None) or []
        ttft_ms = (
            float(gw_timings[-1]["ttft_ms"])
            if gw_timings and gw_timings[-1].get("role") == "chat"
            else extract_ttft_ms(None, float(ans_receipt.get("elapsed_ms") or ans_ms))[0]
        )
        prev_t = dict(state.get("timings") or {})
        prev_t["llm_ttft_ms"] = round(ttft_ms, 3)
        next_trace = list(state.get("trace", []))
        if visual_evidence:
            next_trace.append(
                {
                    "method": "multimodal_figure_grounding",
                    "round": state["round"] + 1,
                    "figure_blocks": [v["block_id"] for v in visual_evidence],
                    "images_attached": len(visual_evidence),
                }
            )
        return {"answer": value, "trace": next_trace, "timings": prev_t}

    def judge(state):
        retry = bool(state["answer"]["insufficient_evidence"] and state["round"] + 1 < rounds)
        return {
            "retry": retry,
            "trace": [
                *state["trace"],
                {
                    "method": "answer_feedback",
                    "round": state["round"] + 1,
                    "insufficient_evidence": state["answer"]["insufficient_evidence"],
                    "repair_requested": retry,
                },
            ],
        }

    def repair(state):
        event("当前证据覆盖不足，改用章节阅读与更聚焦的英文检索；最多修正一轮。")
        plan = dict(state["plan"])
        expanded = plan["queries"][1:] or ["abstract introduction proposed method experimental evaluation results"]
        plan["queries"] = expanded[:maximum]
        return {"round": state["round"] + 1, "plan": plan, "retry": False}

    def publish(state):
        from scholarship.domains.cancellation import check_cancelled

        check_cancelled(owner, run)
        final_timings = normalize_timings(
            {
                **(state.get("timings") or {}),
                "e2e_ms": (time.perf_counter() - t_e2e_start) * 1000.0,
            }
        )
        persisted = persist_answer(owner, project, run, question, state["answer"], state["selected"], state["trace"])
        record_run_telemetry(owner, run, final_timings, operation="research_qa")
        return {"result": {**persisted, "telemetry_ms": final_timings}}

    with psycopg.connect(
        settings().dsn("checkpoint"),
        autocommit=True,
        row_factory=dict_row,
        prepare_threshold=0,
        options="-c search_path=agent",
    ) as conn:
        builder = StateGraph(State)
        for name, node in [
            ("plan", plan),
            ("retrieve", retrieve),
            ("assess", assess),
            ("rank", rank),
            ("answer", answer),
            ("judge", judge),
            ("repair", repair),
            ("publish", publish),
        ]:
            builder.add_node(name, node)
        builder.add_edge(START, "plan")
        builder.add_conditional_edges("plan", lambda s: "publish" if s.get("structured") else "retrieve")
        builder.add_edge("retrieve", "assess")
        builder.add_conditional_edges(
            "assess", lambda s: "repair" if not s["usable"] and s["round"] + 1 < rounds else "rank"
        )
        builder.add_edge("rank", "answer")
        builder.add_edge("answer", "judge")
        builder.add_conditional_edges("judge", lambda s: "repair" if s["retry"] else "publish")
        builder.add_edge("repair", "retrieve")
        builder.add_edge("publish", END)
        graph = builder.compile(checkpointer=PostgresSaver(conn), interrupt_after=interrupt_after)
        cfg = {"configurable": {"thread_id": f"adaptive:{owner}:{run}"}}
        previous = graph.get_state(cfg)
        if previous.values.get("result") and not previous.next:
            return previous.values["result"]
        value = graph.invoke(None if previous.next else {}, cfg, durability="sync")
        return value.get("result")
