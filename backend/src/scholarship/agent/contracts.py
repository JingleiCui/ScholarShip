"""Versioned plans and source-grounded research deliverables."""

from typing import Literal
from pydantic import BaseModel, Field, ConfigDict, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PlanNode(Strict):
    key: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,59}$")
    capability: str
    role: Literal["supervisor", "researcher", "analyst", "reviewer"]
    dependencies: list[str] = Field(default_factory=list, max_length=39)
    inputs: dict = Field(default_factory=dict)


class TaskGraph(Strict):
    revision: str = "research-plan-v1"
    rationale: str = Field(max_length=1200)
    nodes: list[PlanNode] = Field(min_length=1, max_length=40)

    @model_validator(mode="after")
    def validate_graph(self):
        from .registry import REGISTRY

        seen = set()
        for n in self.nodes:
            if n.key in seen or n.key in n.dependencies or any(d not in seen for d in n.dependencies):
                raise ValueError("plan_must_be_topologically_sorted_without_duplicate_keys")
            spec = REGISTRY.get(n.capability)
            if not spec or spec.role != n.role:
                raise ValueError("unknown_capability_or_role")
            seen.add(n.key)
        depths = {}
        for n in self.nodes:
            depths[n.key] = 1 + max([depths[d] for d in n.dependencies] or [0])
        if max(depths.values()) > 8:
            raise ValueError("plan_depth_exceeded")
        return self


class Claim(Strict):
    label: str = Field(max_length=200)
    text: str = Field(max_length=2400)
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    status: Literal["source", "interpretation", "hypothesis", "unknown"]


class ArchitectureNode(Strict):
    id: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,39}$")
    label: str = Field(max_length=160)
    origin: Literal["source", "adaptation", "hypothesis"]
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    inputs: list[str] = Field(default_factory=list, max_length=10)
    outputs: list[str] = Field(default_factory=list, max_length=10)


class ArchitectureEdge(Strict):
    source: str
    target: str
    label: str = Field(max_length=160)
    status: Literal["source", "adaptation", "hypothesis"]
    phase: Literal["training", "inference", "both"] = "both"
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)


class ResearchSection(Strict):
    title: str = Field(max_length=200)
    content: str = Field(max_length=6000)
    evidence_ids: list[str] = Field(default_factory=list, max_length=30)


class ResearchOutput(Strict):
    title: str = Field(max_length=240)
    summary: str = Field(max_length=3000)
    claims: list[Claim] = Field(default_factory=list, max_length=24)
    sections: list[ResearchSection] = Field(default_factory=list, max_length=12)
    unresolved: list[str] = Field(default_factory=list, max_length=20)
    risks: list[str] = Field(default_factory=list, max_length=20)
    nodes: list[ArchitectureNode] = Field(default_factory=list, max_length=40)
    edges: list[ArchitectureEdge] = Field(default_factory=list, max_length=80)
    verdict: Literal["draft", "supported", "needs_revision", "insufficient"] = "draft"
    issues: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def check_links(self):
        ids = [n.id for n in self.nodes]
        if len(set(ids)) != len(ids) or any(e.source not in ids or e.target not in ids for e in self.edges):
            raise ValueError("invalid_architecture_links")
        if any(c.status == "source" and not c.evidence_ids for c in self.claims):
            raise ValueError("source_claim_requires_evidence")
        if any(n.origin == "source" and not n.evidence_ids for n in self.nodes):
            raise ValueError("source_module_requires_evidence")
        if any(e.status == "source" and not e.evidence_ids for e in self.edges):
            raise ValueError("source_edge_requires_evidence")
        return self


class ToolAction(Strict):
    name: str
    arguments: dict
