"""Versioned domain guidance. Skills do not carry authorization or tool grants."""

SKILLS = {
    "literature_review": {
        "version": "1",
        "rules": [
            "Organize by themes and disagreements; preserve source-specific evaluation conditions.",
            "Every factual comparison cites evidence. Absence in this corpus is not global novelty.",
            "Keep unresolved conflicts explicit and produce an editable outline before long prose.",
        ],
    },
    "method_fusion": {
        "version": "1",
        "rules": [
            "Check representation, input/output types, supervision, training stage and inference cost.",
            "Compare alternatives; reject incompatible combinations; mark adapters as adaptations or hypotheses.",
            "Propose baselines, ablations and falsification; do not invent measured gains.",
        ],
    },
    "experiment_audit": {
        "version": "1",
        "rules": [
            "Match dataset, split, metric, hardware and budget before comparing results.",
            "Report missing implementation requirements and uncertainty in resource estimates.",
            "Check provenance and interface compatibility independently; never edit source evidence to pass review.",
        ],
    },
}


def for_capability(capability):
    names = (
        ["experiment_audit"]
        if capability == "review.audit"
        else ["method_fusion"]
        if capability.startswith("design.") or capability == "diagram.architecture"
        else ["literature_review"]
    )
    return [{"id": name, **SKILLS[name]} for name in names]
