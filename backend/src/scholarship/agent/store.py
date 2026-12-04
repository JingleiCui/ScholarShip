"""Transactional session admission and append-only research assets."""

from dataclasses import replace
from datetime import datetime, timezone
from uuid import UUID, uuid4
import sqlalchemy as sa
from fastapi import HTTPException
from scholarship.infrastructure.database import tenant_transaction
from scholarship.infrastructure.schema import tables as T
from scholarship.domains.runs import emit
from scholarship.domains.deep_parse import version_scope
from scholarship.domains.research import project_selection
from scholarship.domains.retrieval.profile import canonical, digest
from scholarship.models.catalog import configuration
from scholarship.models.routing import require_local
from scholarship.adapters.providers import ContractError
from .schema import sessions, executions, nodes, deliverables, calls, memories, approvals
from .registry import recipe

TERMINAL = {"succeeded", "partially_succeeded", "failed", "cancelled"}


def policy():
    return dict(configuration()["AGENT_WORKBENCH_POLICY"])


def get_root(c, run, lock=False):
    q = sa.select(executions).where(executions.c.id == run)
    row = c.execute(q.with_for_update() if lock else q).mappings().first()
    if not row:
        raise HTTPException(404, "research_task_not_found")
    return dict(row)


def new_session(owner, project, branch_from=None):
    with tenant_transaction(owner) as c:
        if not c.scalar(
            sa.select(T["projects"].c.id).where(T["projects"].c.id == project, T["projects"].c.deleted_at.is_(None))
        ):
            raise HTTPException(404, "project_not_found")
        context = {}
        if branch_from:
            old = (
                c.execute(sa.select(sessions).where(sessions.c.id == branch_from, sessions.c.project_id == project))
                .mappings()
                .first()
            )
            if not old:
                raise HTTPException(404, "session_not_found")
            context = {**old["context"], "branch_from": str(branch_from)}
        return dict(
            c.execute(sessions.insert().values(owner_id=owner, project_id=project, context=context).returning(sessions))
            .mappings()
            .one()
        )


def snapshot_sources(c, owner, project, versions, selection):
    from scholarship.domains.retrieval.indexing import profile_matches

    sources = []
    for vid in sorted(set(versions), key=str):
        v = version_scope(c, vid)
        if v["project_id"] != project:
            raise ContractError("source_outside_project")
        parse = (
            c.execute(
                sa.select(T["document_parses"])
                .where(T["document_parses"].c.version_id == vid, T["document_parses"].c.status == "ready")
                .order_by(
                    (T["document_parses"].c.id == v["active_parse_id"]).desc(),
                    T["document_parses"].c.revision_no.desc(),
                )
                .limit(1)
            )
            .mappings()
            .first()
        )
        if not parse:
            raise ContractError("source_parse_not_ready")
        title = c.scalar(sa.select(T["papers"].c.title).where(T["papers"].c.id == v["paper_id"]))
        source = {
            "version_id": str(vid),
            "parse_id": str(parse["id"]),
            "title": title,
            "parser": parse["parser_name"],
            "generation": None,
        }
        if v["active_index_id"]:
            g = (
                c.execute(
                    sa.select(T["index_generations"]).where(
                        T["index_generations"].c.id == v["active_index_id"],
                        T["index_generations"].c.status == "ready",
                        T["index_generations"].c.parse_id == parse["id"],
                    )
                )
                .mappings()
                .first()
            )
            if g:
                p = (
                    c.execute(sa.select(T["index_profiles"]).where(T["index_profiles"].c.id == g["profile_id"]))
                    .mappings()
                    .one()
                )
                if profile_matches(p, selection, simulated=False):
                    source["generation"] = {
                        k: str(g[k]) for k in ("id", "version_id", "parse_id", "profile_id", "collection_name")
                    }
        sources.append(source)
    return sources


