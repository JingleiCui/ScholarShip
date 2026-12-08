"""Research workbench APIs, same tenant and CSRF boundary as existing tools."""

from typing import Literal
from uuid import UUID
import sqlalchemy as sa
from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field, ConfigDict
from scholarship.api.auth import Identity, identity
from scholarship.api.offline import demo_actor
from scholarship.adapters.providers import ContractError, ExternalDisabled
from scholarship.infrastructure.database import tenant_transaction
from scholarship.domains.retrieval.profile import canonical
from scholarship.infrastructure.schema import tables as T
from scholarship.agent import store
from scholarship.agent.schema import executions, deliverables, memories

router = APIRouter(prefix="/agent")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SessionRequest(Strict):
    project_id: UUID
    branch_from: UUID | None = None


class RunRequest(Strict):
    project_id: UUID
    goal: str = Field(min_length=1, max_length=3000)
    version_ids: list[UUID] = Field(min_length=1, max_length=20)
    session_id: UUID | None = None
    expected_revision: int = Field(default=0, ge=0)
    constraints: dict = Field(default_factory=dict)
    outputs: list[
        Literal["report", "proposal", "hypotheses", "experiment_plan", "architecture", "reproduction_plan"]
    ] = Field(default_factory=list, max_length=6)


class Feedback(Strict):
    text: str = Field(min_length=1, max_length=3000)
    constraints: dict = Field(default_factory=dict)
    affected_nodes: list[str] = Field(default_factory=list, max_length=40)


class Resume(Strict):
    answer: str = Field(min_length=1, max_length=3000)


class Memory(Strict):
    project_id: UUID
    kind: Literal["preference", "research_note"] = "preference"
    subject: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1, max_length=2000)
    sources: list[dict] = Field(default_factory=list, max_length=20)
    previous_id: UUID | None = None
    expected_revision: int = Field(default=0, ge=0)
    confirmed: Literal[True]


