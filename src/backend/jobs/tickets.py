"""Ticket jobs executed by the ARQ worker."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, cast

from arq import Retry
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agents.context import ModelClient
from agents.schemas import TicketState, TicketStatus
from backend.config import AppSettings
from backend.db.models import TicketRecord
from backend.db.repositories.approvals import ApprovalConflictError, ApprovalRepository
from backend.db.repositories.audit import AuditRepository
from backend.db.repositories.tickets import TicketRepository
from backend.governance.audit import ToolAttempt
from backend.governance.executor import ReadToolExecutor, ToolAdapters
from backend.graph.builder import build_ticket_graph
from backend.graph.context import GraphContext
from backend.graph.edges import TERMINAL_STATUSES, advance_dispatch
from backend.graph.state import initial_ticket_state
from backend.integrations.knowledge_store import ChromaKnowledgeStore
from backend.integrations.model_client import (
    ModelOutputInvalid,
    ModelTransportError,
)
from backend.integrations.prompt_loader import LoadedPrompt
from backend.integrations.tool_adapters import (
    DisabledAccessRequestService,
    DisabledCredentialService,
    DisabledRefundService,
    DisabledTicketService,
)
from backend.jobs.context import WorkerContext
from tools.context import KnowledgeStore

START_TICKET_JOB = "start_ticket"
RESUME_TICKET_JOB = "resume_ticket"
MAX_MODEL_TRANSPORT_JOB_TRIES = 3
MODEL_TRANSPORT_RETRY_DELAY_S = 5


def start_job_id(ticket_id: str) -> str:
    """Deterministic job ID: repeat delivery cannot create a second logical run."""
    return f"start:{ticket_id}"


def resume_job_id(approval_id: str, version: int) -> str:
    """Deterministic job ID: repeat delivery cannot create a second logical resume run."""
    return f"resume:{approval_id}:{version}"


def worker_context(ctx: dict[str, Any]) -> WorkerContext:
    context = ctx.get("worker")
    if not isinstance(context, WorkerContext):
        raise RuntimeError("worker context has not been initialised")
    return context


class WorkerAuditSink:
    """Audit sink that persists tool call attempts via session_factory."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def record(self, attempt: ToolAttempt) -> None:
        async with self._session_factory() as session:
            repo = AuditRepository(session)
            await repo.record_tool_call(
                request_id=attempt.request_id,
                ticket_id=attempt.ticket_id,
                trace_id=attempt.trace_id,
                operation_id=attempt.operation_id,
                agent_id=attempt.agent_id,
                tool_name=attempt.tool_name,
                args_summary=attempt.args_summary,
                result_summary=attempt.result_summary,
                outcome=str(attempt.outcome),
                latency_ms=attempt.latency_ms,
                retry_count=attempt.retry_count,
            )
            await session.commit()


def create_default_adapters(
    settings: AppSettings,
    *,
    knowledge_store: KnowledgeStore | None = None,
) -> ToolAdapters:
    return ToolAdapters(
        knowledge=knowledge_store or ChromaKnowledgeStore(settings.chroma_path),
        user=cast(Any, None),
        order=cast(Any, None),
        service=cast(Any, None),
        credential=DisabledCredentialService(),
        refund=DisabledRefundService(),
        ticket=DisabledTicketService(),
        access_request=DisabledAccessRequestService(),
    )


def _projection_fingerprint(state: TicketState) -> tuple[object, ...]:
    risk = state.get("risk_decision")
    return (
        str(state["status"]),
        state["step_count"],
        str(state["intent"]) if state.get("intent") is not None else None,
        str(state["resolution_mode"]) if state.get("resolution_mode") is not None else None,
        state.get("final_response"),
        str(risk.risk_level) if risk is not None else None,
        len(state.get("knowledge_refs", ())),
        len(state.get("agent_history", ())),
    )