def submit(
    owner,
    project,
    key,
    goal,
    versions,
    session_id=None,
    expected_revision=0,
    constraints=None,
    outputs=None,
    predecessor=None,
    invalidated=None,
):
    if not goal.strip() or len(goal.encode()) > 12000 or not 1 <= len(set(versions)) <= 20:
        raise ContractError("invalid_research_goal_or_sources")
    if not 1 <= len(key) <= 128:
        raise ContractError("invalid_idempotency_key")
    inputs = {
        "goal": goal,
        "version_ids": sorted({str(v) for v in versions}),
        "session_id": str(session_id) if session_id else None,
        "expected_revision": expected_revision,
        "constraints": constraints or {},
        "outputs": outputs or [],
        "predecessor_id": str(predecessor) if predecessor else None,
        "invalidated": invalidated or [],
    }
    request_hash = digest(canonical(inputs))
    # Replay before inspecting mutable model/source settings.
    with tenant_transaction(owner) as c:
        c.execute(sa.select(T["projects"].c.id).where(T["projects"].c.id == project).with_for_update())
        old = (
            c.execute(sa.select(T["runs"]).where(T["runs"].c.project_id == project, T["runs"].c.idempotency_key == key))
            .mappings()
            .first()
        )
        if old:
            if old["request_sha256"] != request_hash:
                raise HTTPException(409, "idempotency_conflict")
            return {
                "id": old["id"],
                "session_id": get_root(c, old["id"])["session_id"],
                "status": old["status"],
                "replayed": True,
            }
    selection = project_selection(owner, project)
    require_local(selection, ("chat",))
    template = recipe(goal, inputs["version_ids"], outputs)
    cfg = policy()
    complex_task = len(template.nodes) > 2
    limits = {
        **cfg["research" if complex_task else "ordinary"],
        **{
            k: cfg[k]
            for k in (
                "node_rounds",
                "repair_rounds",
                "human_wait_hours",
                "context_bytes",
                "recent_turns",
                "memory_bytes",
            )
        },
    }
    selection = replace(selection, max_requests_per_run=limits["model_limit"])
    now = datetime.now(timezone.utc)
    with tenant_transaction(owner) as c:
        # Project lock serializes idempotency and bounded per-owner admission.
        project_row = (
            c.execute(
                sa.select(T["projects"])
                .where(T["projects"].c.id == project, T["projects"].c.deleted_at.is_(None))
                .with_for_update()
            )
            .mappings()
            .first()
        )
        if not project_row:
            raise HTTPException(404, "project_not_found")
        c.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:k,0))"), {"k": "agent-admission:" + str(owner)}
        )
        old = (
            c.execute(sa.select(T["runs"]).where(T["runs"].c.project_id == project, T["runs"].c.idempotency_key == key))
            .mappings()
            .first()
        )
        if old:
            if old["request_sha256"] != request_hash:
                raise HTTPException(409, "idempotency_conflict")
            return {
                "id": old["id"],
                "session_id": get_root(c, old["id"])["session_id"],
                "status": old["status"],
                "replayed": True,
            }
        if not c.scalar(sa.text("SELECT agent_workbench.queue_available()")):
            raise HTTPException(429, "research_queue_full")
        count = c.scalar(sa.select(sa.func.count()).select_from(executions).where(executions.c.state.not_in(TERMINAL)))
        if count >= cfg["queued_per_owner"]:
            raise HTTPException(429, "research_queue_full")
        if session_id:
            session = (
                c.execute(
                    sa.select(sessions)
                    .where(sessions.c.id == session_id, sessions.c.project_id == project)
                    .with_for_update()
                )
                .mappings()
                .first()
            )
            if not session:
                raise HTTPException(404, "session_not_found")
            if session["revision"] != expected_revision:
                raise HTTPException(409, "session_revision_conflict")
        else:
            session = (
                c.execute(sessions.insert().values(owner_id=owner, project_id=project).returning(sessions))
                .mappings()
                .one()
            )
            session_id = session["id"]
        sources = snapshot_sources(c, owner, project, versions, selection)
        remembered = []
        for m in c.execute(
            sa.select(memories)
            .where(memories.c.project_id == project, memories.c.active.is_(True))
            .order_by(memories.c.created_at.desc())
            .limit(20)
        ).mappings():
            if memory_valid(c, m):
                remembered.append(
                    {
                        k: str(m[k]) if k == "id" else m[k]
                        for k in ("id", "kind", "subject", "body", "sources", "revision")
                    }
                )
        rid = uuid4()
        config = {
            "revision": "agent-workbench-v1",
            "agent_protocol": "native-tools-v1",
            "operation": "agent_research",
            "mode": "local_inference",
            "models": selection.snapshot(),
        }
        c.execute(
            T["runs"]
            .insert()
            .values(
                id=rid,
                owner_id=owner,
                project_id=project,
                kind="research_studio",
                status="queued",
                idempotency_key=key,
                request_sha256=request_hash,
                input_json={"arguments": inputs},
                config_json=config,
                input_scope_json={"sources": sources},
                next_event_seq=1,
                event_floor=1,
            )
        )
        context = {
            "template": template.model_dump(mode="json"),
            "session_context": session["context"],
            "invalidated": invalidated or [],
            "session_revision_at_admission": session["revision"] + 1,
        }
        if predecessor:
            previous = (
                c.execute(
                    sa.select(executions)
                    .where(
                        executions.c.id == predecessor,
                        executions.c.project_id == project,
                        executions.c.session_id == session_id,
                    )
                    .with_for_update()
                )
                .mappings()
                .one()
            )
            if previous["state"] in {"waiting_input", "waiting_review"}:
                c.execute(
                    executions.update()
                    .where(executions.c.id == predecessor)
                    .values(
                        state="partially_succeeded", error={"reason": "superseded_by_feedback", "next_run": str(rid)}
                    )
                )
                c.execute(
                    approvals.update()
                    .where(approvals.c.root_id == predecessor, approvals.c.status == "pending")
                    .values(status="rejected", response={"feedback": constraints.get("feedback", "")})
                )
                c.execute(
                    T["runs"]
                    .update()
                    .where(T["runs"].c.id == predecessor)
                    .values(status="partially_succeeded", finished_at=sa.func.now())
                )
        c.execute(
            executions.insert().values(
                id=rid,
                owner_id=owner,
                project_id=project,
                session_id=session_id,
                goal=goal,
                policy=limits,
                sources=sources,
                constraints=constraints or {},
                memory_snapshot=remembered,
                context=context,
                predecessor_id=predecessor,
            )
        )
        c.execute(sessions.update().where(sessions.c.id == session_id).values(revision=sessions.c.revision + 1))
        c.execute(
            T["task_outbox"]
            .insert()
            .values(
                owner_id=owner,
                project_id=project,
                run_id=rid,
                event_key="agent:" + str(rid),
                command="research_studio",
                payload_json={},
                available_at=now,
                delivery_attempts=0,
            )
        )
        emit(
            c,
            rid,
            "queued",
            {"message": "研究目标已保存；按会话顺序分步执行。", "session_id": str(session_id), "sources": len(sources)},
        )
    return {"id": rid, "session_id": session_id, "session_revision": expected_revision + 1, "status": "queued"}


