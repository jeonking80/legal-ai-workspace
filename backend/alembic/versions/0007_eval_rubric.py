"""rubric scores for scenario B drafts"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("eval_run_items", sa.Column("rubric_scores", pg.JSONB))


def downgrade() -> None:
    op.drop_column("eval_run_items", "rubric_scores")
