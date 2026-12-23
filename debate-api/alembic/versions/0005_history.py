"""history: per-user removal, purge marker, and transcript_analyses

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-23

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)


def _timestamp(name: str, **kwargs) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), **kwargs)


def upgrade() -> None:
    for name in ("pro_removed_at", "con_removed_at", "purged_at"):
        op.add_column("matches", _timestamp(name, nullable=True))
    op.create_index("ix_matches_pro_started", "matches", ["user_pro", "started_at"])
    op.create_index("ix_matches_con_started", "matches", ["user_con", "started_at"])

    op.create_table(
        "transcript_analyses",
        sa.Column("match_id", UUID, sa.ForeignKey("matches.id"), primary_key=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("requested_by", UUID, sa.ForeignKey("users.id"), nullable=False),
        _timestamp("requested_at", nullable=False),
        _timestamp("finished_at", nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("result", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("usage", postgresql.JSONB(none_as_null=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("transcript_analyses")
    op.drop_index("ix_matches_con_started", "matches")
    op.drop_index("ix_matches_pro_started", "matches")
    for name in ("purged_at", "con_removed_at", "pro_removed_at"):
        op.drop_column("matches", name)