def memory_valid(c, m):
    for s in m["sources"]:
        p = c.scalar(
            sa.select(T["paper_versions"].c.active_parse_id).where(
                T["paper_versions"].c.id == UUID(s["version_id"]), T["paper_versions"].c.deleted_at.is_(None)
            )
        )
        if not p or (s.get("parse_id") and str(p) != s["parse_id"]):
            return False
    return True


def detail(owner, run):
    with tenant_transaction(owner) as c:
        root = get_root(c, run)
        legacy = c.execute(sa.select(T["runs"]).where(T["runs"].c.id == run)).mappings().one()
        ns = [
            dict(r)
            for r in c.execute(
                sa.select(nodes).where(nodes.c.root_id == run).order_by(nodes.c.created_at, nodes.c.key)
            ).mappings()
        ]
        arts = [
            dict(r)
            for r in c.execute(
                sa.select(deliverables).where(deliverables.c.root_id == run).order_by(deliverables.c.created_at)
            ).mappings()
        ]
        receipts = [
            dict(r)
            for r in c.execute(
                sa.select(
                    calls.c.id,
                    calls.c.node_id,
                    calls.c.kind,
                    calls.c.name,
                    calls.c.status,
                    calls.c.usage,
                    calls.c.created_at,
                )
                .where(calls.c.root_id == run)
                .order_by(calls.c.created_at)
            ).mappings()
        ]
        return {
            **root,
            "status": legacy["status"],
            "cancel_requested": bool(legacy["cancel_requested_at"]),
            "nodes": ns,
            "artifacts": arts,
            "calls": receipts,
            "session_revision": c.scalar(sa.select(sessions.c.revision).where(sessions.c.id == root["session_id"])),
            "waiting": [dict(r) for r in c.execute(sa.select(approvals).where(approvals.c.root_id == run)).mappings()],
        }


