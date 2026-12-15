"""Human handoff persistence and collaboration state transitions.

Handoff records live alongside ``tickets`` and are never overwritten by graph
projection syncs. Graph status remains owned by the Dispatcher; human
collaboration progresses independently once a ticket is ``escalated``.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import (
    TicketHandoffEventRecord,
    TicketHandoffRecord,
    TicketRecord,
)

MASK = "***"
_SENSITIVE_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|credential|authorization)\b\s*[:=]\s*\S+"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]+")
_CARD_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")


def redact_text(value: str, *, max_chars: int = 2_000) -> str:
    """Redact common credential/secret patterns before persisting or exposing text."""
    sanitized = _BEARER_RE.sub(f"Bearer {MASK}", value)
    sanitized = _SENSITIVE_ASSIGNMENT_RE.sub(lambda m: f"{m.group(1)}={MASK}", sanitized)
    sanitized = _CARD_RE.sub(MASK, sanitized)
    return sanitized.strip()[:max_chars]


class HandoffConflictError(Exception):
    """Optimistic lock conflict or invalid collaboration state transition."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class HandoffForbiddenError(Exception):
    """Caller is not permitted to perform the requested handoff operation."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class HandoffRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_ticket_id(self, ticket_id: uuid.UUID) -> TicketHandoffRecord | None:
        result = await self._session.execute(
            select(TicketHandoffRecord).where(TicketHandoffRecord.ticket_id == ticket_id)
        )
        return result.scalar_one_or_none()

    async def get_event_by_idempotency_key(
        self, ticket_id: uuid.UUID, idempotency_key: str
    ) -> TicketHandoffEventRecord | None:
        result = await self._session.execute(
            select(TicketHandoffEventRecord).where(
                TicketHandoffEventRecord.ticket_id == ticket_id,
                TicketHandoffEventRecord.idempotency_key == idempotency_key,
            )
        )
        return result.scalar_one_or_none()

    async def ensure_for_escalated(
        self,
        ticket_id: uuid.UUID,
        *,
        escalation_reason: str | None = None,
    ) -> TicketHandoffRecord:
        """Idempotently create an unclaimed handoff for an escalated ticket.

        Existing handoff records are never modified so late worker projections
        cannot overwrite human progress.
        """
        now = datetime.now(UTC)
        reason_clean = (
            redact_text(escalation_reason, max_chars=500) if escalation_reason else None
        )
        handoff_id = uuid.uuid4()
        insert_stmt = (
            pg_insert(TicketHandoffRecord)
            .values(
                id=handoff_id,
                ticket_id=ticket_id,
                status="unclaimed",
                assignee_id=None,
                version=1,
                escalation_reason=reason_clean,
                evidence_refs=[],
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=[TicketHandoffRecord.ticket_id])
        )
        await self._session.execute(insert_stmt)

        record = await self.get_by_ticket_id(ticket_id)
        if record is None:
            raise LookupError(f"handoff for ticket {ticket_id} could not be created")

        event_content = reason_clean or "Automatic workflow escalated to human handoff queue."
        event_stmt = (
            pg_insert(TicketHandoffEventRecord)
            .values(
                id=uuid.uuid4(),
                ticket_id=ticket_id,
                handoff_id=record.id,
                actor_id="system",
                actor_role="system",
                event_type="escalated",
                visibility="public",
                content=event_content[:2_000],
                idempotency_key=f"escalated:{ticket_id}",
                created_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    TicketHandoffEventRecord.ticket_id,
                    TicketHandoffEventRecord.idempotency_key,
                ]
            )
        )
        await self._session.execute(event_stmt)
        await self._session.flush()
        return record

    async def list_queue(
        self,
        *,
        scope: Literal["unclaimed", "mine"],
        handler_id: str,
        limit: int = 50,
    ) -> list[tuple[TicketRecord, TicketHandoffRecord]]:
        stmt = (
            select(TicketRecord, TicketHandoffRecord)
            .join(TicketHandoffRecord, TicketHandoffRecord.ticket_id == TicketRecord.id)
            .where(TicketRecord.status == "escalated")
        )
        if scope == "unclaimed":
            stmt = stmt.where(
                TicketHandoffRecord.status == "unclaimed",
                TicketHandoffRecord.assignee_id.is_(None),
            )
        else:
            stmt = stmt.where(TicketHandoffRecord.assignee_id == handler_id)

        stmt = stmt.order_by(
            TicketHandoffRecord.updated_at.desc(),
            TicketHandoffRecord.id.desc(),
        ).limit(limit)
        result = await self._session.execute(stmt)
        return [(row[0], row[1]) for row in result.all()]

    async def list_events(
        self,
        ticket_id: uuid.UUID,
        *,
        include_internal: bool,
    ) -> list[TicketHandoffEventRecord]:
        stmt = select(TicketHandoffEventRecord).where(
            TicketHandoffEventRecord.ticket_id == ticket_id
        )
        if not include_internal:
            stmt = stmt.where(TicketHandoffEventRecord.visibility == "public")
        stmt = stmt.order_by(
            TicketHandoffEventRecord.created_at.asc(),
            TicketHandoffEventRecord.id.asc(),
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def claim(
        self,
        ticket_id: uuid.UUID,
        *,
        handler_id: str,
        expected_version: int,
        idempotency_key: str,
    ) -> TicketHandoffRecord:
        existing_event = await self.get_event_by_idempotency_key(ticket_id, idempotency_key)
        if existing_event is not None:
            if existing_event.actor_id != handler_id or existing_event.event_type != "claimed":
                raise HandoffConflictError(
                    "HANDOFF_CONFLICT",
                    "Idempotency key was already used by another handoff action",
                )
            record = await self.get_by_ticket_id(ticket_id)
            if record is None:
                raise LookupError(f"handoff for ticket {ticket_id} not found")
            return record

        now = datetime.now(UTC)
        stmt = (
            update(TicketHandoffRecord)
            .where(
                TicketHandoffRecord.ticket_id == ticket_id,
                TicketHandoffRecord.status == "unclaimed",
                TicketHandoffRecord.assignee_id.is_(None),
                TicketHandoffRecord.version == expected_version,
            )
            .values(
                status="in_progress",
                assignee_id=handler_id,
                version=TicketHandoffRecord.version + 1,
                claimed_at=now,
                updated_at=now,
            )
            .returning(TicketHandoffRecord.id)
        )
        result = await self._session.execute(stmt)
        claimed_id = result.scalar_one_or_none()
        if claimed_id is None:
            raise HandoffConflictError(
                "HANDOFF_CLAIM_CONFLICT",
                "Ticket has already been claimed or its version has changed",
            )

        self._session.add(
            TicketHandoffEventRecord(
                ticket_id=ticket_id,
                handoff_id=claimed_id,
                actor_id=handler_id,
                actor_role="handler",
                event_type="claimed",
                visibility="public",
                content=f"Handler {handler_id} claimed the ticket.",
                idempotency_key=idempotency_key,
                created_at=now,
            )
        )
        await self._session.flush()
        record = await self.get_by_ticket_id(ticket_id)
        if record is None:
            raise LookupError(f"handoff for ticket {ticket_id} not found after claim")
        await self._session.refresh(record)
        return record

    async def append_message(
        self,
        ticket_id: uuid.UUID,
        *,
        actor_id: str,
        actor_role: Literal["requester", "handler"],
        content: str,
        visibility: Literal["public", "internal"],
        request_user_info: bool,
        expected_version: int,
        idempotency_key: str,
    ) -> TicketHandoffRecord:
        existing_event = await self.get_event_by_idempotency_key(ticket_id, idempotency_key)
        if existing_event is not None:
            if existing_event.actor_id != actor_id:
                raise HandoffConflictError(
                    "HANDOFF_CONFLICT",
                    "Idempotency key was already used by another actor",
                )
            record = await self.get_by_ticket_id(ticket_id)
            if record is None:
                raise LookupError(f"handoff for ticket {ticket_id} not found")
            return record

        result = await self._session.execute(
            select(TicketHandoffRecord)
            .where(TicketHandoffRecord.ticket_id == ticket_id)
            .with_for_update()
        )
        record = result.scalar_one_or_none()
        if record is None:
            raise LookupError(f"handoff for ticket {ticket_id} not found")

        if actor_role == "handler":
            if record.assignee_id != actor_id:
                raise HandoffForbiddenError("Only the assigned handler can update this handoff")
            if record.status not in ("in_progress", "waiting_user"):
                raise HandoffConflictError(
                    "HANDOFF_STATE_CONFLICT",
                    f"Handler cannot post messages while handoff is {record.status}",
                )
            if request_user_info and visibility != "public":
                raise HandoffConflictError(
                    "HANDOFF_INVALID_VISIBILITY",
                    "Requests for user information must be public",
                )
            next_status = "waiting_user" if request_user_info else record.status
            event_type = "request_info" if request_user_info else "message"
        else:
            if visibility != "public":
                raise HandoffForbiddenError("Requesters cannot post internal notes")
            if request_user_info:
                raise HandoffForbiddenError("Requesters cannot request user information")
            if record.status not in ("in_progress", "waiting_user"):
                raise HandoffConflictError(
                    "HANDOFF_STATE_CONFLICT",
                    f"Requester cannot reply while handoff is {record.status}",
                )
            next_status = "in_progress"
            event_type = "message"

        if record.version != expected_version:
            raise HandoffConflictError(
                "HANDOFF_VERSION_CONFLICT",
                f"Version mismatch: expected {record.version}, got {expected_version}",
            )

        now = datetime.now(UTC)
        record.status = next_status
        record.version += 1
        record.updated_at = now
        self._session.add(
            TicketHandoffEventRecord(
                ticket_id=ticket_id,
                handoff_id=record.id,
                actor_id=actor_id,
                actor_role=actor_role,
                event_type=event_type,
                visibility=visibility,
                content=redact_text(content, max_chars=2_000),
                idempotency_key=idempotency_key,
                created_at=now,
            )
        )
        await self._session.flush()
        return record

    async def submit_resolution(
        self,
        ticket_id: uuid.UUID,
        *,
        handler_id: str,
        summary: str,
        outcome: Literal["succeeded", "reconciled", "workaround", "cannot_complete"],
        evidence_refs: list[dict[str, object]],
        expected_version: int,
        idempotency_key: str,
    ) -> TicketHandoffRecord:
        existing_event = await self.get_event_by_idempotency_key(ticket_id, idempotency_key)
        if existing_event is not None:
            if (
                existing_event.actor_id != handler_id
                or existing_event.event_type != "resolution_submitted"
            ):
                raise HandoffConflictError(
                    "HANDOFF_CONFLICT",
                    "Idempotency key was already used by another handoff action",
                )
            record = await self.get_by_ticket_id(ticket_id)
            if record is None:
                raise LookupError(f"handoff for ticket {ticket_id} not found")
            return record

        result = await self._session.execute(
            select(TicketHandoffRecord)
            .where(TicketHandoffRecord.ticket_id == ticket_id)
            .with_for_update()
        )
        record = result.scalar_one_or_none()
        if record is None:
            raise LookupError(f"handoff for ticket {ticket_id} not found")

        if record.assignee_id != handler_id:
            raise HandoffForbiddenError("Only the assigned handler can submit resolution")
        if record.status != "in_progress":
            raise HandoffConflictError(
                "HANDOFF_STATE_CONFLICT",
                f"Cannot submit resolution while handoff is {record.status}",
            )
        if record.version != expected_version:
            raise HandoffConflictError(
                "HANDOFF_VERSION_CONFLICT",
                f"Version mismatch: expected {record.version}, got {expected_version}",
            )

        now = datetime.now(UTC)
        sanitized_summary = redact_text(summary, max_chars=4_000)
        record.status = "pending_confirmation"
        record.resolution_summary = sanitized_summary
        record.resolution_outcome = outcome
        record.evidence_refs = evidence_refs
        record.resolved_at = now
        record.version += 1
        record.updated_at = now
        self._session.add(
            TicketHandoffEventRecord(
                ticket_id=ticket_id,
                handoff_id=record.id,
                actor_id=handler_id,
                actor_role="handler",
                event_type="resolution_submitted",
                visibility="public",
                content=sanitized_summary[:2_000],
                idempotency_key=idempotency_key,
                created_at=now,
            )
        )
        await self._session.flush()
        return record

    async def confirm_or_reopen(
        self,
        ticket_id: uuid.UUID,
        *,
        requester_id: str,
        decision: Literal["confirm", "reopen"],
        comment: str | None,
        expected_version: int,
        idempotency_key: str,
    ) -> TicketHandoffRecord:
        existing_event = await self.get_event_by_idempotency_key(ticket_id, idempotency_key)
        if existing_event is not None:
            if existing_event.actor_id != requester_id or existing_event.event_type not in (
                "confirmed",
                "reopened",
            ):
                raise HandoffConflictError(
                    "HANDOFF_CONFLICT",
                    "Idempotency key was already used by another handoff action",
                )
            record = await self.get_by_ticket_id(ticket_id)
            if record is None:
                raise LookupError(f"handoff for ticket {ticket_id} not found")
            return record

        result = await self._session.execute(
            select(TicketHandoffRecord)
            .where(TicketHandoffRecord.ticket_id == ticket_id)
            .with_for_update()
        )
        record = result.scalar_one_or_none()
        if record is None:
            raise LookupError(f"handoff for ticket {ticket_id} not found")

        if record.status != "pending_confirmation":
            raise HandoffConflictError(
                "HANDOFF_STATE_CONFLICT",
                f"Cannot {decision} while handoff is {record.status}",
            )
        if record.version != expected_version:
            raise HandoffConflictError(
                "HANDOFF_VERSION_CONFLICT",
                f"Version mismatch: expected {record.version}, got {expected_version}",
            )

        now = datetime.now(UTC)
        if decision == "confirm":
            record.status = "closed"
            record.closed_at = now
            event_type = "confirmed"
            default_content = "Requester confirmed the issue is resolved."
        else:
            record.status = "in_progress"
            record.resolved_at = None
            event_type = "reopened"
            default_content = "Requester reported the issue is still unresolved."

        record.version += 1
        record.updated_at = now
        event_content = redact_text(comment, max_chars=2_000) if comment else default_content
        self._session.add(
            TicketHandoffEventRecord(
                ticket_id=ticket_id,
                handoff_id=record.id,
                actor_id=requester_id,
                actor_role="requester",
                event_type=event_type,
                visibility="public",
                content=event_content,
                idempotency_key=idempotency_key,
                created_at=now,
            )
        )
        await self._session.flush()
        return record
