"""The single capability entry point; role prompts cannot grant permissions."""

from dataclasses import dataclass
from uuid import UUID
from .registry import REGISTRY
from .harness import Harness, Pause


@dataclass(frozen=True)
class RunContext:
    owner_id: UUID
    project_id: UUID
    session_id: UUID
    root_id: UUID
    node_id: UUID
    role: str
    source_snapshot: tuple
    model_snapshot: dict
    policy: dict
    deadline: object


@dataclass(frozen=True)
class CapabilityResult:
    status: str
    output: object
    evidence: dict
    error: dict


async def execute(capability_id, inputs, run_context, *, root, node, gateway, dependencies, wait_seconds: float = 0.0):
    spec = REGISTRY.get(capability_id)
    if not spec or spec.role != run_context.role or node["capability"] != capability_id or inputs != node["inputs"]:
        raise Pause("capability_contract_mismatch")
    Harness(run_context.owner_id, run_context.root_id, run_context.node_id).check()
    from .runtime import run_node

    output, evidence = await run_node(
        run_context.owner_id, root, node, gateway, dependencies, wait_seconds=wait_seconds
    )
    return CapabilityResult("succeeded", output, evidence, {})
