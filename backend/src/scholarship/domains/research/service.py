"""Real document workflows with pinned sources and explicit execution modes."""

from uuid import UUID
import sqlalchemy as sa
from scholarship.adapters.providers import ContractError, ExternalDisabled
from scholarship.domains.deep_parse import version_scope
from scholarship.domains.retrieval.indexing import build_index, snapshot
from scholarship.domains.offline_workflow import enqueue, qa_graph
from scholarship.infrastructure.database import tenant_transaction
from scholarship.infrastructure.schema import tables as T
from scholarship.models.configuration import load_selection, restore_snapshot
from scholarship.models.fixtures import transport_factory
from scholarship.models.gateway import SimulatedGateway
from scholarship.models.local import LocalGateway
from scholarship.models.routing import require_local
from scholarship.models.production import ProductionGateway, require_cloud


def project_selection(owner, project):
    from fastapi import HTTPException

    with tenant_transaction(owner) as conn:
        prefs = conn.scalar(sa.select(T["projects"].c.preferences).where(T["projects"].c.id == project))
        if prefs is None:
            raise HTTPException(404, "project_not_found")
    choice = prefs.get("model_configuration", {})
    return load_selection(choice.get("preset"), choice.get("overrides"))


def enqueue_research(
    owner,
    project,
    key,
    kind,
    versions,
    *,
    question=None,
    mode="offline_acceptance",
    parent_run_id=None,
    pinned_selection=None,
    dispatch=True,
):
    if mode not in {"offline_acceptance", "cloud", "local_inference"} or kind not in {"research_build", "research_qa"}:
        raise ContractError("invalid_research_mode_or_kind")
    import scholarship.domains.research as _research_pkg

    selection = (
        restore_snapshot(pinned_selection) if pinned_selection else _research_pkg.project_selection(owner, project)
    )
    if mode == "cloud":
        roles = ("embedding",) if kind == "research_build" else ("embedding", "rerank", "chat")
        require_cloud(selection, roles)
        with tenant_transaction(owner) as conn:
            for role in roles:
                spec = selection.roles[role]
                if not conn.scalar(
                    sa.text(
                        "SELECT EXISTS(SELECT 1 FROM model_runtime.production_policies WHERE project_id=:p AND provider=:v AND model=:m AND role=:r AND enabled AND free_verified AND starts_at<=now() AND ends_at>now() AND requests_used<request_limit)"
                    ),
                    {"p": project, "v": spec.provider, "m": spec.model, "r": role},
                ):
                    raise ExternalDisabled("production_policy_closed")
    if mode == "local_inference":
        require_local(selection, ("embedding",) if kind == "research_build" else ("embedding", "rerank", "chat"))
    ids = sorted(set(versions), key=str)
    if not ids or len(ids) > 8:
        raise ContractError("one_to_eight_versions_required")
    parses = []
    with tenant_transaction(owner) as conn:
        for vid in ids:
            v = version_scope(conn, vid)
            if v["project_id"] != project or v["metadata_json"].get("synthetic"):
                raise ContractError("real_document_in_project_required")
            p = conn.scalar(
                sa.select(T["document_parses"].c.id)
                .where(
                    T["document_parses"].c.version_id == vid,
                    T["document_parses"].c.parser_name.in_(
                        ["mineru-native", "mineru-local", "pdfplumber-structure", "local-document"]
                    ),
                    T["document_parses"].c.status == "ready",
                )
                .order_by(T["document_parses"].c.revision_no.desc())
                .limit(1)
            )
            if not p:
                raise ContractError("ready_native_parse_required")
            parses.append({"version_id": str(vid), "parse_id": str(p)})
        if kind == "research_build":
            from scholarship.domains.retrieval.indexing import block_rows
            from scholarship.domains.retrieval.quality import index_chunks

            needed = 0
            for source in parses:
                count = sum(
                    1
                    for b in block_rows(conn, UUID(source["parse_id"]))
                    if b["kind"] != "other"
                    for _ in index_chunks(b)
                )
                needed += 1 + (count + 31) // 32
            if needed > selection.max_requests_per_run:
                raise ContractError("index_scope_exceeds_run_limit_split_documents")
    scope = (
        snapshot(owner, project, ids, model_selection=selection, simulated=mode == "offline_acceptance")
        if kind == "research_qa"
        else []
    )
    if kind == "research_qa":
        parses = [{"version_id": g["version_id"], "parse_id": g["parse_id"]} for g in scope]
    config = {
        "mode": mode,
        "revision": "research-business-v1",
        "models": selection.snapshot(),
        "answer_contract": "quote-menu-v1",
        "structural_evidence": "native-table-decimal-v2",
        "embedding_batch_size": 32,
    }
    if kind == "research_qa" and mode == "local_inference":
        from scholarship.models.catalog import configuration

        config["qa_policy"] = dict(configuration().get("RESEARCH_QA_POLICY", {}))
        config["answer_contract"] = "quote-menu-v2"
    inputs = {
        "version_ids": [str(v) for v in ids],
        "parses": parses,
        "question": question,
        "configuration": config,
        "scope": scope,
    }
    if parent_run_id:
        if kind != "research_qa":
            raise ContractError("followup_qa_only")
        with tenant_transaction(owner) as conn:
            parent = (
                conn.execute(
                    sa.select(T["runs"]).where(
                        T["runs"].c.id == parent_run_id,
                        T["runs"].c.project_id == project,
                        T["runs"].c.kind == "research_qa",
                        T["runs"].c.status == "succeeded",
                    )
                )
                .mappings()
                .first()
            )
            if not parent or not parent["conversation_id"]:
                raise ContractError("followup_parent_unavailable")
            if parent["input_scope_json"].get("generations") != scope or parent["config_json"].get("mode") != mode:
                raise ContractError("followup_requires_same_source_scope")
            last = (
                conn.execute(
                    sa.select(T["messages"])
                    .where(T["messages"].c.conversation_id == parent["conversation_id"])
                    .order_by(T["messages"].c.ordinal.desc())
                    .limit(1)
                )
                .mappings()
                .one()
            )
            if last["run_id"] != parent_run_id:
                raise ContractError("followup_conversation_advanced")
        context = parent["input_json"].get("query_context", parent["input_json"]["question"])
        while len(context.encode()) > 900:
            context = context[len(context) // 8 + 1 :]
        query = "Earlier USER question context (not factual evidence): " + context + "\nCurrent question: " + question
        if len(query.encode()) > 4096:
            raise ContractError("followup_context_limit")
        inputs.update(
            parent_run_id=str(parent_run_id),
            conversation_id=str(parent["conversation_id"]),
            expected_message_ordinal=last["ordinal"],
            query_context=query,
        )
    run = enqueue(owner, project, kind, key, inputs, dispatch=False)
    with tenant_transaction(owner) as conn:
        row = conn.execute(sa.select(T["runs"]).where(T["runs"].c.id == run["id"]).with_for_update()).mappings().one()
        if row["config_json"].get("revision") == "research-business-v1":
            return run
        conn.execute(
            T["runs"]
            .update()
            .where(T["runs"].c.id == run["id"])
            .values(config_json=config, input_scope_json={"generations": scope})
        )
        if dispatch:
            conn.execute(
                T["task_outbox"]
                .insert()
                .values(
                    owner_id=owner,
                    project_id=project,
                    run_id=run["id"],
                    event_key=f"{kind}:{run['id']}",
                    command=kind,
                    payload_json={},
                    available_at=sa.func.now(),
                    delivery_attempts=0,
                )
            )
    return run


def execute_research(owner, project, run_id, *, interrupt_after=None):
    with tenant_transaction(owner) as conn:
        row = (
            conn.execute(sa.select(T["runs"]).where(T["runs"].c.id == run_id, T["runs"].c.project_id == project))
            .mappings()
            .one()
        )
    config = row["config_json"]
    selection = restore_snapshot(config["models"])
    if config["mode"] == "offline_acceptance":
        gateway = SimulatedGateway(owner, run_id, selection, transport_factory(selection))
    elif config["mode"] == "local_inference":
        gateway = LocalGateway(owner, project, run_id, selection)
    elif config["mode"] == "cloud":
        gateway = ProductionGateway(owner, project, run_id, selection)
    else:
        raise ContractError("invalid_pinned_research_mode")
    with gateway:
        if row["kind"] == "research_qa":
            return qa_graph(owner, project, run_id, interrupt_after=interrupt_after, model_gateway=gateway)
        if row["kind"] != "research_build":
            raise ContractError("research_task_required")
        docs = []
        for source in row["input_json"]["parses"]:
            vid, pid = UUID(source["version_id"]), UUID(source["parse_id"])
            gid = build_index(
                owner,
                vid,
                pid,
                run_id,
                model_gateway=gateway,
                task_generation=True,
                batch_size=config.get("embedding_batch_size", 10),
            )
            docs.append({**source, "generation_id": str(gid)})
        return {
            "documents": docs,
            "model_simulated": gateway.simulated,
            "source_synthetic": False,
            "external_requests": 0 if gateway.simulated else None,
        }