class GraphTicketRunner:
    """Executes or resumes the LangGraph ticket workflow for a given ticket.

    Only the Worker process may call this runner.
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        checkpointer: BaseCheckpointSaver,
        graph: CompiledStateGraph | None = None,
        graph_factory: Callable[[TicketRecord], CompiledStateGraph] | None = None,
        model_client: ModelClient | None = None,
        prompts: dict[str, LoadedPrompt] | None = None,
        settings: AppSettings | None = None,
        adapters_factory: Callable[[AppSettings], ToolAdapters] | None = None,
        knowledge_store: KnowledgeStore | None = None,
        redis: Any | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._checkpointer = checkpointer
        self._graph = graph
        self._graph_factory = graph_factory
        self._model_client = model_client
        self._prompts = prompts
        self._settings = settings
        self._adapters_factory = adapters_factory
        self._knowledge_store = knowledge_store
        self._owned_knowledge_store: ChromaKnowledgeStore | None = None
        self._default_graph: CompiledStateGraph | None = None
        self._redis = redis

    def close(self) -> None:
        if self._owned_knowledge_store is not None:
            self._owned_knowledge_store.close()
            self._owned_knowledge_store = None

    def _resolve_graph(self, record: TicketRecord) -> CompiledStateGraph:
        if self._graph is not None:
            return self._graph
        if self._graph_factory is not None:
            return self._graph_factory(record)
        return self._build_default_graph(record)

    async def _stream_and_sync(
        self,
        graph: CompiledStateGraph,
        stream_input: Any,
        config: dict[str, Any],
        initial_status: TicketStatus,
    ) -> TicketStatus:
        final_status = initial_status
        last_fingerprint: tuple[object, ...] | None = None
        synced_refs = 0
        synced_steps = 0
        async for state in graph.astream(stream_input, config=config, stream_mode="values"):
            fingerprint = _projection_fingerprint(state)
            if fingerprint == last_fingerprint:
                continue
            async with self._session_factory() as session:
                repo = TicketRepository(session)
                await repo.sync_projection(
                    state,
                    synced_ref_count=synced_refs,
                    synced_step_count=synced_steps,
                )
                await session.commit()
            last_fingerprint = fingerprint
            synced_refs = len(state.get("knowledge_refs", ()))
            synced_steps = len(state.get("agent_history", ()))
            final_status = TicketStatus(state["status"])
        return final_status

    async def run(self, ticket_id: str | uuid.UUID) -> TicketStatus:
        ticket_uuid = uuid.UUID(str(ticket_id))
        thread_id = str(ticket_uuid)

        async with self._session_factory() as session:
            record = await TicketRepository(session).get(ticket_uuid)
            if record is None:
                raise LookupError(f"Ticket {ticket_id} does not exist")
            current_status = TicketStatus(record.status)
            if current_status in TERMINAL_STATUSES:
                return current_status

        config = {"configurable": {"thread_id": thread_id}}
        checkpoint = await self._checkpointer.aget(config)
        input_state = None if checkpoint is not None else initial_ticket_state(record)
        graph = self._resolve_graph(record)

        try:
            return await self._stream_and_sync(graph, input_state, config, current_status)
        except ModelOutputInvalid:
            return await self.fail(str(ticket_uuid), "model_output_invalid")

    async def fail(self, ticket_id: str | uuid.UUID, failure_code: str) -> TicketStatus:
        """Use the graph's Dispatcher-owned escalation node to close failed runs."""
        ticket_uuid = uuid.UUID(str(ticket_id))
        thread_id = str(ticket_uuid)
        async with self._session_factory() as session:
            record = await TicketRepository(session).get(ticket_uuid)
            if record is None:
                raise LookupError(f"Ticket {ticket_id} does not exist")
            current_status = TicketStatus(record.status)
            if current_status in TERMINAL_STATUSES:
                return current_status

        config = {"configurable": {"thread_id": thread_id}}
        graph = self._resolve_graph(record)

        snapshot = await graph.aget_state(config)
        state = dict(snapshot.values) if snapshot.values else initial_ticket_state(record)
        next_state = cast(TicketState, state)
        action = f"worker_failure:{failure_code}"[:200]
        advanced = advance_dispatch(
            next_state,
            actor="dispatcher",
            action=action,
            next_status=TicketStatus.ESCALATED,
        )
        updates = {
            "status": advanced["status"],
            "agent_history": advanced["agent_history"],
            "step_count": advanced["step_count"],
        }
        await graph.aupdate_state(config, updates, as_node="escalate")

        async with self._session_factory() as session:
            await TicketRepository(session).sync_projection(advanced)
            await session.commit()
        return TicketStatus(advanced["status"])

    async def resume(
        self, ticket_id: str | uuid.UUID, approval_id: str | uuid.UUID
    ) -> TicketStatus:
        ticket_uuid = uuid.UUID(str(ticket_id))
        thread_id = str(ticket_uuid)

        async with self._session_factory() as session:
            record = await TicketRepository(session).get(ticket_uuid)
            if record is None:
                raise LookupError(f"Ticket {ticket_id} does not exist")

            current_status = TicketStatus(record.status)
            if current_status in TERMINAL_STATUSES:
                return current_status

            approval_rec = await ApprovalRepository(session).get_by_id(approval_id)
            if approval_rec is None:
                raise LookupError(f"Approval {approval_id} does not exist")
            if approval_rec.expires_at <= datetime.now(UTC) or approval_rec.status == "expired":
                raise ApprovalConflictError(f"Approval {approval_id} has expired")
            if approval_rec.status not in ("approved", "rejected"):
                raise ApprovalConflictError(
                    f"Approval {approval_id} is in status {approval_rec.status}, cannot resume"
                )

        config = {"configurable": {"thread_id": thread_id}}
        graph = self._resolve_graph(record)
        resume_command = Command(resume={"approval_id": str(approval_id)})
        return await self._stream_and_sync(graph, resume_command, config, current_status)

    def _build_default_graph(self, record: TicketRecord) -> CompiledStateGraph:
        if self._model_client is None or self._prompts is None or self._settings is None:
            raise RuntimeError(
                "Cannot build default graph: model_client, prompts, or settings not configured"
            )

        if self._adapters_factory is None and self._default_graph is not None:
            return self._default_graph

        if self._adapters_factory is not None:
            adapters = self._adapters_factory(self._settings)
        else:
            knowledge_store = self._knowledge_store
            if knowledge_store is None:
                if self._owned_knowledge_store is None:
                    self._owned_knowledge_store = ChromaKnowledgeStore(self._settings.chroma_path)
                knowledge_store = self._owned_knowledge_store
            adapters = create_default_adapters(self._settings, knowledge_store=knowledge_store)

        audit_sink = WorkerAuditSink(self._session_factory)
        tool_executor = ReadToolExecutor(
            adapters=adapters,
            audit=audit_sink,
            ticket_id=record.id,
            trace_id=record.trace_id,
        )
        context = GraphContext(
            model_client=self._model_client,
            prompts=self._prompts,
            settings=self._settings,
            tool_executor=tool_executor,
            session_factory=self._session_factory,
            redis=self._redis,
        )
        compiled = build_ticket_graph(context, checkpointer=self._checkpointer)
        if self._adapters_factory is None:
            self._default_graph = compiled
        return compiled


