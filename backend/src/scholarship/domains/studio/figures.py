"""Image evidence is a separate immutable artifact, never a fabricated OCR block."""

from pathlib import Path
from uuid import UUID
import sqlalchemy as sa
from scholarship.adapters.providers import ContractError
from scholarship.config import settings
from scholarship.domains.deep_parse import version_scope
from scholarship.domains.retrieval.profile import digest, canonical
from scholarship.domains.studio.artifacts import publish
from scholarship.domains.studio.figure_som import prepare_figure_visual
from scholarship.infrastructure.database import tenant_transaction
from scholarship.infrastructure.schema import tables as T
from scholarship.models.figure_contract import MAX_IMAGE_BYTES, apply_figure_rule_guard, image_data


def source(conn, block_id):
    b, p, f, page = (T[n] for n in ("document_blocks", "document_parses", "file_objects", "document_pages"))
    row = (
        conn.execute(
            sa.select(
                b.c.id,
                b.c.parse_id,
                b.c.project_id,
                b.c.canonical_text,
                b.c.bbox,
                p.c.version_id,
                p.c.status.label("parse_status"),
                page.c.page_no,
                f.c.id.label("file_id"),
                f.c.storage_key,
                f.c.sha256,
                f.c.byte_size,
                f.c.mime_type,
            )
            .join(p, p.c.id == b.c.parse_id)
            .join(page, page.c.id == b.c.page_id)
            .join(f, f.c.id == b.c.asset_file_id)
            .where(b.c.id == block_id, b.c.kind == "figure", f.c.state == "ready")
        )
        .mappings()
        .first()
    )
    if not row or row["parse_status"] != "ready":
        raise ContractError("ready_figure_image_required")
    version_scope(conn, row["version_id"])
    return dict(row)


