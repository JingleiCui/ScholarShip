"""Capability contracts and recipes; orchestration is independent of task menus."""

from dataclasses import dataclass
from .contracts import PlanNode, TaskGraph


@dataclass(frozen=True)
class Capability:
    id: str
    role: str
    output: str
    instructions: str
    version: str = "1"
    tools: tuple[str, ...] = (
        "list_sources",
        "read_sections",
        "read_block",
        "search_evidence",
        "read_artifact",
        "verify_citations",
    )
    cacheable: bool = True
    side_effect: str = "artifact"


REGISTRY = {
    c.id: c
    for c in [
        Capability(
            "paper.profile",
            "researcher",
            "paper_profile",
            "Extract research problem, inputs/outputs, modules, training objective, data and experiment conditions, results and limitations. State missing fields explicitly. Do not interpret OCR as verified mathematics.",
        ),
        Capability(
            "evidence.answer",
            "researcher",
            "evidence_answer",
            "Answer the specific question only from retrieved source evidence, and state missing evidence.",
        ),
        Capability(
            "analysis.compare",
            "analyst",
            "comparison",
            "Build a comparison matrix organized by research themes, methods, evaluation settings and limitations. Do not compare incompatible metrics as if they were equivalent.",
        ),
        Capability(
            "design.synthesize",
            "analyst",
            "proposal",
            "Propose distinct compatible integration alternatives. Check data types, interfaces, supervision, training vs inference and resources. Explain rejected combinations. Label all novel connections as hypotheses, never measured improvements.",
        ),
        Capability(
            "design.hypotheses",
            "analyst",
            "hypotheses",
            "Identify supported gaps and falsifiable hypotheses. Include alternative explanations and risks. No claim of global novelty or invented search results.",
        ),
        Capability(
            "design.experiments",
            "analyst",
            "experiment_plan",
            "Specify baselines, datasets to verify, metrics, ablations, resource estimates with uncertainty and falsification conditions. No fabricated experiment results.",
        ),
        Capability(
            "design.reproduce",
            "analyst",
            "reproduction_plan",
            "Extract known dependencies, settings, dataset availability and a reproducibility checklist. Distinguish paper facts from missing code or requirements.",
        ),
        Capability(
            "diagram.architecture",
            "analyst",
            "architecture",
            "Produce an architecture IR with nodes, typed input/output ports, training/inference edges and provenance. Label new adapters and unsupported edges as hypotheses. Never claim the architecture has been trained.",
        ),
        Capability(
            "writing.report",
            "analyst",
            "report",
            "Synthesize a source-cited research report with thematic sections, competing conclusions, limitations and explicit unresolved issues; do not concatenate paper abstracts.",
        ),
        Capability(
            "review.audit",
            "reviewer",
            "review",
            "Independently inspect claims, evidence support, incompatible comparisons, assumptions and architecture interfaces. Report specific defects with needs_revision or insufficient; supported means this scoped review only, not general scientific verification.",
            cacheable=False,
        ),
    ]
}


def recipe(goal, sources, outputs=None):
    """Bootstrap/fallback and an editable template. Models may compose registered nodes."""
    wanted = set(outputs or [])
    mappings = {
        "report": ("综述", "报告", "review", "survey"),
        "proposal": ("融合", "改进", "方案", "设计", "combine"),
        "hypotheses": ("方向", "创新", "假设"),
        "experiment_plan": ("实验", "验证", "消融"),
        "architecture": ("架构", "流程图", "训练", "推理"),
        "reproduction_plan": ("复现", "reproduce"),
    }
    for kind, terms in mappings.items():
        if any(term in goal.lower() for term in terms):
            wanted.add(kind)
    complex_task = len(sources) > 1 or bool(wanted)
    nodes = []
    if not complex_task:
        nodes = [
            PlanNode(key="answer", capability="evidence.answer", role="researcher", inputs={"source_ids": sources})
        ]
    else:
        for i, s in enumerate(sources):
            nodes.append(
                PlanNode(key=f"paper_{i}", capability="paper.profile", role="researcher", inputs={"source_ids": [s]})
            )
        nodes.append(
            PlanNode(
                key="comparison", capability="analysis.compare", role="analyst", dependencies=[n.key for n in nodes]
            )
        )
        for kind, cap in [
            ("proposal", "design.synthesize"),
            ("hypotheses", "design.hypotheses"),
            ("experiment_plan", "design.experiments"),
            ("reproduction_plan", "design.reproduce"),
            ("architecture", "diagram.architecture"),
        ]:
            if kind in wanted:
                nodes.append(
                    PlanNode(
                        key=kind,
                        capability=cap,
                        role="analyst",
                        dependencies=[n.key for n in nodes if n.key in {"comparison", "proposal"}],
                    )
                )
        if "report" in wanted or not wanted:
            nodes.append(
                PlanNode(
                    key="report",
                    capability="writing.report",
                    role="analyst",
                    dependencies=[n.key for n in nodes if n.role != "researcher"],
                )
            )
    nodes.append(
        PlanNode(key="review", capability="review.audit", role="reviewer", dependencies=[n.key for n in nodes])
    )
    return TaskGraph(rationale="按目标组合能力；所有产物保留来源与假设标记。", nodes=nodes)
