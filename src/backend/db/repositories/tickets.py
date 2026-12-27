"""Ticket projection persistence.

The projection is the API read model. It is written by the Worker from completed
graph state and can be rebuilt from checkpoints, so the API never reads raw
checkpoint blobs.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from agents.schemas import TicketState, ToolOutcome
from backend.db.models import (
    TicketHandoffRecord,
    TicketKnowledgeRefRecord,
    TicketRecord,
    TraceEventRecord,
)
from backend.db.repositories.handoffs import HandoffRepository
from backend.graph.edges import MAX_STEPS


def _extract_escalation_reason(state: TicketState) -> str | None:
    """Derive a structured, redacted escalation reason for human handoff."""
    tool_results = state.get("tool_results") or []
    if tool_results:
        last_tool = tool_results[-1]
        if last_tool.error_code == "WRITE_OUTCOME_UNKNOWN":
            op_id = last_tool.operation_id or "unknown"
            return f"write_outcome_unknown:{last_tool.tool_name}:{op_id}"
        if last_tool.outcome is ToolOutcome.TIMED_OUT:
            return f"tool_timeout:{last_tool.tool_name}"
        if last_tool.outcome is ToolOutcome.FAILED_FINAL:
            err = last_tool.error_code or "failed"
            return f"tool_failed:{last_tool.tool_name}:{err}"

    if state["step_count"] >= MAX_STEPS:
        return f"max_steps_reached:{MAX_STEPS}"

    routing = state.get("routing_decision")
    if routing is not None and (routing.escalate or routing.confidence < 0.7):
        return (
            f"supervisor_escalate:{routing.reason_code}:"
            f"confidence={routing.confidence:.2f}"
        )

    history = state.get("agent_history") or []
    for step in reversed(history):
        if step.action and step.action != "escalate_ticket":
            return step.action[:500]

    risk = state.get("risk_decision")
    if risk is not None:
        return str(risk.reason_code)

    if history:
        return history[-1].action[:500]
    return None


class TicketRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, record: TicketRecord) -> TicketRecord:
        self._session.add(record)
        await self._session.flush()
        return record

    async def get(self, ticket_id: uuid.UUID) -> TicketRecord | None:
        return await self._session.get(TicketRecord, ticket_id)

    async def get_for_requester(
        self, ticket_id: uuid.UUID, requester_id: str
    ) -> TicketRecord | None:
        result = await self._session.execute(
            select(TicketRecord).where(
                TicketRecord.id == ticket_id,
                TicketRecord.requester_id == requester_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_for_handler(
        self, ticket_id: uuid.UUID, handler_id: str
    ) -> TicketRecord | None:
        result = await self._session.execute(
            select(TicketRecord)
            .join(TicketHandoffRecord, TicketHandoffRecord.ticket_id == TicketRecord.id)
            .where(
                TicketRecord.id == ticket_id,
                TicketRecord.status == "escalated",
                (
                    (TicketHandoffRecord.status == "unclaimed")
                    & (TicketHandoffRecord.assignee_id.is_(None))
                )
                | (TicketHandoffRecord.assignee_id == handler_id),
            )
        )
        return result.scalar_one_or_none()

    async def list_for_requester(
        self, requester_id: str, *, limit: int = 50
    ) -> list[TicketRecord]:
        result = await self._session.execute(
            select(TicketRecord)
            .where(TicketRecord.requester_id == requester_id)
            .order_by(TicketRecord.created_at.desc(), TicketRecord.id.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def list_knowledge_refs(
        self, ticket_id: uuid.UUID
    ) -> list[TicketKnowledgeRefRecord]:
        result = await self._session.execute(
            select(TicketKnowledgeRefRecord)
            .where(TicketKnowledgeRefRecord.ticket_id == ticket_id)
            .order_by(TicketKnowledgeRefRecord.position)
        )
        return list(result.scalars().all())

    async def sync_projection(
        self,
        state: TicketState,
        *,
        synced_ref_count: int = 0,
        synced_step_count: int = 0,
    ) -> None:
        """Upsert ticket fields, citations and newly observed agent steps together."""
        ticket_id = uuid.UUID(state["ticket_id"])
        record = await self._session.get(TicketRecord, ticket_id, with_for_update=True)
        if record is None:
            raise LookupError(f"ticket {ticket_id} disappeared before projection sync")

        incoming_status = str(state["status"])
        terminal_statuses = {"resolved", "escalated", "rejected", "failed", "expired"}
        if record.status in terminal_statuses and incoming_status not in terminal_statuses:
            # Ignore stale/late worker projections once a ticket has reached a terminal state.
            return

        record.status = incoming_status
        record.step_count = state["step_count"]
        record.intent = str(state["intent"]) if state["intent"] is not None else None
        record.resolution_mode = (
            str(state["resolution_mode"]) if state["resolution_mode"] is not None else None
        )
        record.final_response = state["final_response"]
        risk = state["risk_decision"]
        record.risk_level = str(risk.risk_level) if risk is not None else None

        if incoming_status == "escalated":
            escalation_reason = _extract_escalation_reason(state)
            await HandoffRepository(self._session).ensure_for_escalated(
                ticket_id,
                escalation_reason=escalation_reason,
            )

        new_refs = state["knowledge_refs"][synced_ref_count:]
        if new_refs:
            # Deduplicate by chunk_id within one INSERT statement so PostgreSQL
            # ON CONFLICT DO UPDATE cannot hit CardinalityViolationError.
            deduped_refs: dict[str, dict[str, object]] = {}
            for offset, ref in enumerate(new_refs):
                deduped_refs[ref.chunk_id] = {
                    "ticket_id": ticket_id,
                    "position": synced_ref_count + offset,
                    "document_id": ref.document_id,
                    "chunk_id": ref.chunk_id,
                    "title": ref.title,
                    "content_excerpt": ref.content_excerpt,
                    "score": ref.score,
                }
            ref_insert = pg_insert(TicketKnowledgeRefRecord).values(list(deduped_refs.values()))
            await self._session.execute(
                ref_insert.on_conflict_do_update(
                    index_elements=[
                        TicketKnowledgeRefRecord.ticket_id,
                        TicketKnowledgeRefRecord.chunk_id,
                    ],
                    set_={"position": ref_insert.excluded.position},
                )
            )

        new_steps = state["agent_history"][synced_step_count:]
        if new_steps:
            trace_uuid = uuid.UUID(state["trace_id"])
            step_rows = [
                {
                    "request_id": f"step-{step.step}",
                    "ticket_id": ticket_id,
                    "trace_id": trace_uuid,
                    "actor": step.actor,
                    "event_type": "agent_step",
                    "summary": step.action,
                    "timestamp": step.timestamp,
                }
                for step in new_steps
            ]
            await self._session.execute(
                pg_insert(TraceEventRecord)
                .values(step_rows)
                .on_conflict_do_nothing(
                    index_elements=[
                        TraceEventRecord.ticket_id,
                        TraceEventRecord.request_id,
                    ]
                )
            )

        await self._session.flush()

    async def list_trace_events(
        self, ticket_id: uuid.UUID
    ) -> list[TraceEventRecord]:
        result = await self._session.execute(
            select(TraceEventRecord)
            .where(TraceEventRecord.ticket_id == ticket_id)
            .order_by(TraceEventRecord.timestamp.asc(), TraceEventRecord.request_id.asc())
        )
        return list(result.scalars().all())
