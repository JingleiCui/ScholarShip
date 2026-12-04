"""Tenant-scoped document, run history, and evidence queries."""

from uuid import UUID
from fastapi import HTTPException
import sqlalchemy as sa
from .service import project_selection
from scholarship.domains.retrieval.indexing import profile_matches
from scholarship.domains.deep_parse import version_scope
from scholarship.domains.runs import public_run
from scholarship.infrastructure.database import tenant_transaction
from scholarship.infrastructure.schema import tables as T


def documents(project_id: UUID, owner: UUID):
    selection = project_selection(owner, project_id)
    with tenant_transaction(owner) as conn:
        rows = (
            conn.execute(
                sa.select(
                    T["paper_versions"].c.id,
                    T["paper_versions"].c.active_index_id,
                    T["paper_versions"].c.active_parse_id,
                    T["papers"].c.title,
                )
                .join(T["papers"], T["papers"].c.id == T["paper_versions"].c.paper_id)
                .where(
                    T["paper_versions"].c.project_id == project_id,
                    T["paper_versions"].c.deleted_at.is_(None),
                    T["papers"].c.deleted_at.is_(None),
                    T["paper_versions"].c.metadata_json["synthetic"].as_boolean().is_distinct_from(True),
                )
            )
            .mappings()
            .all()
        )
        result = []
        for r in rows:
            native = conn.scalar(
                sa.select(T["document_parses"].c.id)
                .where(
                    T["document_parses"].c.version_id == r["id"],
                    T["document_parses"].c.parser_name.in_(["mineru-native", "pdfplumber-structure", "local-document"]),
                    T["document_parses"].c.status == "ready",
                )
                .order_by(T["document_parses"].c.revision_no.desc())
                .limit(1)
            )
            model_simulated = None
            readiness = {"can_query_offline": False, "can_query_cloud": False, "can_query_local": False}
            if r["active_index_id"]:
                active_profile = (
                    conn.execute(
                        sa.select(T["index_profiles"], T["index_generations"].c.status.label("generation_status"))
                        .join(T["index_generations"], T["index_generations"].c.profile_id == T["index_profiles"].c.id)
                        .where(T["index_generations"].c.id == r["active_index_id"])
                    )
                    .mappings()
                    .first()
                )
                if active_profile:
                    model_simulated = active_profile["config_json"].get("simulated")
                    if active_profile["generation_status"] == "ready":
                        readiness = {
                            "can_query_offline": profile_matches(active_profile, selection, simulated=True),
                            "can_query_cloud": profile_matches(active_profile, selection, simulated=False),
                            "can_query_local": profile_matches(active_profile, selection, simulated=False),
                        }
            result.append(
                {
                    **dict(r),
                    **readiness,
                    "native_parse_id": native,
                    "model_simulated": model_simulated,
                    "native_index_stale": bool(native and r["active_index_id"] and native != r["active_parse_id"]),
                }
            )
        return result


def history(project_id: UUID, owner: UUID):
    with tenant_transaction(owner) as conn:
        rows = (
            conn.execute(
                sa.select(T["runs"])
                .where(T["runs"].c.project_id == project_id, T["runs"].c.kind.in_(["research_build", "research_qa"]))
                .order_by(T["runs"].c.created_at.desc())
                .limit(100)
            )
            .mappings()
            .all()
        )
        reviews = {}
        if rows:
            for event in conn.execute(
                sa.select(T["audit_events"])
                .where(
                    T["audit_events"].c.project_id == project_id,
                    T["audit_events"].c.action == "research_answer_source_review",
                    T["audit_events"].c.subject_json["run_id"].astext.in_([str(r["id"]) for r in rows]),
                )
                .order_by(T["audit_events"].c.created_at.desc())
            ).mappings():
                reviews.setdefault(event["subject_json"]["run_id"], event["safe_payload"])
        return [
            {
                **public_run(r),
                "question": r["input_json"].get("question"),
                "mode": r["config_json"].get("mode"),
                "model_preset": r["config_json"].get("models", {}).get("preset"),
                "source_version_ids": r["input_json"].get("version_ids", []),
                "conversation_id": str(r["conversation_id"]) if r["conversation_id"] else None,
                "parent_run_id": r["input_json"].get("parent_run_id"),
                "scientific_review": reviews.get(str(r["id"])),
            }
            for r in rows
        ]


def locate(evidence_id: UUID, owner: UUID):
    result = evidence(evidence_id, owner)
    with tenant_transaction(owner) as conn:
        locator = conn.scalar(
            sa.select(T["document_blocks"].c.source_locator)
            .join(T["evidence_items"], T["evidence_items"].c.block_id == T["document_blocks"].c.id)
            .where(T["evidence_items"].c.id == evidence_id)
        )
        return {
            **result,
            "pdf_bbox": locator.get("pdf_bbox"),
            "crop_box": locator.get("crop_box"),
            "rotation": locator.get("rotation"),
        }


def outline(parse_id: UUID, owner: UUID):
    with tenant_transaction(owner) as conn:
        p = (
            conn.execute(sa.select(T["document_parses"]).where(T["document_parses"].c.id == parse_id))
            .mappings()
            .first()
        )
        if not p:
            raise HTTPException(404, "parse_not_found")
        version_scope(conn, p["version_id"])
        rows = conn.execute(
            sa.select(
                T["document_blocks"].c.id,
                T["document_blocks"].c.parent_block_id,
                T["document_blocks"].c.canonical_text,
                T["document_blocks"].c.structured_json,
                T["document_pages"].c.page_no,
            )
            .join(T["document_pages"], T["document_pages"].c.id == T["document_blocks"].c.page_id)
            .where(T["document_blocks"].c.parse_id == parse_id, T["document_blocks"].c.kind.in_(["title", "heading"]))
            .order_by(T["document_pages"].c.page_no, T["document_blocks"].c.ordinal)
        ).mappings()
        return [dict(r) for r in rows]


def evidence(evidence_id: UUID, owner: UUID):
    with tenant_transaction(owner) as conn:
        e = (
            conn.execute(sa.select(T["evidence_items"]).where(T["evidence_items"].c.id == evidence_id))
            .mappings()
            .first()
        )
        if not e or e["evidence_kind"] != "block":
            raise HTTPException(404, "evidence_not_found")
        b = (
            conn.execute(
                sa.select(T["document_blocks"], T["document_pages"].c.page_no)
                .join(T["document_pages"], T["document_pages"].c.id == T["document_blocks"].c.page_id)
                .where(T["document_blocks"].c.id == e["block_id"])
            )
            .mappings()
            .one()
        )
        parse = (
            conn.execute(sa.select(T["document_parses"]).where(T["document_parses"].c.id == b["parse_id"]))
            .mappings()
            .one()
        )
        v = version_scope(conn, parse["version_id"])
        if b["canonical_text"][e["char_start"] : e["char_end"]] != e["quote_text"]:
            raise HTTPException(409, "evidence_integrity_error")
        return {
            "quote": e["quote_text"],
            "text": b["canonical_text"],
            "start": e["char_start"],
            "end": e["char_end"],
            "page": b["page_no"],
            "bbox": b["bbox"],
            "parse_id": parse["id"],
            "version_id": v["id"],
            "synthetic": parse["parser_name"] == "synthetic-deep",
            "original_pdf_available": not v["metadata_json"].get("synthetic", False),
        }
