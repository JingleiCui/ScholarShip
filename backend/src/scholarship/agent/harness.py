"""Atomic root budgets, source snapshots and durable call intents."""

from contextlib import contextmanager
from datetime import datetime, timezone
import threading
import time
from uuid import UUID
import sqlalchemy as sa
from scholarship.infrastructure.database import tenant_transaction, engine
from scholarship.infrastructure.schema import tables as T
from scholarship.domains.retrieval.profile import canonical, digest
from scholarship.domains.cancellation import check_cancelled
from scholarship.adapters.providers import ContractError
from .schema import executions, calls


class Pause(Exception):
    def __init__(self, reason):
        self.reason = reason


class Capacity(Exception):
    pass


_INPROC_MODEL_LOCK = threading.Lock()


@contextmanager
def model_slot(*, wait_seconds: float = 0.0):
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    if wait_seconds > 0:
        if not _INPROC_MODEL_LOCK.acquire(timeout=wait_seconds):
            raise Capacity()
    else:
        if not _INPROC_MODEL_LOCK.acquire(blocking=False):
            raise Capacity()
    try:
        with engine().connect() as conn:
            while True:
                ok = conn.scalar(
                    sa.text("SELECT pg_try_advisory_lock(hashtextextended('scholarship.agent.local-model',0))")
                )
                conn.commit()
                if ok:
                    break
                if time.monotonic() >= deadline:
                    raise Capacity()
                time.sleep(0.05)
            try:
                yield
            finally:
                conn.execute(sa.text("SELECT pg_advisory_unlock(hashtextextended('scholarship.agent.local-model',0))"))
                conn.commit()
    finally:
        _INPROC_MODEL_LOCK.release()


class Harness:
    def __init__(self, owner, root, node=None):
        self.owner, self.root, self.node = UUID(str(owner)), UUID(str(root)), node

    def check(self):
        check_cancelled(self.owner, self.root)
        with tenant_transaction(self.owner) as c:
            row = c.execute(sa.select(executions).where(executions.c.id == self.root)).mappings().one()
            if row["deadline"] and row["deadline"] < datetime.now(timezone.utc):
                raise Pause("deadline")
            if row["state"] not in {"queued", "running", "waiting_children"}:
                raise Pause(row["state"])
            if not c.scalar(
                sa.select(T["projects"].c.id).where(
                    T["projects"].c.id == row["project_id"], T["projects"].c.deleted_at.is_(None)
                )
            ):
                raise Pause("project_unavailable")
            for s in row["sources"]:
                live = (
                    c.execute(
                        sa.select(T["paper_versions"]).where(
                            T["paper_versions"].c.id == UUID(s["version_id"]),
                            T["paper_versions"].c.deleted_at.is_(None),
                        )
                    )
                    .mappings()
                    .first()
                )
                if not live or live["project_id"] != row["project_id"]:
                    raise Pause("source_unavailable")
                parsed = c.scalar(
                    sa.select(T["document_parses"].c.id).where(
                        T["document_parses"].c.id == UUID(s["parse_id"]),
                        T["document_parses"].c.version_id == live["id"],
                        T["document_parses"].c.status == "ready",
                    )
                )
                if not parsed:
                    raise Pause("source_unavailable")
        return dict(row)

    def reserve(self, intent, kind, name, arguments):
        self.check()
        h = digest(canonical(arguments))
        with tenant_transaction(self.owner) as c:
            r = c.execute(sa.select(executions).where(executions.c.id == self.root).with_for_update()).mappings().one()
            old = (
                c.execute(sa.select(calls).where(calls.c.root_id == self.root, calls.c.intent == intent))
                .mappings()
                .first()
            )
            if old:
                if old["input_hash"] != h:
                    raise ContractError("agent_intent_conflict")
                if old["status"] == "succeeded":
                    return old["id"], old["result"]
                raise Pause("needs_reconciliation")
            column = executions.c.model_used if kind == "model" else executions.c.tool_used
            limit = r["policy"]["model_limit" if kind == "model" else "tool_limit"]
            if r[column.name] >= limit:
                raise Pause("budget_exhausted")
            c.execute(executions.update().where(executions.c.id == self.root).values({column.name: column + 1}))
            cid = c.scalar(
                calls.insert()
                .values(
                    owner_id=self.owner,
                    project_id=r["project_id"],
                    root_id=self.root,
                    node_id=self.node,
                    intent=intent,
                    kind=kind,
                    name=name,
                    input_hash=h,
                )
                .returning(calls.c.id)
            )
        return cid, None

    def settle(self, cid, result, status="succeeded", usage=None):
        with tenant_transaction(self.owner) as c:
            c.execute(calls.update().where(calls.c.id == cid).values(status=status, result=result, usage=usage or {}))

    def invoke(self, gateway, intent, operation, args, role="chat", *, wait_seconds: float = 0.0):
        with model_slot(wait_seconds=wait_seconds):
            cid, cached = self.reserve(intent, "model", role + ":" + operation, args)
            if cached is not None:
                return cached
            try:
                receipt = gateway.invoke("agent:" + intent, role, operation, args)
                self.settle(cid, receipt["value"], usage=receipt["usage"])
                return receipt["value"]
            except Exception:
                self.settle(cid, {"reason": "model_result_requires_review"}, "unknown")
                raise
