"""nuance: fact_checks.depth, explanation and key_points

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-23

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "fact_checks",
        sa.Column("depth", sa.Text(), nullable=False, server_default=sa.text("'quick'")),
    )
    op.add_column("fact_checks", sa.Column("explanation", sa.Text(), nullable=True))
    op.add_column(
        "fact_checks",
        sa.Column("key_points", postgresql.JSONB(none_as_null=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("fact_checks", "key_points")
    op.drop_column("fact_checks", "explanation")
    op.drop_column("fact_checks", "depth")
