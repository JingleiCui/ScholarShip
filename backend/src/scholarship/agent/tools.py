"""Read-only, tenant-scoped tools shared by MCP and internal execution."""

import re
from uuid import UUID
import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field
from scholarship.infrastructure.database import tenant_transaction
from scholarship.infrastructure.schema import tables as T
from scholarship.domains.retrieval.profile import digest, canonical, lexical
from scholarship.domains.retrieval.quality import substantive, query_plan
from .schema import deliverables, nodes, calls
from .harness import Harness, Pause


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_id: UUID | None = None
    query: str = Field(default="", max_length=2000)
    block_id: UUID | None = None
    window: int = Field(default=0, ge=0, le=3)
    artifact_id: UUID | None = None
    evidence_ids: list[str] = Field(default_factory=list, max_length=40)


DESCRIPTIONS = {
    "list_sources": "List only source versions authorized for this research task.",
    "read_sections": "Read source paragraphs by research question. Optional version_id; returns exact evidence spans.",
    "read_block": "Read one original source block by block_id; cannot read outside this task.",
    "search_evidence": "Search authorized source text using bilingual research vocabulary; no network search.",
    "read_artifact": "Read a dependency artifact by artifact_id, only from this task or its predecessor.",
    "verify_citations": "Verify supplied evidence IDs against immutable source spans.",
}


def definitions():
    return [
        {"name": name, "description": desc, "parameters": Args.model_json_schema()}
        for name, desc in DESCRIPTIONS.items()
    ]


def text_prefix(text, limit=1200):
    return text.encode()[:limit].decode("utf-8", errors="ignore")


