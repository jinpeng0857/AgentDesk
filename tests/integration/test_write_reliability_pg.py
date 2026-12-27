"""Real PostgreSQL + Redis integration tests for Batch 1 reliable write execution."""

from __future__ import annotations

import uuid
from typing import Any

from arq.connections import ArqRedis
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agents.action import create_pending_operation
from agents.schemas import (
    ActionProposal,
    ActorContext,
    FinalResponse,
    Intent,
    ResolutionMode,
    RoutingDecision,
    RoutingReason,
    TicketStatus,
    ToolOutcome,
)
from backend.config import AppSettings
from backend.db.models import (
    DownstreamTicketRecord,
    TicketHandoffRecord,
    TicketRecord,
    ToolCallRecord,
    UserRecord,
)
from backend.db.repositories.operations import OperationRepository, SessionOperationRepository
from backend.db.repositories.tickets import TicketRepository
from backend.governance.audit import SessionAuditSink
from backend.governance.executor import (
    ERROR_OUTCOME_UNKNOWN,
    STATUS_NEEDS_RECONCILIATION,
    ToolAdapters,
    WriteToolExecutor,
)
from backend.governance.locks import RedisExecutionLock
from backend.graph.builder import build_ticket_graph
from backend.graph.context import GraphContext
from backend.graph.state import initial_ticket_state
from backend.integrations.prompt_loader import load_all_prompts
from backend.integrations.tool_adapters import (
    SqlAccessRequestService,
    SqlCredentialService,
    SqlOrderRepository,
    SqlRefundService,
    SqlServiceRepository,
    SqlTicketService,
    SqlUserRepository,
    SqlWriteEvidenceChecker,
)
from tests.support.fakes.model_client import FakeModelClient
from tests.support.fakes.tools import RecordingKnowledgeStore, knowledge_result
from tools.schemas import (
    CreateTicketArgs,
    QueryUserArgs,
    ResetPasswordArgs,
)

AUTH_ACTOR = ActorContext(
    user_id="user-requester-001",
    role="requester",
    authenticated=True,
)


async def _create_ticket(
    session_factory: async_sessionmaker[AsyncSession],
    requester_id: str = "user-requester-001",
    query: str = "请帮我重置本人密码",
) -> TicketRecord:
    ticket_id = uuid.uuid4()
    record = TicketRecord(
        id=ticket_id,
        thread_id=str(ticket_id),
        requester_id=requester_id,
        user_query=query,
        trace_id=uuid.uuid4(),
        status="running",
        step_count=0,
    )
    async with session_factory() as session:
        session.add(record)
        await session.commit()
    return record