def history(owner, project):
    with tenant_transaction(owner) as c:
        return [
            dict(r)
            for r in c.execute(
                sa.select(
                    executions.c.id,
                    executions.c.session_id,
                    executions.c.goal,
                    executions.c.state,
                    executions.c.created_at,
                )
                .where(executions.c.project_id == project)
                .order_by(executions.c.created_at.desc())
                .limit(100)
            ).mappings()
        ]


def feedback(owner, run, key, text, constraints=None, keys=None):
    old = detail(owner, run)
    if old["state"] not in TERMINAL | {"waiting_review", "waiting_input"}:
        raise HTTPException(409, "finish_or_cancel_active_research_first")
    ns = {n["key"]: n for n in old["nodes"]}
    affected = set(keys or [k for k, n in ns.items() if n["role"] != "researcher"])
    if not affected.issubset(ns):
        raise HTTPException(422, "unknown_revision_target")
    changed = True
    while changed:
        prior = set(affected)
        affected.update(k for k, n in ns.items() if set(n["dependencies"]) & affected)
        changed = prior != affected
    merged = {**old["constraints"], **(constraints or {}), "feedback": text}
    return submit(
        owner,
        old["project_id"],
        key,
        old["goal"],
        [UUID(s["version_id"]) for s in old["sources"]],
        old["session_id"],
        old["session_revision"],
        merged,
        predecessor=run,
        invalidated=sorted(affected),
    )


def resume(owner, run, answer=None):
    with tenant_transaction(owner) as c:
        r = get_root(c, run, True)
        if r["state"] in {"queued", "running"}:
            return {"id": run, "state": r["state"]}
        if r["state"] not in {"waiting_input"}:
            raise HTTPException(409, "research_resume_requires_explicit_resolution")
        if not answer or not answer.strip():
            raise HTTPException(422, "research_clarification_required")
        pending = (
            c.execute(
                sa.select(approvals)
                .where(approvals.c.root_id == run, approvals.c.status == "pending")
                .with_for_update()
            )
            .mappings()
            .all()
        )
        if any(x["expires_at"] < datetime.now(timezone.utc) for x in pending):
            raise HTTPException(409, "research_wait_expired")
        c.execute(
            approvals.update()
            .where(approvals.c.root_id == run, approvals.c.status == "pending")
            .values(status="answered", response={"answer": answer})
        )
        context = {**r["context"], "clarification": answer}
        c.execute(
            executions.update()
            .where(executions.c.id == run)
            .values(state="queued", context=context, deadline=None, error={})
        )
        c.execute(T["runs"].update().where(T["runs"].c.id == run).values(status="queued", error_json=None))
        c.execute(T["task_outbox"].update().where(T["task_outbox"].c.run_id == run).values(available_at=sa.func.now()))
        emit(c, run, "resumed", {"message": "已保存补充说明，继续待完成节点。"})
    return {"id": run, "state": "queued"}