def describe(owner, project, run, inputs, gateway):
    with tenant_transaction(owner) as conn:
        row = source(conn, UUID(inputs["block_ids"][0]))
    if row["project_id"] != project:
        raise ContractError("figure_project_mismatch")
    root = (Path(settings().scholar_data_dir) / "files").resolve()
    path = (root / row["storage_key"]).resolve()
    if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size != row["byte_size"]:
        raise ContractError("figure_source_integrity")
    if row["byte_size"] > MAX_IMAGE_BYTES:
        raise ContractError("figure_image_size_limit")
    raw = path.read_bytes()
    if digest(raw) != row["sha256"]:
        raise ContractError("figure_source_integrity")
    image_data(raw, row["mime_type"])
    prepared = prepare_figure_visual(raw, row["mime_type"])
    som_b64, som_mime, anchors = prepared["image_base64"], prepared["mime"], prepared["anchor_summary"]
    cv_gate = prepared["cv_gate"]

    # Deterministic CV pre-gate short-circuit for blank/unreadable low-contrast images
    if cv_gate.get("decodable") and cv_gate.get("routed_type") == "unreadable":
        selection = getattr(gateway, "selection", None)
        spec = selection.roles["chat"] if selection and "chat" in selection.roles else None
        description, guard_report = apply_figure_rule_guard(
            {
                "figure_type": "unreadable",
                "visible_text": [],
                "nodes": [],
                "edges": [],
                "summary": "",
                "uncertainties": ["cv_gate_unreadable_low_contrast"],
            },
            cv_gate=cv_gate,
        )
        result = {
            "description": description,
            "cv_gate": {k: v for k, v in cv_gate.items() if k != "boxes"},
            "rule_guard": guard_report,
            "source": {
                "block_id": str(row["id"]),
                "parse_id": str(row["parse_id"]),
                "version_id": str(row["version_id"]),
                "image_sha256": row["sha256"],
                "page": row["page_no"],
                "bbox": row["bbox"],
            },
            "review_state": "unreviewed",
            "extraction_strategy": "cv_gate_abstain",
            "stages": 0,
            "model_simulated": bool(getattr(gateway, "simulated", False)),
            "provider": spec.provider if spec else "local_cv_gate",
            "model": spec.model if spec else "cv-closed-box-gate-v1",
        }
        with tenant_transaction(owner) as conn:
            aid = publish(
                conn,
                owner,
                project,
                run,
                "figure",
                "figure.json",
                canonical(result).encode(),
                mime="application/json",
                suffix="json",
                metadata=result,
                inputs=[
                    {"role": "figure_image", "source_file_id": row["file_id"]},
                    {"role": "parse", "source_parse_id": row["parse_id"]},
                ],
            )
        return {**result, "artifact_version_id": str(aid)}

    caption_ctx = row["canonical_text"]
    if cv_gate.get("decodable") and not cv_gate.get("has_box_structure", True):
        caption_ctx = (
            f"{caption_ctx}\n\n[CV Structural Gate: closed_boxes={cv_gate['closed_box_count']} -> "
            "No closed box/flowchart structure detected. Classify figure_type as 'plot' (or 'other'), "
            "set nodes=[] and edges=[], and summarize visible trends/alignments/labels only.]"
        ).strip()
    elif anchors:
        caption_ctx = f"{caption_ctx}\n\n[Set-of-Mark Anchors]\n{anchors}"

    receipt = gateway.invoke(
        "figure:" + str(row["id"]),
        "chat",
        "describe_figure",
        {"image_base64": som_b64, "mime": som_mime, "caption": caption_ctx},
    )
    guarded_stage1, guard_report = apply_figure_rule_guard(receipt["value"], cv_gate=cv_gate)
    receipt = {**receipt, "value": guarded_stage1}

    node_receipt = None
    selection = getattr(gateway, "selection", None)
    strategy = (
        (selection.bindings or {}).get("chat", {}).get("definition", {}).get("figure_policy") if selection else None
    )
    if (
        strategy == "nodes_then_edges"
        and receipt["value"]["nodes"]
        and cv_gate.get("has_box_structure", True)
    ):
        node_receipt = receipt
        try:
            edge_receipt = gateway.invoke(
                "figure-edges:" + str(row["id"]),
                "chat",
                "describe_figure_edges",
                {
                    "image_base64": som_b64,
                    "mime": som_mime,
                    "caption": caption_ctx,
                    "description": node_receipt["value"],
                },
            )
            guarded_stage2, guard_report_stage2 = apply_figure_rule_guard(edge_receipt["value"], cv_gate=cv_gate)
            # If stage 2 produced only uncertain edges that tripped the guard while stage 1 nodes were clean,
            # retain the verified stage-1 component boxes with edges=[] rather than discarding valid boxes.
            if (
                guard_report_stage2["triggered"]
                and not guard_report["triggered"]
                and any("all_edges_uncertain" in r for r in guard_report_stage2["reasons"])
            ):
                kept = {
                    **node_receipt["value"],
                    "edges": [],
                    "uncertainties": list(
                        dict.fromkeys(
                            [*node_receipt["value"]["uncertainties"], "rule_guard_filtered_all_uncertain_edges"]
                        )
                    )[:100],
                }
                receipt = {**edge_receipt, "value": kept}
                guard_report = {**guard_report_stage2, "kept_node_count": len(kept["nodes"])}
            else:
                receipt = {**edge_receipt, "value": guarded_stage2}
                guard_report = guard_report_stage2
        except ContractError as exc:
            if str(exc) not in {"invalid_figure_edges", "incomplete_or_tool_response"}:
                raise
            kept = {
                **node_receipt["value"],
                "edges": [],
                "uncertainties": list(
                    dict.fromkeys([*node_receipt["value"]["uncertainties"], f"edge_stage_degraded:{exc}"])
                )[:100],
            }
            receipt = {**node_receipt, "value": kept}
            node_receipt = None

    result = {
        "description": receipt["value"],
        "cv_gate": {k: v for k, v in cv_gate.items() if k != "boxes"},
        "rule_guard": guard_report,
        "source": {
            "block_id": str(row["id"]),
            "parse_id": str(row["parse_id"]),
            "version_id": str(row["version_id"]),
            "image_sha256": row["sha256"],
            "page": row["page_no"],
            "bbox": row["bbox"],
        },
        "review_state": "unreviewed",
        "extraction_strategy": strategy or "single_stage",
        "stages": 2 if node_receipt else 1,
        "model_simulated": receipt["simulated"],
        "provider": receipt["provider"],
        "model": receipt["requested_model"],
    }
    with tenant_transaction(owner) as conn:
        aid = publish(
            conn,
            owner,
            project,
            run,
            "figure",
            "figure.json",
            canonical(result).encode(),
            mime="application/json",
            suffix="json",
            metadata=result,
            inputs=[
                {"role": "figure_image", "source_file_id": row["file_id"]},
                {"role": "parse", "source_parse_id": row["parse_id"]},
            ],
        )
    return {**result, "artifact_version_id": str(aid)}


def correct(owner, project, run, inputs):
    from scholarship.models.figure_contract import validate_description

    description = validate_description(canonical(inputs["description"]))
    with tenant_transaction(owner) as conn:
        previous = (
            conn.execute(
                sa.select(T["artifact_versions"], T["artifacts"].c.project_id)
                .join(T["artifacts"], T["artifacts"].c.id == T["artifact_versions"].c.artifact_id)
                .where(
                    T["artifact_versions"].c.id == UUID(inputs["artifact_version_id"]),
                    T["artifacts"].c.kind == "figure",
                )
            )
            .mappings()
            .first()
        )
        if not previous or previous["project_id"] != project:
            raise ContractError("figure_artifact_not_found")
        origin = previous["metadata_json"]["source"]
        row = source(conn, UUID(origin["block_id"]))
        if row["project_id"] != project or origin["image_sha256"] != row["sha256"]:
            raise ContractError("figure_source_integrity")
        result = {
            "source": origin,
            "description": description,
            "review_state": "unreviewed",
            "method": "manual_correction",
            "reason": inputs["reason"],
            "previous_artifact_version_id": inputs["artifact_version_id"],
            "model_simulated": False,
            "external_requests": 0,
        }
        aid = publish(
            conn,
            owner,
            project,
            run,
            "figure",
            "figure.json",
            canonical(result).encode(),
            mime="application/json",
            suffix="json",
            metadata=result,
            inputs=[
                {"role": "previous_figure", "source_artifact_version_id": previous["id"]},
                {"role": "parse", "source_parse_id": row["parse_id"]},
            ],
        )
    return {**result, "artifact_version_id": str(aid)}