async def _run_ticket_job(
    ctx: dict[str, Any], ticket_id: str, operation: Callable[[], Awaitable[TicketStatus]]
) -> TicketStatus:
    runner = worker_context(ctx).runner
    try:
        return await operation()
    except (ModelTransportError, DBAPIError, TimeoutError) as exc:
        job_try = ctx.get("job_try", 1)
        current_try = job_try if isinstance(job_try, int) and not isinstance(job_try, bool) else 1
        if current_try < MAX_MODEL_TRANSPORT_JOB_TRIES:
            raise Retry(defer=MODEL_TRANSPORT_RETRY_DELAY_S) from None
        if isinstance(exc, ModelTransportError):
            failure_code = f"model_{exc.kind.value}"
            if exc.status_code is not None:
                failure_code += f"_{exc.status_code}"
            failure_code += "_exhausted"
        else:
            failure_code = "worker_infrastructure_exhausted"
        return await runner.fail(ticket_id, failure_code)
    except ApprovalConflictError:
        raise
    except Exception as exc:
        failure_code = f"worker_error:{type(exc).__name__}"
        return await runner.fail(ticket_id, failure_code)


async def start_ticket(ctx: dict[str, Any], ticket_id: str) -> TicketStatus:
    runner = worker_context(ctx).runner
    return await _run_ticket_job(ctx, ticket_id, lambda: runner.run(ticket_id))


async def resume_ticket(ctx: dict[str, Any], ticket_id: str, approval_id: str) -> TicketStatus:
    runner = worker_context(ctx).runner
    return await _run_ticket_job(ctx, ticket_id, lambda: runner.resume(ticket_id, approval_id))
