"""Tenant-scoped real-document product routes; cloud admission remains closed."""

from typing import Literal
from uuid import UUID
from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
import sqlalchemy as sa
from scholarship.api.auth import Identity, identity
from scholarship.api.offline import demo_actor
from scholarship.adapters.providers import ContractError, ExternalDisabled
from scholarship.domains.research import enqueue_research, repository
from scholarship.domains.deep_parse import version_scope
from scholarship.infrastructure.database import tenant_transaction
from scholarship.infrastructure.schema import tables as T
from scholarship.config import settings
from pathlib import Path
from scholarship.domains.retrieval.profile import digest

router = APIRouter(prefix="/research")


@router.get("/versions/{version_id}/preparation")
def preparation_progress(version_id: UUID, user: Identity = Depends(identity)):
    from scholarship.domains.chat_preparation import progress

    return progress(user.user_id, version_id)


@router.post("/versions/{version_id}/prepare", status_code=202)
def prepare_for_chat(
    version_id: UUID,
    force: bool = False,
    user: Identity = Depends(demo_actor),
    idempotency_key: str = Header(min_length=1, max_length=128),
):
    from scholarship.domains.chat_preparation import schedule

    with tenant_transaction(user.user_id) as conn:
        v = version_scope(conn, version_id)
        # Recovery prepares chat only; it never silently repeats failed translations.
        return schedule(
            conn,
            {"owner_id": user.user_id, "project_id": v["project_id"]},
            version_id,
            request_key=idempotency_key,
            extras=True if force else False,
            force=force,
        )


class ResearchRequest(BaseModel):
    version_ids: list[UUID] = Field(min_length=1, max_length=8)
    mode: Literal["offline_acceptance", "cloud", "local_inference"] = "offline_acceptance"
    question: str | None = Field(default=None, min_length=1, max_length=1000)
    parent_run_id: UUID | None = None


def submit(project_id, body, user, key, kind):
    if kind == "research_qa" and (not body.question or not body.question.strip()):
        raise HTTPException(422, "question_required")
    try:
        return enqueue_research(
            user.user_id,
            project_id,
            key,
            kind,
            body.version_ids,
            question=body.question,
            mode=body.mode,
            parent_run_id=body.parent_run_id,
        )
    except ExternalDisabled:
        raise HTTPException(409, "云端业务未启用：需单独配置正式额度和预算准入。") from None
    except ContractError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/projects/{project_id}/indexes", status_code=202)
def build(
    project_id: UUID,
    body: ResearchRequest,
    user: Identity = Depends(demo_actor),
    idempotency_key: str = Header(min_length=1, max_length=128),
):
    return submit(project_id, body, user, idempotency_key, "research_build")


@router.post("/projects/{project_id}/questions", status_code=202)
def ask(
    project_id: UUID,
    body: ResearchRequest,
    user: Identity = Depends(demo_actor),
    idempotency_key: str = Header(min_length=1, max_length=128),
):
    return submit(project_id, body, user, idempotency_key, "research_qa")


@router.get("/projects/{project_id}/documents")
def documents(project_id: UUID, user: Identity = Depends(identity)):
    return repository.documents(project_id, user.user_id)


@router.get("/projects/{project_id}/runs")
def history(project_id: UUID, user: Identity = Depends(identity)):
    return repository.history(project_id, user.user_id)


@router.get("/projects/{project_id}/observability")
def observability(project_id: UUID, limit: int = 100, user: Identity = Depends(identity)):
    from scholarship.domains.observability import project_observability_summary

    return project_observability_summary(user.user_id, project_id, limit=limit)


@router.get("/evidence/{evidence_id}")
def locate(evidence_id: UUID, user: Identity = Depends(identity)):
    return repository.locate(evidence_id, user.user_id)


@router.get("/parses/{parse_id}/outline")
def outline(parse_id: UUID, user: Identity = Depends(identity)):
    return repository.outline(parse_id, user.user_id)


@router.get("/blocks/{block_id}/asset")
def asset(block_id: UUID, user: Identity = Depends(identity)):
    with tenant_transaction(user.user_id) as conn:
        row = (
            conn.execute(
                sa.select(T["file_objects"], T["document_parses"].c.version_id)
                .join(T["document_blocks"], T["document_blocks"].c.asset_file_id == T["file_objects"].c.id)
                .join(T["document_parses"], T["document_parses"].c.id == T["document_blocks"].c.parse_id)
                .where(T["document_blocks"].c.id == block_id, T["file_objects"].c.state == "ready")
            )
            .mappings()
            .first()
        )
        if not row:
            raise HTTPException(404, "asset_not_found")
        version_scope(conn, row["version_id"])
        root = (Path(settings().scholar_data_dir) / "files").resolve()
        path = (root / row["storage_key"]).resolve()
        if not path.is_relative_to(root) or not path.is_file() or row["mime_type"] not in {"image/jpeg", "image/png"}:
            raise HTTPException(409, "asset_unavailable")
        if path.stat().st_size != row["byte_size"] or digest(path.read_bytes()) != row["sha256"]:
            raise HTTPException(409, "asset_integrity_error")
        return FileResponse(path, media_type=row["mime_type"], headers={"Cache-Control": "private, no-store"})
