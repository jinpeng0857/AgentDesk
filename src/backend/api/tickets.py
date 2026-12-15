"""Ticket API routes and human handoff collaboration endpoints.

``POST /api/tickets`` writes the ticket and its outbox row in one transaction and
returns HTTP 202. Collaboration endpoints only persist handoff state and events
in PostgreSQL; this module must never start or resume the LangGraph workflow.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal, cast

from fastapi import APIRouter, status

from agents.schemas import ActorContext, Intent, RiskLevel, TicketStatus
from backend.api.dependencies import SessionDep
from backend.api.errors import ApiError
from backend.api.schemas import (
    ErrorEnvelope,
    HandoffCardResponse,
    HandoffClaimRequest,
    HandoffConfirmRequest,
    HandoffEventResponse,
    HandoffEvidenceRef,
    HandoffMessageRequest,
    HandoffQueueItemResponse,
    HandoffResolveRequest,
    KnowledgeRefResponse,
    TicketAcceptedResponse,
    TicketCreateRequest,
    TicketDetailResponse,
    TicketSummaryResponse,
    TraceEventResponse,
)
from backend.auth.dependencies import CurrentActor, HandlerActor
from backend.db.models import (
    TicketHandoffEventRecord,
    TicketHandoffRecord,
    TicketKnowledgeRefRecord,
    TicketRecord,
    ToolOperationRecord,
)
from backend.db.repositories.audit import AuditRepository
from backend.db.repositories.handoffs import (
    HandoffConflictError,
    HandoffForbiddenError,
    HandoffRepository,
    redact_text,
)
from backend.db.repositories.operations import OperationRepository
from backend.db.repositories.outbox import OutboxRepository
from backend.db.repositories.tickets import TicketRepository
from backend.jobs.tickets import start_job_id

router = APIRouter(prefix="/api/tickets", tags=["tickets"])

SUBMISSION_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorEnvelope, "description": "Authentication failed"},
    503: {"model": ErrorEnvelope, "description": "Runtime dependencies are not ready"},
}

QUERY_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorEnvelope, "description": "Authentication failed"},
    404: {"model": ErrorEnvelope, "description": "Ticket not found"},
}

HANDOFF_QUEUE_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorEnvelope, "description": "Authentication failed"},
    403: {"model": ErrorEnvelope, "description": "Forbidden"},
}

HANDOFF_MUTATION_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorEnvelope, "description": "Authentication failed"},
    403: {"model": ErrorEnvelope, "description": "Forbidden"},
    404: {"model": ErrorEnvelope, "description": "Ticket or handoff not found"},
    409: {"model": ErrorEnvelope, "description": "State or version conflict"},
}


def _parse_ticket_uuid(ticket_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(ticket_id)
    except ValueError:
        raise ApiError(
            status_code=404,
            code="TICKET_NOT_FOUND",
            message="Ticket not found",
        ) from None


def _is_unverified_write(operation: ToolOperationRecord) -> bool:
    summary = operation.result_summary
    return isinstance(summary, dict) and summary.get("reconciliation_required") is True


def _parse_evidence_refs(raw_refs: list[dict[str, object]] | None) -> list[HandoffEvidenceRef]:
    refs: list[HandoffEvidenceRef] = []
    if not raw_refs:
        return refs
    for item in raw_refs:
        ref_type = str(item.get("ref_type", "manual"))
        if ref_type not in ("operation", "knowledge", "trace", "manual"):
            ref_type = "manual"
        ref_id = str(item.get("ref_id", "")).strip()
        summary = str(item.get("summary", "")).strip()
        if ref_id and summary:
            refs.append(
                HandoffEvidenceRef(
                    ref_type=cast(Literal["operation", "knowledge", "trace", "manual"], ref_type),
                    ref_id=ref_id[:128],
                    summary=redact_text(summary, max_chars=500) or summary[:500],
                )
            )
    return refs


def _build_handoff_card(
    record: TicketRecord,
    handoff: TicketHandoffRecord,
    operations: list[ToolOperationRecord],
    knowledge_refs: list[TicketKnowledgeRefRecord],
) -> HandoffCardResponse:
    confirmed_facts: list[str] = []
    pending_items: list[str] = []
    has_unverified_writes = False

    if knowledge_refs:
        confirmed_facts.append(f"Matched {len(knowledge_refs)} knowledge article(s)")

    for op in operations:
        if op.status == "succeeded":
            confirmed_facts.append(
                f"Verified write {op.tool_name} succeeded (operation_id={op.operation_id})"
            )
        elif _is_unverified_write(op):
            has_unverified_writes = True
            pending_items.append(
                f"Unverified write requires reconciliation: {op.tool_name} "
                f"(operation_id={op.operation_id})"
            )
        elif op.status in ("failed_final", "failed_retryable", "rejected", "running"):
            pending_items.append(
                f"Incomplete operation {op.tool_name} ({op.status}, operation_id={op.operation_id})"
            )

    if not pending_items and handoff.status != "closed":
        pending_items.append("Manual review and resolution confirmation required")

    if has_unverified_writes:
        suggested_next_step = (
            "Verify downstream state before submitting resolution; "
            "unverified writes cannot be marked succeeded."
        )
    elif handoff.status == "unclaimed":
        suggested_next_step = "Claim this ticket to review context and coordinate with requester."
    elif handoff.status == "waiting_user":
        suggested_next_step = "Wait for requester follow-up before submitting resolution."
    elif handoff.status == "pending_confirmation":
        suggested_next_step = "Wait for requester confirmation to close or reopen this ticket."
    elif handoff.status == "closed":
        suggested_next_step = "Closed after requester confirmation."
    else:
        suggested_next_step = "Complete manual handling and submit resolution with evidence."

    request_summary = redact_text(record.user_query, max_chars=300) or "Redacted request"

    return HandoffCardResponse(
        handoff_id=str(handoff.id),
        ticket_id=str(record.id),
        status=cast(Any, handoff.status),
        assignee_id=handoff.assignee_id,
        version=handoff.version,
        request_summary=request_summary,
        confirmed_facts=confirmed_facts,
        pending_items=pending_items,
        escalation_reason=handoff.escalation_reason,
        suggested_next_step=suggested_next_step,
        has_unverified_writes=has_unverified_writes,
        resolution_summary=handoff.resolution_summary,
        resolution_outcome=cast(Any, handoff.resolution_outcome),
        evidence_refs=_parse_evidence_refs(handoff.evidence_refs),
        claimed_at=handoff.claimed_at,
        resolved_at=handoff.resolved_at,
        closed_at=handoff.closed_at,
        updated_at=handoff.updated_at,
    )


def _serialize_handoff_events(
    events: list[TicketHandoffEventRecord],
) -> list[HandoffEventResponse]:
    return [
        HandoffEventResponse(
            event_id=str(ev.id),
            ticket_id=str(ev.ticket_id),
            actor_id=ev.actor_id,
            actor_role=cast(Any, ev.actor_role),
            event_type=cast(Any, ev.event_type),
            visibility=cast(Any, ev.visibility),
            content=ev.content,
            created_at=ev.created_at,
        )
        for ev in events
    ]


async def _load_ticket_for_actor(
    session: SessionDep,
    ticket_uuid: uuid.UUID,
    actor: ActorContext,
) -> tuple[TicketRecord, bool]:
    repo = TicketRepository(session)
    if actor.role == "handler":
        record = await repo.get_for_handler(ticket_uuid, actor.user_id)
        include_internal = True
    else:
        record = await repo.get_for_requester(ticket_uuid, actor.user_id)
        include_internal = False
    if record is None:
        raise ApiError(status_code=404, code="TICKET_NOT_FOUND", message="Ticket not found")
    return record, include_internal


async def _build_ticket_detail(
    session: SessionDep,
    record: TicketRecord,
    *,
    include_internal: bool,
) -> TicketDetailResponse:
    repo = TicketRepository(session)
    handoff_repo = HandoffRepository(session)
    op_repo = OperationRepository(session)

    refs = await repo.list_knowledge_refs(record.id)
    handoff = await handoff_repo.get_by_ticket_id(record.id)
    handoff_card: HandoffCardResponse | None = None
    handoff_events: list[HandoffEventResponse] = []
    if handoff is not None:
        operations = await op_repo.list_for_ticket(record.id)
        handoff_card = _build_handoff_card(record, handoff, operations, refs)
        raw_events = await handoff_repo.list_events(record.id, include_internal=include_internal)
        handoff_events = _serialize_handoff_events(raw_events)

    return TicketDetailResponse(
        ticket_id=str(record.id),
        requester_id=record.requester_id,
        status=TicketStatus(record.status),
        intent=Intent(record.intent) if record.intent else None,
        risk_level=RiskLevel(record.risk_level) if record.risk_level else None,
        resolution_mode=cast(Any, record.resolution_mode),
        final_response=record.final_response,
        knowledge_refs=[
            KnowledgeRefResponse(
                document_id=ref.document_id,
                chunk_id=ref.chunk_id,
                title=ref.title,
                content_excerpt=ref.content_excerpt,
                score=ref.score,
            )
            for ref in refs
        ],
        handoff=handoff_card,
        handoff_events=handoff_events,
        updated_at=record.updated_at,
    )


@router.post(
    "",
    response_model=TicketAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses=SUBMISSION_RESPONSES,
)
async def create_ticket(
    payload: TicketCreateRequest,
    actor: CurrentActor,
    session: SessionDep,
) -> TicketAcceptedResponse:
    ticket_id = uuid.uuid4()
    trace_id = uuid.uuid4()

    session.add(
        TicketRecord(
            id=ticket_id,
            thread_id=str(ticket_id),
            requester_id=actor.user_id,
            user_query=payload.user_query,
            trace_id=trace_id,
            status=str(TicketStatus.QUEUED),
            step_count=0,
        )
    )
    # Flush the ticket before the outbox row so the foreign key resolves inside
    # the same transaction; both still commit or roll back together.
    await session.flush()
    await OutboxRepository(session).enqueue_start_ticket(
        ticket_id=ticket_id,
        dedupe_key=start_job_id(str(ticket_id)),
    )
    await session.commit()

    return TicketAcceptedResponse(
        ticket_id=str(ticket_id),
        trace_id=str(trace_id),
        status=TicketStatus.QUEUED,
    )


@router.get(
    "",
    response_model=list[TicketSummaryResponse],
    responses={401: {"model": ErrorEnvelope, "description": "Authentication failed"}},
)
async def list_tickets(
    actor: CurrentActor,
    session: SessionDep,
) -> list[TicketSummaryResponse]:
    repo = TicketRepository(session)
    records = await repo.list_for_requester(actor.user_id)
    return [
        TicketSummaryResponse(
            ticket_id=str(record.id),
            status=TicketStatus(record.status),
            intent=Intent(record.intent) if record.intent else None,
            risk_level=RiskLevel(record.risk_level) if record.risk_level else None,
            updated_at=record.updated_at,
        )
        for record in records
    ]


@router.get(
    "/handoffs",
    response_model=list[HandoffQueueItemResponse],
    responses=HANDOFF_QUEUE_RESPONSES,
)
async def list_handoff_queue(
    actor: HandlerActor,
    session: SessionDep,
    scope: Literal["unclaimed", "mine"] = "unclaimed",
) -> list[HandoffQueueItemResponse]:
    handoff_repo = HandoffRepository(session)
    rows = await handoff_repo.list_queue(scope=scope, handler_id=actor.user_id)
    return [
        HandoffQueueItemResponse(
            ticket_id=str(ticket.id),
            handoff_id=str(handoff.id),
            ticket_status=TicketStatus(ticket.status),
            handoff_status=cast(Any, handoff.status),
            assignee_id=handoff.assignee_id,
            version=handoff.version,
            intent=Intent(ticket.intent) if ticket.intent else None,
            risk_level=RiskLevel(ticket.risk_level) if ticket.risk_level else None,
            request_summary=redact_text(ticket.user_query, max_chars=300) or "Redacted request",
            escalation_reason=handoff.escalation_reason,
            updated_at=handoff.updated_at,
        )
        for ticket, handoff in rows
    ]


@router.get(
    "/{ticket_id}",
    response_model=TicketDetailResponse,
    responses=QUERY_RESPONSES,
)
async def get_ticket(
    ticket_id: str,
    actor: CurrentActor,
    session: SessionDep,
) -> TicketDetailResponse:
    ticket_uuid = _parse_ticket_uuid(ticket_id)
    record, include_internal = await _load_ticket_for_actor(session, ticket_uuid, actor)
    return await _build_ticket_detail(session, record, include_internal=include_internal)


@router.get(
    "/{ticket_id}/trace",
    response_model=list[TraceEventResponse],
    responses=QUERY_RESPONSES,
)
async def get_ticket_trace(
    ticket_id: str,
    actor: CurrentActor,
    session: SessionDep,
) -> list[TraceEventResponse]:
    ticket_uuid = _parse_ticket_uuid(ticket_id)
    await _load_ticket_for_actor(session, ticket_uuid, actor)

    repo = TicketRepository(session)
    trace_records = await repo.list_trace_events(ticket_uuid)
    audit_repo = AuditRepository(session)
    tool_call_records = await audit_repo.list_for_ticket(ticket_uuid)

    events: list[TraceEventResponse] = []
    for tr in trace_records:
        events.append(
            TraceEventResponse(
                request_id=tr.request_id,
                ticket_id=str(tr.ticket_id),
                trace_id=str(tr.trace_id),
                actor=cast(Any, tr.actor),
                event_type=tr.event_type,
                summary=tr.summary,
                timestamp=tr.timestamp,
            )
        )

    for tc in tool_call_records:
        events.append(
            TraceEventResponse(
                request_id=tc.request_id,
                ticket_id=str(tc.ticket_id),
                trace_id=str(tc.trace_id),
                actor=cast(Any, tc.agent_id),
                event_type=f"tool_call:{tc.tool_name}",
                summary=f"tool={tc.tool_name} outcome={tc.outcome} latency_ms={tc.latency_ms}",
                timestamp=tc.timestamp,
            )
        )

    events.sort(key=lambda e: (e.timestamp, e.request_id))
    return events


@router.post(
    "/{ticket_id}/handoff/claim",
    response_model=TicketDetailResponse,
    responses=HANDOFF_MUTATION_RESPONSES,
)
async def claim_handoff(
    ticket_id: str,
    payload: HandoffClaimRequest,
    actor: HandlerActor,
    session: SessionDep,
) -> TicketDetailResponse:
    ticket_uuid = _parse_ticket_uuid(ticket_id)
    ticket_repo = TicketRepository(session)
    record = await ticket_repo.get(ticket_uuid)
    if record is None:
        raise ApiError(status_code=404, code="TICKET_NOT_FOUND", message="Ticket not found")
    if record.status != str(TicketStatus.ESCALATED):
        raise ApiError(
            status_code=409,
            code="HANDOFF_NOT_ELIGIBLE",
            message="Only escalated tickets can be claimed for human handoff",
        )

    handoff_repo = HandoffRepository(session)
    existing = await handoff_repo.get_by_ticket_id(ticket_uuid)
    if existing is None:
        raise ApiError(status_code=404, code="HANDOFF_NOT_FOUND", message="Handoff not found")

    try:
        await handoff_repo.claim(
            ticket_uuid,
            handler_id=actor.user_id,
            expected_version=payload.version,
            idempotency_key=payload.request_id,
        )
    except HandoffConflictError as exc:
        raise ApiError(status_code=409, code=exc.code, message=exc.message) from exc

    await session.commit()
    return await _build_ticket_detail(session, record, include_internal=True)


@router.post(
    "/{ticket_id}/handoff/messages",
    response_model=TicketDetailResponse,
    responses=HANDOFF_MUTATION_RESPONSES,
)
async def post_handoff_message(
    ticket_id: str,
    payload: HandoffMessageRequest,
    actor: CurrentActor,
    session: SessionDep,
) -> TicketDetailResponse:
    if actor.role not in ("requester", "handler"):
        raise ApiError(
            status_code=403,
            code="FORBIDDEN",
            message="Only requesters and assigned handlers can post handoff messages",
        )

    ticket_uuid = _parse_ticket_uuid(ticket_id)
    ticket_repo = TicketRepository(session)
    if actor.role == "requester":
        record = await ticket_repo.get_for_requester(ticket_uuid, actor.user_id)
        if record is None:
            raise ApiError(status_code=404, code="TICKET_NOT_FOUND", message="Ticket not found")
        include_internal = False
    else:
        record = await ticket_repo.get(ticket_uuid)
        if record is None:
            raise ApiError(status_code=404, code="TICKET_NOT_FOUND", message="Ticket not found")
        include_internal = True

    handoff_repo = HandoffRepository(session)
    existing = await handoff_repo.get_by_ticket_id(ticket_uuid)
    if existing is None:
        raise ApiError(status_code=404, code="HANDOFF_NOT_FOUND", message="Handoff not found")

    try:
        await handoff_repo.append_message(
            ticket_uuid,
            actor_id=actor.user_id,
            actor_role=actor.role,
            content=payload.content,
            visibility=payload.visibility,
            request_user_info=payload.request_user_info,
            expected_version=payload.version,
            idempotency_key=payload.request_id,
        )
    except HandoffForbiddenError as exc:
        raise ApiError(status_code=403, code="FORBIDDEN", message=exc.message) from exc
    except HandoffConflictError as exc:
        raise ApiError(status_code=409, code=exc.code, message=exc.message) from exc

    await session.commit()
    return await _build_ticket_detail(session, record, include_internal=include_internal)


@router.post(
    "/{ticket_id}/handoff/resolve",
    response_model=TicketDetailResponse,
    responses=HANDOFF_MUTATION_RESPONSES,
)
async def resolve_handoff(
    ticket_id: str,
    payload: HandoffResolveRequest,
    actor: HandlerActor,
    session: SessionDep,
) -> TicketDetailResponse:
    ticket_uuid = _parse_ticket_uuid(ticket_id)
    ticket_repo = TicketRepository(session)
    record = await ticket_repo.get(ticket_uuid)
    if record is None:
        raise ApiError(status_code=404, code="TICKET_NOT_FOUND", message="Ticket not found")

    handoff_repo = HandoffRepository(session)
    existing = await handoff_repo.get_by_ticket_id(ticket_uuid)
    if existing is None:
        raise ApiError(status_code=404, code="HANDOFF_NOT_FOUND", message="Handoff not found")

    op_repo = OperationRepository(session)
    operations = await op_repo.list_for_ticket(ticket_uuid)
    unverified_ops = [op for op in operations if _is_unverified_write(op)]
    if unverified_ops and payload.outcome == "succeeded":
        raise ApiError(
            status_code=409,
            code="UNVERIFIED_WRITE_CONFLICT",
            message=(
                "Cannot mark resolution as succeeded while unverified writes require reconciliation"
            ),
        )

    evidence_payload: list[dict[str, object]] = [
        {
            "ref_type": ref.ref_type,
            "ref_id": ref.ref_id,
            "summary": redact_text(ref.summary, max_chars=500),
        }
        for ref in payload.evidence_refs
    ]
    existing_ref_ids = {str(item["ref_id"]) for item in evidence_payload}
    for op in unverified_ops:
        if op.operation_id not in existing_ref_ids:
            evidence_payload.append(
                {
                    "ref_type": "operation",
                    "ref_id": op.operation_id,
                    "summary": f"Unverified {op.tool_name} operation requiring reconciliation",
                }
            )

    try:
        await handoff_repo.submit_resolution(
            ticket_uuid,
            handler_id=actor.user_id,
            summary=payload.summary,
            outcome=payload.outcome,
            evidence_refs=evidence_payload,
            expected_version=payload.version,
            idempotency_key=payload.request_id,
        )
    except HandoffForbiddenError as exc:
        raise ApiError(status_code=403, code="FORBIDDEN", message=exc.message) from exc
    except HandoffConflictError as exc:
        raise ApiError(status_code=409, code=exc.code, message=exc.message) from exc

    await session.commit()
    return await _build_ticket_detail(session, record, include_internal=True)


@router.post(
    "/{ticket_id}/handoff/confirm",
    response_model=TicketDetailResponse,
    responses=HANDOFF_MUTATION_RESPONSES,
)
async def confirm_handoff(
    ticket_id: str,
    payload: HandoffConfirmRequest,
    actor: CurrentActor,
    session: SessionDep,
) -> TicketDetailResponse:
    if actor.role != "requester":
        raise ApiError(
            status_code=403,
            code="FORBIDDEN",
            message="Only the ticket requester can confirm or reopen resolution",
        )

    ticket_uuid = _parse_ticket_uuid(ticket_id)
    ticket_repo = TicketRepository(session)
    record = await ticket_repo.get_for_requester(ticket_uuid, actor.user_id)
    if record is None:
        raise ApiError(status_code=404, code="TICKET_NOT_FOUND", message="Ticket not found")

    handoff_repo = HandoffRepository(session)
    existing = await handoff_repo.get_by_ticket_id(ticket_uuid)
    if existing is None:
        raise ApiError(status_code=404, code="HANDOFF_NOT_FOUND", message="Handoff not found")

    try:
        await handoff_repo.confirm_or_reopen(
            ticket_uuid,
            requester_id=actor.user_id,
            decision=payload.decision,
            comment=payload.comment,
            expected_version=payload.version,
            idempotency_key=payload.request_id,
        )
    except HandoffConflictError as exc:
        raise ApiError(status_code=409, code=exc.code, message=exc.message) from exc

    await session.commit()
    return await _build_ticket_detail(session, record, include_internal=False)
