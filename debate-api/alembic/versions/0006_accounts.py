"""accounts: many devices per user, linked sign-ins, account deletion

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-23

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)


def _user_id() -> sa.Column:
    return sa.Column("user_id", UUID, sa.ForeignKey("users.id"), nullable=False)


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


def upgrade() -> None:
    op.create_table(
        "user_devices",
        sa.Column("device_id", sa.Text(), primary_key=True),
        _user_id(),
        _created_at(),
    )
    op.create_index("ix_user_devices_user", "user_devices", ["user_id"])
    op.execute(
        "INSERT INTO user_devices (device_id, user_id, created_at) "
        "SELECT device_id, id, created_at FROM users"
    )
    op.drop_column("users", "device_id")
    op.add_column("users", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "users", sa.Column("merged_into", UUID, sa.ForeignKey("users.id"), nullable=True)
    )

    op.create_table(
        "user_identities",
        sa.Column("provider", sa.Text(), primary_key=True),
        sa.Column("subject", sa.Text(), primary_key=True),
        _user_id(),
        sa.Column("client_id", sa.Text(), nullable=False),
        sa.Column("refresh_token", sa.Text(), nullable=True),
        _created_at(),
        sa.UniqueConstraint("user_id", "provider", name="uq_user_identities_user_provider"),
    )

    op.create_table(
        "banned_credentials",
        sa.Column("hash", sa.Text(), primary_key=True),
        _user_id(),
        _created_at(),
    )
    op.create_index("ix_banned_credentials_user", "banned_credentials", ["user_id"])


def downgrade() -> None:
    """Keeps each user's oldest device. Sign-ins and their other devices are lost."""
    op.drop_table("banned_credentials")
    op.drop_table("user_identities")
    op.add_column("users", sa.Column("device_id", sa.Text(), nullable=True))
    op.execute(
        "UPDATE users SET device_id = coalesce((SELECT d.device_id FROM user_devices d "
        "WHERE d.user_id = users.id ORDER BY d.created_at, d.device_id LIMIT 1), "
        "'none:' || id)"
    )
    op.alter_column("users", "device_id", nullable=False)
    op.create_unique_constraint("users_device_id_key", "users", ["device_id"])
    op.drop_column("users", "merged_into")
    op.drop_column("users", "deleted_at")
    op.drop_table("user_devices")
