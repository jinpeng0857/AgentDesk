"""reliable write evidence columns and reconciliation operation statuses

Revision ID: 20261225_0005
Revises: 20261214_0004
Create Date: 2026-12-25

Extends ``tool_operations.status`` with ``needs_reconciliation`` and ``reconciled``,
and adds nullable ``operation_id`` evidence columns (with partial unique indexes)
to business write tables so write verification binds directly to the operation ledger.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261225_0005"
down_revision: str | None = "20261214_0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(
        op.f("ck_tool_operations_tool_op_status_valid"),
        "tool_operations",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_tool_operations_tool_op_status_valid"),
        "tool_operations",
        "status IN ('pending', 'running', 'succeeded', 'failed_retryable', "
        "'failed_final', 'rejected', 'needs_reconciliation', 'reconciled')",
    )

    op.add_column(
        "users",
        sa.Column("last_reset_operation_id", sa.String(length=128), nullable=True),
    )
    op.create_index(
        op.f("ix_users_last_reset_operation_id"),
        "users",
        ["last_reset_operation_id"],
        unique=False,
    )

    op.add_column(
        "refunds",
        sa.Column("operation_id", sa.String(length=128), nullable=True),
    )
    op.create_index(
        "ix_refunds_operation_id_unique",
        "refunds",
        ["operation_id"],
        unique=True,
        postgresql_where=sa.text("operation_id IS NOT NULL"),
    )

    op.add_column(
        "access_requests",
        sa.Column("operation_id", sa.String(length=128), nullable=True),
    )
    op.create_index(
        "ix_access_requests_operation_id_unique",
        "access_requests",
        ["operation_id"],
        unique=True,
        postgresql_where=sa.text("operation_id IS NOT NULL"),
    )

    op.add_column(
        "downstream_tickets",
        sa.Column("operation_id", sa.String(length=128), nullable=True),
    )
    op.create_index(
        "ix_downstream_tickets_operation_id_unique",
        "downstream_tickets",
        ["operation_id"],
        unique=True,
        postgresql_where=sa.text("operation_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_downstream_tickets_operation_id_unique", table_name="downstream_tickets")
    op.drop_column("downstream_tickets", "operation_id")

    op.drop_index("ix_access_requests_operation_id_unique", table_name="access_requests")
    op.drop_column("access_requests", "operation_id")

    op.drop_index("ix_refunds_operation_id_unique", table_name="refunds")
    op.drop_column("refunds", "operation_id")

    op.drop_index(op.f("ix_users_last_reset_operation_id"), table_name="users")
    op.drop_column("users", "last_reset_operation_id")

    op.drop_constraint(
        op.f("ck_tool_operations_tool_op_status_valid"),
        "tool_operations",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_tool_operations_tool_op_status_valid"),
        "tool_operations",
        "status IN ('pending', 'running', 'succeeded', 'failed_retryable', "
        "'failed_final', 'rejected')",
    )
