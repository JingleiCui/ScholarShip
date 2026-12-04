"""Reuse the existing receipt-backed hybrid retriever, never mix vector profiles."""

from collections import defaultdict
from .harness import Harness
from .tools import text_prefix


def search(owner, root, node, args):
    from scholarship.models.configuration import restore_snapshot
    from scholarship.models.local import LocalGateway
    from scholarship.infrastructure.database import tenant_transaction
    from scholarship.infrastructure.schema import tables as T
    from scholarship.domains.retrieval.indexing import hybrid
    from scholarship.domains.retrieval.quality import query_plan
    from scholarship.domains.retrieval.profile import digest, canonical
    import sqlalchemy as sa

    selected = [s for s in root["sources"] if not args.version_id or s["version_id"] == str(args.version_id)]
    groups = defaultdict(list)
    for s in selected:
        if s.get("generation"):
            groups[s["generation"]["profile_id"]].append(s["generation"])
    if not groups:
        return None
    with tenant_transaction(owner) as c:
        snapshot = c.scalar(sa.select(T["runs"].c.config_json).where(T["runs"].c.id == root["id"]))["models"]
    selection = restore_snapshot(snapshot)
    h = Harness(owner, root["id"], node)
    query = " ".join(query_plan(args.query)["queries"])
    query = text_prefix(query, 4000)
    candidates = []
    traces = []
    with LocalGateway(owner, root["id"], selection) as g:
        vector = h.invoke(
            g,
            "embed-query:" + digest(canonical({"query": query, "model": selection.bindings["embedding"]})),
            "embed",
            {"texts": [query], "input_kind": "query"},
            role="embedding",
        )[0]
        for scope in groups.values():
            for start in range(0, len(scope), 8):
                result = hybrid(
                    owner, root["project_id"], scope[start : start + 8], query, vector, substantive_only=True
                )
                candidates.extend(result["candidates"])
                traces.extend(result["trace"])
        # Per-source balancing avoids allowing one paper to occupy the context.
        balanced = []
        per_source = defaultdict(list)
        for c in candidates:
            per_source[c["version_id"]].append(c)
        while any(per_source.values()) and len(balanced) < 20:
            for values in per_source.values():
                if values and len(balanced) < 20:
                    balanced.append(values.pop(0))
        if not balanced:
            return {"evidence": [], "method": "hybrid_rrf", "trace": traces}
        ranking = h.invoke(
            g,
            "rank:" + digest(canonical({"query": query, "ids": [c["id"] for c in balanced]})),
            "rank",
            {"query": query, "documents": [c["text"] for c in balanced], "top_n": min(12, len(balanced))},
            role="rerank",
        )
    evidence = []
    for r in ranking:
        c = balanced[r["index"]]
        text = text_prefix(c["text"])
        start = c["block_start"]
        evidence.append(
            {
                "id": f"b:{c['block_id']}:{start}:{start + len(text)}",
                "version_id": c["version_id"],
                "parse_id": str(c["parse_id"]),
                "block_id": c["block_id"],
                "page": c["page"],
                "start": start,
                "end": start + len(text),
                "text": text,
                "bbox": c["bbox"],
            }
        )
    return {"evidence": evidence, "method": "hybrid_rrf_rerank", "trace": traces, "semantic_verification": False}
