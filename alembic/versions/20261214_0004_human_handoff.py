"""add handler role and human handoff tables

Revision ID: 20261214_0004
Revises: 20260920_0003
Create Date: 2026-12-14

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261214_0004"
down_revision: str | None = "20260920_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_users_role_valid"), "users", type_="check")
    op.create_check_constraint(
        op.f("ck_users_role_valid"),
        "users",
        "role IN ('requester', 'approver', 'handler')",
    )

    op.create_table(
        "ticket_handoffs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("ticket_id", sa.UUID(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="unclaimed"),
        sa.Column("assignee_id", sa.String(length=128), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("escalation_reason", sa.String(length=500), nullable=True),
        sa.Column("resolution_summary", sa.String(length=4000), nullable=True),
        sa.Column("resolution_outcome", sa.String(length=32), nullable=True),
        sa.Column(
            "evidence_refs",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "status IN ('unclaimed', 'in_progress', 'waiting_user', 'pending_confirmation', 'closed')",
            name=op.f("ck_ticket_handoffs_handoff_status_valid"),
        ),
        sa.CheckConstraint(
            "resolution_outcome IS NULL OR resolution_outcome IN "
            "('succeeded', 'reconciled', 'workaround', 'cannot_complete')",
            name=op.f("ck_ticket_handoffs_handoff_outcome_valid"),
        ),
        sa.CheckConstraint(
            "version >= 1",
            name=op.f("ck_ticket_handoffs_handoff_version_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["assignee_id"],
            ["users.id"],
            name=op.f("fk_ticket_handoffs_assignee_id_users"),
        ),
        sa.ForeignKeyConstraint(
            ["ticket_id"],
            ["tickets.id"],
            name=op.f("fk_ticket_handoffs_ticket_id_tickets"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ticket_handoffs")),
    )
    op.create_index(
        op.f("ix_ticket_handoffs_ticket_id"),
        "ticket_handoffs",
        ["ticket_id"],
        unique=True,
    )
    op.create_index(
        op.f("ix_ticket_handoffs_status"),
        "ticket_handoffs",
        ["status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_ticket_handoffs_assignee_id"),
        "ticket_handoffs",
        ["assignee_id"],
        unique=False,
    )

    op.create_table(
        "ticket_handoff_events",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("ticket_id", sa.UUID(), nullable=False),
        sa.Column("handoff_id", sa.UUID(), nullable=False),
        sa.Column("actor_id", sa.String(length=128), nullable=False),
        sa.Column("actor_role", sa.String(length=16), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("visibility", sa.String(length=16), nullable=False, server_default="public"),
        sa.Column("content", sa.String(length=2000), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "event_type IN ('escalated', 'claimed', 'message', 'request_info', "
            "'resolution_submitted', 'confirmed', 'reopened')",
            name=op.f("ck_ticket_handoff_events_event_type_valid"),
        ),
        sa.CheckConstraint(
            "visibility IN ('public', 'internal')",
            name=op.f("ck_ticket_handoff_events_visibility_valid"),
        ),
        sa.CheckConstraint(
            "actor_role IN ('requester', 'handler', 'system')",
            name=op.f("ck_ticket_handoff_events_actor_role_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["handoff_id"],
            ["ticket_handoffs.id"],
            name=op.f("fk_ticket_handoff_events_handoff_id_ticket_handoffs"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["ticket_id"],
            ["tickets.id"],
            name=op.f("fk_ticket_handoff_events_ticket_id_tickets"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ticket_handoff_events")),
        sa.UniqueConstraint(
            "ticket_id",
            "idempotency_key",
            name=op.f("uq_ticket_handoff_events_ticket_id"),
        ),
    )
    op.create_index(
        op.f("ix_ticket_handoff_events_ticket_id"),
        "ticket_handoff_events",
        ["ticket_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_ticket_handoff_events_handoff_id"),
        "ticket_handoff_events",
        ["handoff_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_ticket_handoff_events_handoff_id"), table_name="ticket_handoff_events")
    op.drop_index(op.f("ix_ticket_handoff_events_ticket_id"), table_name="ticket_handoff_events")
    op.drop_table("ticket_handoff_events")

    op.drop_index(op.f("ix_ticket_handoffs_assignee_id"), table_name="ticket_handoffs")
    op.drop_index(op.f("ix_ticket_handoffs_status"), table_name="ticket_handoffs")
    op.drop_index(op.f("ix_ticket_handoffs_ticket_id"), table_name="ticket_handoffs")
    op.drop_table("ticket_handoffs")

    op.drop_constraint(op.f("ck_users_role_valid"), "users", type_="check")
    op.create_check_constraint(
        op.f("ck_users_role_valid"),
        "users",
        "role IN ('requester', 'approver')",
    )
