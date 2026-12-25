"""budget override grant time and demo window"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in ("override_granted_at", "window_started_at"):
        op.add_column("budget_policies", sa.Column(name, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    for name in ("window_started_at", "override_granted_at"):
        op.drop_column("budget_policies", name)
