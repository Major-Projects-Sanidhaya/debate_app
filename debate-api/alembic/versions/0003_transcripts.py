"""transcripts: transcript_segments and fact_checks, written by debate-agent

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-23

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.text("now()"),
    )


def upgrade() -> None:
    op.create_table(
        "transcript_segments",
        sa.Column("match_id", UUID, sa.ForeignKey("matches.id"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("stance", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("start_ms", sa.Integer(), nullable=False),
        sa.Column("end_ms", sa.Integer(), nullable=False),
        _created_at(),
        sa.PrimaryKeyConstraint("match_id", "seq"),
    )

    op.create_table(
        "fact_checks",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("match_id", UUID, sa.ForeignKey("matches.id"), nullable=False),
        sa.Column("request_id", UUID, nullable=False),
        sa.Column("requested_by", UUID, sa.ForeignKey("users.id"), nullable=True),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("speaker_stance", sa.Text(), nullable=False),
        sa.Column("claim", sa.Text(), nullable=False),
        sa.Column("verdict", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("sources", postgresql.JSONB(), nullable=False),
        sa.Column("usage", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("estimated_cost_usd", sa.Numeric(10, 6), nullable=True),
        _created_at(),
    )
    op.create_index("ix_fact_checks_match_created", "fact_checks", ["match_id", "created_at"])


def downgrade() -> None:
    op.drop_table("fact_checks")
    op.drop_table("transcript_segments")