class _CommitThenLoseReceiptTicketService:
    """Commits the real DownstreamTicketRecord row, then raises TimeoutError."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        ticket_id: uuid.UUID,
        operation_id: str,
    ) -> None:
        self._session_factory = session_factory
        self._ticket_id = ticket_id
        self._operation_id = operation_id
        self.invocations = 0

    async def create_ticket(self, args: CreateTicketArgs) -> Any:
        self.invocations += 1
        async with self._session_factory() as session:
            await SqlTicketService(
                session, ticket_id=self._ticket_id, operation_id=self._operation_id
            ).create_ticket(args)
            await session.commit()
        raise TimeoutError("receipt lost after PostgreSQL commit")


class _TimeoutBeforeCommitTicketService:
    def __init__(self, fail_times: int) -> None:
        self._remaining = fail_times
        self.invocations = 0

    async def create_ticket(self, args: CreateTicketArgs) -> Any:
        del args
        self.invocations += 1
        if self._remaining > 0:
            self._remaining -= 1
            raise TimeoutError("timeout before commit")
        raise RuntimeError("unexpected")


class _BrokenEvidenceChecker:
    async def verify_by_operation_id(self, tool_name: str, operation_id: str) -> Any:
        return (
            "unknown",
            {
                "tool_name": tool_name,
                "operation_id": operation_id,
                "reconciliation_required": True,
                "error": ERROR_OUTCOME_UNKNOWN,
            },
        )


async def test_receipt_loss_after_commit_recovers_via_business_table_single_row(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_users: None,
    redis_pool: ArqRedis,
) -> None:
    ticket = await _create_ticket(session_factory, query="create downstream ticket")
    proposal = ActionProposal(
        tool_name="create_ticket",
        arguments=CreateTicketArgs(
            requester_id="user-requester-001",
            title="VPN degraded",
            description="Receipt loss recovery check",
            source_ticket_id=str(ticket.id),
        ),
        evidence_result_ids=[],
    )
    pending = create_pending_operation(proposal)
    flaky_svc = _CommitThenLoseReceiptTicketService(
        session_factory, ticket.id, pending.operation_id
    )
    async with session_factory() as dummy_session:
        adapters = ToolAdapters(
            knowledge=RecordingKnowledgeStore(result=knowledge_result()),
            user=SqlUserRepository(dummy_session),
            order=SqlOrderRepository(dummy_session),
            service=SqlServiceRepository(dummy_session),
            credential=SqlCredentialService(dummy_session, operation_id=pending.operation_id),
            refund=SqlRefundService(
                dummy_session, ticket_id=ticket.id, operation_id=pending.operation_id
            ),
            ticket=flaky_svc,
            access_request=SqlAccessRequestService(
                dummy_session, ticket_id=ticket.id, operation_id=pending.operation_id
            ),
        )
        executor = WriteToolExecutor(
            adapters=adapters,
            audit=SessionAuditSink(session_factory),
            ticket_id=ticket.id,
            trace_id=ticket.trace_id,
            operation_repo=SessionOperationRepository(session_factory),
            evidence_checker=SqlWriteEvidenceChecker(session_factory),
            execution_lock=RedisExecutionLock(redis_pool),
        )
        result = await executor.execute(agent_id="action", operation=pending, actor=AUTH_ACTOR)

    assert result.outcome is ToolOutcome.SUCCEEDED
    assert flaky_svc.invocations == 1

    async with session_factory() as verify_session:
        rows = (
            await verify_session.execute(
                select(DownstreamTicketRecord).where(
                    DownstreamTicketRecord.operation_id == pending.operation_id
                )
            )
        ).scalars().all()
        assert len(rows) == 1
        op = await OperationRepository(verify_session).get_by_operation_id(pending.operation_id)
        assert op is not None
        assert op.status == "succeeded"


async def test_unknown_write_outcome_persists_needs_reconciliation_and_handoff(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_users: None,
) -> None:
    ticket = await _create_ticket(session_factory, query="create ticket with unknown outcome")
    proposal = ActionProposal(
        tool_name="create_ticket",
        arguments=CreateTicketArgs(
            requester_id="user-requester-001",
            title="Switch alarm",
            description="Unknown verification test",
            source_ticket_id=str(ticket.id),
        ),
        evidence_result_ids=[],
    )
    pending = create_pending_operation(proposal)
    timeout_svc = _TimeoutBeforeCommitTicketService(fail_times=5)

    async with session_factory() as dummy_session:
        adapters = ToolAdapters(
            knowledge=RecordingKnowledgeStore(result=knowledge_result()),
            user=SqlUserRepository(dummy_session),
            order=SqlOrderRepository(dummy_session),
            service=SqlServiceRepository(dummy_session),
            credential=SqlCredentialService(dummy_session, operation_id=pending.operation_id),
            refund=SqlRefundService(
                dummy_session, ticket_id=ticket.id, operation_id=pending.operation_id
            ),
            ticket=timeout_svc,
            access_request=SqlAccessRequestService(
                dummy_session, ticket_id=ticket.id, operation_id=pending.operation_id
            ),
        )
        executor = WriteToolExecutor(
            adapters=adapters,
            audit=SessionAuditSink(session_factory),
            ticket_id=ticket.id,
            trace_id=ticket.trace_id,
            operation_repo=SessionOperationRepository(session_factory),
            evidence_checker=_BrokenEvidenceChecker(),
        )
        result = await executor.execute(agent_id="action", operation=pending, actor=AUTH_ACTOR)

    assert result.outcome is ToolOutcome.TIMED_OUT
    assert result.error_code == ERROR_OUTCOME_UNKNOWN
    assert timeout_svc.invocations == 1  # Stopped immediately without retry

    async with session_factory() as verify_session:
        op = await OperationRepository(verify_session).get_by_operation_id(pending.operation_id)
        assert op is not None
        assert op.status == STATUS_NEEDS_RECONCILIATION

        state = initial_ticket_state(ticket)
        state["status"] = TicketStatus.ESCALATED
        state["tool_results"] = [result]
        await TicketRepository(verify_session).sync_projection(state)
        await verify_session.commit()

        handoff = (
            await verify_session.execute(
                select(TicketHandoffRecord).where(TicketHandoffRecord.ticket_id == ticket.id)
            )
        ).scalar_one_or_none()
        assert handoff is not None
        assert handoff.status == "unclaimed"
        assert handoff.escalation_reason == (
            f"write_outcome_unknown:create_ticket:{pending.operation_id}"
        )


async def test_password_reset_skill_executes_through_main_graph_without_secret_leak(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_users: None,
    api_settings: AppSettings,
    redis_pool: ArqRedis,
) -> None:
    async with session_factory() as reset_session:
        user_row = await reset_session.get(UserRecord, "user-requester-001")
        assert user_row is not None
        user_row.version = 1
        user_row.last_reset_operation_id = None
        await reset_session.commit()

    ticket = await _create_ticket(session_factory, query="请帮我重置本人账号密码")
    model_client = FakeModelClient(
        [
            RoutingDecision(
                intent=Intent.ACCOUNT,
                next_agent="action",
                confidence=0.95,
                escalate=False,
                reason_code=RoutingReason.NEEDS_ACTION,
            ),
            ActionProposal(
                tool_name="query_user",
                arguments=QueryUserArgs(user_id="user-requester-001"),
                evidence_result_ids=[],
            ),
            RoutingDecision(
                intent=Intent.ACCOUNT,
                next_agent="action",
                confidence=0.95,
                escalate=False,
                reason_code=RoutingReason.NEEDS_ACTION,
            ),
            ActionProposal(
                tool_name="reset_password",
                arguments=ResetPasswordArgs(
                    user_id="user-requester-001",
                    account_version=1,
                ),
                evidence_result_ids=[],
            ),
            RoutingDecision(
                intent=Intent.ACCOUNT,
                next_agent="finalize",
                confidence=0.98,
                escalate=False,
                reason_code=RoutingReason.COMPLETE,
            ),
            FinalResponse(
                resolution_mode=ResolutionMode.AUTOMATED,
                final_response="已为您完成账户密码重置，并通过受控渠道处理临时凭证。",
            ),
        ]
    )
    context = GraphContext(
        model_client=model_client,
        prompts=load_all_prompts(),
        settings=api_settings,
        session_factory=session_factory,
        redis=redis_pool,
    )
    checkpointer = MemorySaver()
    graph = build_ticket_graph(context, checkpointer=checkpointer)
    config = {"configurable": {"thread_id": str(ticket.id)}}

    final_state = await graph.ainvoke(initial_ticket_state(ticket), config=config)
    assert final_state["status"] is TicketStatus.RESOLVED

    # Verify business table evidence, audit trail, and zero plaintext password leaks
    async with session_factory() as verify_session:
        user = await verify_session.get(UserRecord, "user-requester-001")
        assert user is not None
        assert user.version == 2
        assert user.last_reset_operation_id is not None

        op = await OperationRepository(verify_session).get_by_operation_id(
            user.last_reset_operation_id
        )
        assert op is not None
        assert op.status == "succeeded"

        audits = (
            await verify_session.execute(
                select(ToolCallRecord).where(
                    ToolCallRecord.ticket_id == ticket.id,
                    ToolCallRecord.tool_name == "reset_password",
                )
            )
        ).scalars().all()
        assert len(audits) == 1
        assert audits[0].outcome == "succeeded"
        assert "Tmp-" not in str(audits[0].result_summary)
        assert "Tmp-" not in str(final_state["tool_results"])
        assert "Tmp-" not in str(final_state["final_response"])
