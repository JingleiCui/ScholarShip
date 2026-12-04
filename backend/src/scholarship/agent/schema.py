"""New runtime metadata kept separate from frozen business catalog."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID, JSONB

meta = sa.MetaData(schema="agent_workbench")


def table(name, *columns, constraints=()):
    return sa.Table(
        name,
        meta,
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("owner_id", UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        *columns,
        *constraints,
    )


def j(name, default="{}"):
    return sa.Column(name, JSONB, nullable=False, server_default=sa.text("'" + default + "'::jsonb"))


def u(name, nullable=False):
    return sa.Column(name, UUID(as_uuid=True), nullable=nullable)


sessions = table("sessions", j("context"), sa.Column("revision", sa.Integer, nullable=False, server_default="0"))
executions = table(
    "executions",
    u("session_id"),
    sa.Column("goal", sa.Text, nullable=False),
    sa.Column("state", sa.Text, nullable=False, server_default="queued"),
    j("plan"),
    j("policy"),
    j("sources", "[]"),
    j("constraints"),
    j("memory_snapshot", "[]"),
    j("context"),
    j("metrics"),
    sa.Column("model_used", sa.Integer, nullable=False, server_default="0"),
    sa.Column("tool_used", sa.Integer, nullable=False, server_default="0"),
    sa.Column("revision", sa.Integer, nullable=False, server_default="0"),
    sa.Column("started_at", sa.DateTime(timezone=True)),
    sa.Column("deadline", sa.DateTime(timezone=True)),
    u("predecessor_id", True),
    j("error"),
)
nodes = table(
    "nodes",
    u("root_id"),
    sa.Column("key", sa.Text, nullable=False),
    sa.Column("capability", sa.Text, nullable=False),
    sa.Column("role", sa.Text, nullable=False),
    j("dependencies", "[]"),
    j("inputs"),
    j("output"),
    j("error"),
    sa.Column("status", sa.Text, nullable=False, server_default="pending"),
    constraints=(sa.UniqueConstraint("root_id", "key"),),
)
deliverables = table(
    "deliverables",
    u("root_id"),
    u("node_id"),
    sa.Column("kind", sa.Text, nullable=False),
    j("body"),
    j("inputs", "[]"),
    j("sources", "[]"),
    sa.Column("review", sa.Text, nullable=False, server_default="unreviewed"),
    sa.Column("content_hash", sa.String(64), nullable=False),
    constraints=(sa.UniqueConstraint("root_id", "node_id"),),
)
calls = table(
    "calls",
    u("root_id"),
    u("node_id", True),
    sa.Column("intent", sa.Text, nullable=False),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("input_hash", sa.String(64), nullable=False),
    sa.Column("status", sa.Text, nullable=False, server_default="reserved"),
    j("result"),
    j("usage"),
    constraints=(sa.UniqueConstraint("root_id", "intent"),),
)
memories = table(
    "memories",
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("subject", sa.Text, nullable=False),
    j("body"),
    j("sources", "[]"),
    sa.Column("revision", sa.Integer, nullable=False, server_default="1"),
    sa.Column("active", sa.Boolean, nullable=False, server_default="true"),
    u("previous_id", True),
)
approvals = table(
    "approvals",
    u("root_id"),
    u("node_id", True),
    j("request"),
    j("response"),
    sa.Column("status", sa.Text, nullable=False, server_default="pending"),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
)
tables = {t.name: t for t in meta.tables.values()}
