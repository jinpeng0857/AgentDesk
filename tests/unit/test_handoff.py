"""Unit tests for Batch 2 human handoff roles, redaction, and handoff cards."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from agents.schemas import ActorContext
from backend.api.errors import ApiError
from backend.api.tickets import _build_handoff_card
from backend.auth.dependencies import require_approver, require_handler
from backend.auth.jwt import build_actor, decode_access_token, issue_access_token
from backend.config import AppSettings
from backend.db.models import (
    TicketHandoffRecord,
    TicketKnowledgeRefRecord,
    TicketRecord,
    ToolOperationRecord,
)
from backend.db.repositories.handoffs import redact_text


def _test_settings() -> AppSettings:
    return AppSettings(
        jwt_secret="unit-test-secret-with-at-least-32-characters-1234",  # type: ignore[arg-type]
        jwt_issuer="agentdesk-test",
        jwt_audience="agentdesk-api",
        jwt_ttl_s=3600,
    )


def test_handler_jwt_roundtrip_and_role_isolation() -> None:
    settings = _test_settings()
    handler = build_actor("user-handler-001", "handler")
    token = issue_access_token(handler, settings)
    decoded = decode_access_token(token.access_token, settings)

    assert decoded == ActorContext(
        user_id="user-handler-001",
        role="handler",
        authenticated=True,
    )
    assert require_handler(decoded) == decoded

    with pytest.raises(ApiError) as exc_info:
        require_approver(decoded)
    assert exc_info.value.status_code == 403

    approver = build_actor("user-approver-001", "approver")
    with pytest.raises(ApiError) as exc_info:
        require_handler(approver)
    assert exc_info.value.status_code == 403


def test_redact_text_masks_secrets_tokens_and_cards() -> None:
    raw = (
        "Reset failed with password=SuperSecret123! "
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc.def "
        "and card 4111-1111-1111-1234"
    )
    cleaned = redact_text(raw)
    assert "SuperSecret123!" not in cleaned
    assert "eyJhbGciOiJIUzI1NiJ9" not in cleaned
    assert "4111-1111-1111-1234" not in cleaned
    assert "***" in cleaned


def test_build_handoff_card_flags_unverified_writes_and_excludes_raw_args() -> None:
    ticket_id = uuid.uuid4()
    now = datetime.now(UTC)
    ticket = TicketRecord(
        id=ticket_id,
        thread_id=str(ticket_id),
        requester_id="user-requester-001",
        user_query="Please reset password with token=secret-tok-999",
        trace_id=uuid.uuid4(),
        status="escalated",
        step_count=4,
        created_at=now,
        updated_at=now,
    )
    handoff = TicketHandoffRecord(
        id=uuid.uuid4(),
        ticket_id=ticket_id,
        status="in_progress",
        assignee_id="user-handler-001",
        version=2,
        escalation_reason="write_outcome_unknown",
        evidence_refs=[],
        claimed_at=now,
        created_at=now,
        updated_at=now,
    )
    op = ToolOperationRecord(
        id=uuid.uuid4(),
        ticket_id=ticket_id,
        operation_id="op-reset-001",
        tool_name="reset_password",
        args_hash="a" * 64,
        idempotency_key="reset_password:op-reset-001",
        status="failed_final",
        result_summary={
            "reconciliation_required": True,
            "error": "WRITE_OUTCOME_UNKNOWN",
        },
        created_at=now,
        updated_at=now,
    )
    kb_ref = TicketKnowledgeRefRecord(
        id=uuid.uuid4(),
        ticket_id=ticket_id,
        position=0,
        document_id="doc-1",
        chunk_id="doc-1:0",
        title="Password Reset SOP",
        content_excerpt="Use self-service reset flow.",
        score=0.88,
    )

    card = _build_handoff_card(ticket, handoff, [op], [kb_ref])
    assert card.has_unverified_writes is True
    assert "secret-tok-999" not in card.request_summary
    assert any("op-reset-001" in item for item in card.pending_items)
    assert any("1 knowledge article" in fact for fact in card.confirmed_facts)
    assert "unverified writes cannot be marked succeeded" in card.suggested_next_step.lower()