def evidence_for(owner, root, args):
    selected = [s for s in root["sources"] if not args.version_id or s["version_id"] == str(args.version_id)]
    if args.version_id and not selected:
        raise Pause("source_outside_scope")
    rows = []
    with tenant_transaction(owner) as c:
        for s in selected:
            q = (
                sa.select(T["document_blocks"], T["document_pages"].c.page_no)
                .join(T["document_pages"], T["document_pages"].c.id == T["document_blocks"].c.page_id)
                .where(T["document_blocks"].c.parse_id == UUID(s["parse_id"]))
            )
            if args.block_id and args.window == 0:
                q = q.where(T["document_blocks"].c.id == args.block_id)
            bs = (
                c.execute(q.order_by(T["document_pages"].c.page_no, T["document_blocks"].c.ordinal).limit(3000))
                .mappings()
                .all()
            )
            if args.block_id and args.window > 0:
                hit_idx = next((idx for idx, row in enumerate(bs) if row["id"] == args.block_id), None)
                if hit_idx is not None:
                    lo = max(0, hit_idx - args.window)
                    hi = min(len(bs), hit_idx + args.window + 1)
                    for b in bs[lo:hi]:
                        text = text_prefix(b["canonical_text"])
                        rows.append(
                            {
                                "id": f"b:{b['id']}:0:{len(text)}",
                                "version_id": s["version_id"],
                                "parse_id": s["parse_id"],
                                "block_id": str(b["id"]),
                                "page": b["page_no"],
                                "start": 0,
                                "end": len(text),
                                "text": text,
                                "bbox": b["bbox"],
                            }
                        )
                    continue
            vocab = set(lexical(" ".join(query_plan(args.query)["queries"])).split())
            candidates = []
            for b in bs:
                if not substantive(b["canonical_text"], b["kind"]):
                    continue
                if any(
                    re.search("references|bibliography", x, re.I) for x in b["structured_json"].get("section_path", [])
                ):
                    continue
                score = len(vocab.intersection(lexical(b["canonical_text"]).split()))
                candidates.append((score, b))
            candidates.sort(key=lambda pair: (-pair[0], pair[1]["page_no"], pair[1]["ordinal"]))
            for _, b in candidates[: max(1, 12 // max(1, len(selected)))]:
                text = text_prefix(b["canonical_text"])
                rows.append(
                    {
                        "id": f"b:{b['id']}:0:{len(text)}",
                        "version_id": s["version_id"],
                        "parse_id": s["parse_id"],
                        "block_id": str(b["id"]),
                        "page": b["page_no"],
                        "start": 0,
                        "end": len(text),
                        "text": text,
                        "bbox": b["bbox"],
                    }
                )
    return rows


def check_evidence(owner, root, items):
    allowed = {s["parse_id"]: s["version_id"] for s in root["sources"]}
    with tenant_transaction(owner) as c:
        for e in items:
            if e["parse_id"] not in allowed or allowed[e["parse_id"]] != e["version_id"]:
                raise Pause("evidence_scope_violation")
            b = (
                c.execute(
                    sa.select(T["document_blocks"]).where(
                        T["document_blocks"].c.id == UUID(e["block_id"]),
                        T["document_blocks"].c.parse_id == UUID(e["parse_id"]),
                    )
                )
                .mappings()
                .first()
            )
            if not b or b["canonical_text"][e["start"] : e["end"]] != e["text"]:
                raise Pause("evidence_span_changed")


def execute_tool(owner, root_id, node_id, name, arguments):
    if name not in DESCRIPTIONS:
        raise Pause("unknown_tool")
    args = Args.model_validate(arguments)
    h = Harness(owner, root_id, node_id)
    root = h.check()
    with tenant_transaction(owner) as c:
        node = c.execute(sa.select(nodes).where(nodes.c.id == node_id, nodes.c.root_id == root_id)).mappings().first()
        if not node:
            raise Pause("tool_node_scope")
        from .registry import REGISTRY

        if name not in REGISTRY[node["capability"]].tools:
            raise Pause("tool_not_granted")
    # A paper worker cannot silently expand its assigned source subset.
    assigned = node["inputs"].get("source_ids")
    if assigned:
        root = {**root, "sources": [s for s in root["sources"] if s["version_id"] in assigned]}
        if args.version_id and str(args.version_id) not in assigned:
            raise Pause("source_outside_scope")
    intent = "tool:" + str(node_id) + ":" + name + ":" + digest(canonical(args.model_dump(mode="json")))
    cid, cached = h.reserve(intent, "tool", name, args.model_dump(mode="json"))
    if cached is not None:
        return cached
    try:
        if name == "list_sources":
            result = {"sources": root["sources"]}
        elif name in {"read_sections", "read_block", "search_evidence"}:
            if name == "read_block" and not args.block_id:
                raise Pause("block_id_required")
            result = None
            if name == "search_evidence" and args.query:
                from .retrieval import search

                result = search(owner, root, node_id, args)
            if result is None:
                ev = evidence_for(owner, root, args)
                result = {"evidence": ev, "method": "scoped_text_section_scan", "semantic_verification": False}
            check_evidence(owner, root, result["evidence"])
        elif name == "read_artifact":
            if not args.artifact_id:
                raise Pause("artifact_id_required")
            with tenant_transaction(owner) as c:
                a = (
                    c.execute(
                        sa.select(deliverables).where(
                            deliverables.c.id == args.artifact_id,
                            deliverables.c.project_id == root["project_id"],
                            deliverables.c.root_id.in_(
                                [root_id, root["predecessor_id"]] if root["predecessor_id"] else [root_id]
                            ),
                        )
                    )
                    .mappings()
                    .first()
                )
                if not a:
                    raise Pause("artifact_outside_scope")
                result = {"artifact": dict(a["body"]), "id": str(a["id"])}
        else:
            with tenant_transaction(owner) as c:
                results = c.scalars(
                    sa.select(calls.c.result).where(
                        calls.c.root_id == root_id, calls.c.kind == "tool", calls.c.status == "succeeded"
                    )
                ).all()
            ev = {e["id"]: e for r in results for e in r.get("evidence", [])}
            if any(i not in ev for i in args.evidence_ids):
                raise Pause("unknown_evidence_id")
            check_evidence(owner, root, [ev[i] for i in args.evidence_ids])
            result = {"valid": True, "evidence_ids": args.evidence_ids}
        h.settle(cid, result)
        return result
    except Pause as exc:
        h.settle(cid, {"reason": exc.reason}, "rejected")
        raise
    except Exception:
        h.settle(cid, {"reason": "tool_failed"}, "failed")
        raise