def translate_error(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ExternalDisabled:
        raise HTTPException(409, "当前工作台需要已启用的本地模型；云端额度不因新功能自动开放。") from None
    except ContractError as e:
        raise HTTPException(409, str(e)) from None


def artifact(owner, aid):
    with tenant_transaction(owner) as c:
        a = c.execute(sa.select(deliverables).where(deliverables.c.id == aid)).mappings().first()
        if not a:
            raise HTTPException(404, "artifact_not_found")
        return dict(a)


@router.get("/capabilities")
def capabilities(user: Identity = Depends(identity)):
    from scholarship.agent.registry import REGISTRY

    return [
        {
            "id": v.id,
            "version": v.version,
            "role": v.role,
            "output": v.output,
            "input_schema": {"source_ids": "authorized version IDs", "question": "optional research subquestion"},
            "output_schema": "research-output-v1",
            "preconditions": ["ready_parse", "authorized_sources"],
            "tools": v.tools,
            "cacheable": v.cacheable,
            "validator": "exact_source_spans_and_scoped_review",
        }
        for v in REGISTRY.values()
    ]


@router.post("/sessions", status_code=201)
def session(body: SessionRequest, user: Identity = Depends(demo_actor)):
    return store.new_session(user.user_id, body.project_id, body.branch_from)


@router.post("/runs", status_code=202)
def run(
    body: RunRequest, user: Identity = Depends(demo_actor), idempotency_key: str = Header(min_length=1, max_length=128)
):
    if len(canonical(body.constraints).encode()) > 6000:
        raise HTTPException(422, "constraints_too_large")
    return translate_error(
        store.submit,
        user.user_id,
        body.project_id,
        idempotency_key,
        body.goal,
        body.version_ids,
        body.session_id,
        body.expected_revision,
        body.constraints,
        body.outputs,
    )


@router.get("/projects/{project_id}/runs")
def history(project_id: UUID, user: Identity = Depends(identity)):
    return store.history(user.user_id, project_id)


@router.get("/runs/{run_id}")
def detail(run_id: UUID, user: Identity = Depends(identity)):
    with tenant_transaction(user.user_id) as c:
        if not c.scalar(sa.select(executions.c.id).where(executions.c.id == run_id)):
            raise HTTPException(404, "research_run_not_found")
    return store.detail(user.user_id, run_id)


@router.post("/runs/{run_id}/feedback", status_code=202)
def feedback(
    run_id: UUID,
    body: Feedback,
    user: Identity = Depends(demo_actor),
    idempotency_key: str = Header(min_length=1, max_length=128),
):
    old = detail(run_id, user)
    if not set(body.affected_nodes) <= {n["key"] for n in old["nodes"]}:
        raise HTTPException(422, "unknown_affected_node")
    if len(canonical(body.constraints).encode()) > 6000:
        raise HTTPException(422, "constraints_too_large")
    return translate_error(
        store.feedback, user.user_id, run_id, idempotency_key, body.text, body.constraints, body.affected_nodes
    )


@router.post("/runs/{run_id}/resume")
def resume(run_id: UUID, body: Resume, user: Identity = Depends(demo_actor)):
    detail(run_id, user)
    return store.resume(user.user_id, run_id, body.answer)


@router.get("/artifacts/{artifact_id}")
def read(artifact_id: UUID, user: Identity = Depends(identity)):
    return artifact(user.user_id, artifact_id)


@router.get("/artifacts/{artifact_id}/export")
def export(
    artifact_id: UUID,
    format: Literal["json", "md", "mmd", "svg", "png"] = "md",
    phase: Literal["training", "inference", "both"] = "both",
    user: Identity = Depends(identity),
):
    from scholarship.agent.render import diagram, markdown

    a = artifact(user.user_id, artifact_id)
    try:
        if format == "json":
            data, mime = canonical(a["body"]).encode(), "application/json"
        elif format == "md":
            data, mime = markdown(a), "text/markdown"
        else:
            data, mime = diagram(a["body"], format, phase)
    except ValueError:
        raise HTTPException(409, "该产物没有可渲染的架构图。") from None
    return Response(
        data,
        media_type=mime,
        headers={
            "Content-Disposition": f'attachment; filename="scholarship-{artifact_id}.{format}"',
            "Cache-Control": "private, no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        },
    )


@router.get("/projects/{project_id}/memories")
def memory_list(project_id: UUID, user: Identity = Depends(identity)):
    with tenant_transaction(user.user_id) as c:
        return [
            {**dict(m), "source_valid": store.memory_valid(c, m)}
            for m in c.execute(
                sa.select(memories)
                .where(memories.c.project_id == project_id)
                .order_by(memories.c.created_at.desc())
                .limit(100)
            ).mappings()
        ]


@router.post("/memories", status_code=201)
def memory_confirm(body: Memory, user: Identity = Depends(demo_actor)):
    with tenant_transaction(user.user_id) as c:
        project = (
            c.execute(
                sa.select(T["projects"])
                .where(T["projects"].c.id == body.project_id, T["projects"].c.deleted_at.is_(None))
                .with_for_update()
            )
            .mappings()
            .first()
        )
        if not project:
            raise HTTPException(404, "project_not_found")
        old = (
            c.execute(
                sa.select(memories)
                .where(
                    memories.c.project_id == body.project_id,
                    memories.c.subject == body.subject,
                    memories.c.active.is_(True),
                )
                .with_for_update()
            )
            .mappings()
            .first()
        )
        if old and (body.previous_id != old["id"] or body.expected_revision != old["revision"]):
            raise HTTPException(409, "memory_revision_conflict")
        if not old and body.previous_id:
            raise HTTPException(409, "memory_revision_conflict")
        if body.kind == "research_note" and not body.sources:
            raise HTTPException(422, "research_note_requires_source")
        for s in body.sources:
            if set(s) != {"version_id", "parse_id"}:
                raise HTTPException(422, "memory_source_requires_version_and_parse")
            try:
                v, p = UUID(s["version_id"]), UUID(s["parse_id"])
            except (ValueError, TypeError):
                raise HTTPException(422, "invalid_memory_source") from None
            ok = c.scalar(
                sa.select(T["document_parses"].c.id).where(
                    T["document_parses"].c.id == p,
                    T["document_parses"].c.version_id == v,
                    T["document_parses"].c.project_id == body.project_id,
                    T["document_parses"].c.status == "ready",
                )
            )
            if not ok:
                raise HTTPException(403, "memory_source_outside_project")
        if old:
            c.execute(memories.update().where(memories.c.id == old["id"]).values(active=False))
        return dict(
            c.execute(
                memories.insert()
                .values(
                    owner_id=user.user_id,
                    project_id=body.project_id,
                    kind=body.kind,
                    subject=body.subject,
                    body={"text": body.text, "confirmation": "explicit_user"},
                    sources=body.sources,
                    revision=old["revision"] + 1 if old else 1,
                    previous_id=old["id"] if old else None,
                )
                .returning(memories)
            )
            .mappings()
            .one()
        )


class MapReduceRequest(Strict):
    project_id: UUID
    goal: str = Field(min_length=1, max_length=3000)
    version_ids: list[UUID] = Field(min_length=1, max_length=20)
    max_concurrency: int = Field(default=4, ge=1, le=8)


@router.post("/map-reduce")
def map_reduce(
    body: MapReduceRequest,
    user: Identity = Depends(demo_actor),
    idempotency_key: str = Header(min_length=1, max_length=128),
):
    from scholarship.agent.map_reduce import submit_and_execute_map_reduce

    return translate_error(
        submit_and_execute_map_reduce,
        user.user_id,
        body.project_id,
        idempotency_key,
        body.goal,
        body.version_ids,
        max_concurrency=body.max_concurrency,
    )


@router.get("/projects/{project_id}/observability")
def agent_observability(project_id: UUID, limit: int = 100, user: Identity = Depends(identity)):
    from scholarship.domains.observability import project_observability_summary

    return project_observability_summary(user.user_id, project_id, limit=limit)


@router.delete("/memories/{memory_id}")
def withdraw(memory_id: UUID, user: Identity = Depends(demo_actor)):
    with tenant_transaction(user.user_id) as c:
        m = c.execute(
            memories.update().where(memories.c.id == memory_id).values(active=False).returning(memories.c.id)
        ).first()
        if not m:
            raise HTTPException(404, "memory_not_found")
    return {"id": memory_id, "active": False}
