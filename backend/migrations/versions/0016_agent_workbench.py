"""Composable research runtime; preserves original business catalog."""

from pathlib import Path
from alembic import op

revision = "0016_agent_workbench"
down_revision = "0015_local_inference"
branch_labels = None
depends_on = None


def upgrade():
    op.get_bind().connection.driver_connection.execute(
        (Path(__file__).parents[1] / "sql/0016_agent_workbench.sql").read_text()
    )


def downgrade():
    raise RuntimeError("Use a forward migration; retain research history.")
