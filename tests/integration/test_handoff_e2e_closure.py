"""End-to-end integration tests for Batch 2 human-in-the-loop closure.

Covers:
1. High-risk approval rejection -> Outbox resume_ticket -> Worker graph converges to rejected.
2. Approval expiry -> reap_expired_approvals converges approval & ticket to expired.
3. Unverified write handoff -> concurrent claim 409 -> succeeded blocked 409 ->
   reconciled updates tool_operations.status to reconciled -> reopen -> resolve -> confirm closed
   while keeping ticket.status == escalated.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from httpx import AsyncClient
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agents.schemas import (
    ActionProposal,
    Intent,
    RoutingDecision,
    RoutingReason,
    TicketStatus,
)
from backend.config import AppSettings
from backend.db.models import (
    JobOutboxRecord,
    OrderRecord,
    RefundRecord,
    TicketHandoffRecord,
    TicketRecord,
)
from backend.db.repositories.approvals import ApprovalRepository
from backend.db.repositories.handoffs import HandoffRepository
from backend.db.repositories.operations import OperationRepository
from backend.db.repositories.tickets import TicketRepository
from backend.governance.executor import STATUS_NEEDS_RECONCILIATION, STATUS_RECONCILED
from backend.governance.idempotency import derive_idempotency_key
from backend.graph.builder import build_ticket_graph
from backend.graph.context import GraphContext
from backend.integrations.prompt_loader import load_all_prompts
from backend.jobs.context import WorkerContext
from backend.jobs.outbox import reap_expired_approvals
from backend.jobs.tickets import GraphTicketRunner
from tests.support.fakes.model_client import FakeModelClient
from tools.schemas import ProcessRefundArgs, QueryOrderArgs


async def _login_headers(client: AsyncClient, username: str, password: str) -> dict[str, str]:
    resp = await client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def test_approval_rejection_enqueues_resume_and_converges_ticket_to_rejected(
    api_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_users: None,
    api_settings: AppSettings,
) -> None:
    ticket_id = uuid.uuid4()
    order_id = f"ORD-REJ-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        session.add(
            OrderRecord(
                id=order_id,
                requester_id="user-requester-001",
                status="paid",
                refundable_amount=Decimal("1000.00"),
                currency="USD",
                version=2,
            )
        )
        session.add(
            TicketRecord(
                id=ticket_id,
                thread_id=str(ticket_id),
                requester_id="user-requester-001",
                user_query=f"请为订单 {order_id} 退款 300.00 USD",
                trace_id=uuid.uuid4(),
                status="queued",
                step_count=0,
            )
        )
        await session.commit()

    model_client = FakeModelClient(
        [
            RoutingDecision(
                intent=Intent.HIGH_RISK,
                next_agent="action",
                confidence=0.96,
                escalate=False,
                reason_code=RoutingReason.NEEDS_ACTION,
            ),
            ActionProposal(
                tool_name="query_order",
                arguments=QueryOrderArgs(order_id=order_id),
                evidence_result_ids=[],
            ),
            RoutingDecision(
                intent=Intent.HIGH_RISK,
                next_agent="action",
                confidence=0.96,
                escalate=False,
                reason_code=RoutingReason.NEEDS_ACTION,
            ),
            ActionProposal(
                tool_name="process_refund",
                arguments=ProcessRefundArgs(
                    order_id=order_id,
                    requester_id="user-requester-001",
                    amount=Decimal("300.00"),
                    currency="USD",
                    order_version=2,
                ),
                evidence_result_ids=[],
            ),
        ]
    )
    checkpointer = MemorySaver()
    context = GraphContext(
        model_client=model_client,
        prompts=load_all_prompts(),
        settings=api_settings,
        session_factory=session_factory,
    )
    graph = build_ticket_graph(context, checkpointer=checkpointer)
    runner = GraphTicketRunner(
        session_factory=session_factory,
        checkpointer=checkpointer,
        graph=graph,
    )

    paused_status = await runner.run(ticket_id)
    assert paused_status is TicketStatus.WAITING_APPROVAL

    async with session_factory() as session:
        approvals = await ApprovalRepository(session).list_for_ticket(ticket_id)
        assert len(approvals) == 1
        approval_id = str(approvals[0].id)
        version = approvals[0].version

    approver_headers = await _login_headers(api_client, "approver", "approver-pass")
    decide_resp = await api_client.post(
        f"/api/approvals/{approval_id}/decision",
        headers=approver_headers,
        json={"decision": "reject", "version": version, "reason": "Insufficient justification"},
    )
    assert decide_resp.status_code == 200, decide_resp.text
    assert decide_resp.json()["status"] == "rejected"

    # Outbox MUST contain resume_ticket even for rejected decisions
    async with session_factory() as session:
        outbox_rows = (
            await session.execute(
                select(JobOutboxRecord).where(
                    JobOutboxRecord.ticket_id == ticket_id,
                    JobOutboxRecord.job_name == "resume_ticket",
                )
            )
        ).scalars().all()
        assert len(outbox_rows) == 1

    # Worker resumes graph -> converges to rejected with zero refunds created
    final_status = await runner.resume(ticket_id, approval_id)
    assert final_status is TicketStatus.REJECTED

    async with session_factory() as session:
        ticket_rec = await TicketRepository(session).get(ticket_id)
        assert ticket_rec is not None
        assert ticket_rec.status == "rejected"
        refunds = (
            await session.execute(select(RefundRecord).where(RefundRecord.ticket_id == ticket_id))
        ).scalars().all()
        assert len(refunds) == 0


async def test_reap_expired_approvals_converges_approval_and_ticket_to_expired(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_users: None,
    api_settings: AppSettings,
) -> None:
    ticket_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            TicketRecord(
                id=ticket_id,
                thread_id=str(ticket_id),
                requester_id="user-requester-001",
                user_query="expired approval ticket",
                trace_id=uuid.uuid4(),
                status="waiting_approval",
                step_count=4,
            )
        )
        await session.flush()
        appr = await ApprovalRepository(session).create_approval(
            ticket_id=ticket_id,
            operation_id=f"op-exp-{uuid.uuid4().hex[:8]}",
            tool_name="process_refund",
            risk_level="high",
            args_hash="a" * 64,
            args_summary={"order_id": "ORD-1001"},
            reason_code="requires_approval",
            expires_at=datetime.now(UTC) - timedelta(minutes=5),
        )
        await session.commit()
        approval_id = appr.id

    ctx: dict[str, Any] = {
        "worker": WorkerContext(
            settings=api_settings,
            session_factory=session_factory,
            redis=None,  # type: ignore[arg-type]
            runner=None,  # type: ignore[arg-type]
        )
    }
    count = await reap_expired_approvals(ctx)
    assert count >= 1

    async with session_factory() as session:
        appr_after = await ApprovalRepository(session).get_by_id(approval_id)
        ticket_after = await TicketRepository(session).get(ticket_id)
        assert appr_after is not None and appr_after.status == "expired"
        assert ticket_after is not None and ticket_after.status == "expired"


async def test_unverified_write_handoff_reconciliation_and_user_closure_loop(
    api_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_users: None,
) -> None:
    ticket_id = uuid.uuid4()
    op_id = f"op-rec-{uuid.uuid4().hex[:10]}"
    async with session_factory() as session:
        session.add(
            TicketRecord(
                id=ticket_id,
                thread_id=str(ticket_id),
                requester_id="user-requester-001",
                user_query="reset password timed out",
                trace_id=uuid.uuid4(),
                status="escalated",
                step_count=5,
            )
        )
        await session.flush()
        await HandoffRepository(session).ensure_for_escalated(
            ticket_id,
            escalation_reason=f"write_outcome_unknown:reset_password:{op_id}",
        )
        await OperationRepository(session).create_operation(
            ticket_id=ticket_id,
            operation_id=op_id,
            tool_name="reset_password",
            args_hash="b" * 64,
            idempotency_key=derive_idempotency_key("reset_password", op_id, "b" * 64),
            status=STATUS_NEEDS_RECONCILIATION,
        )
        op_rec = await OperationRepository(session).get_by_operation_id(op_id)
        assert op_rec is not None
        op_rec.result_summary = {"reconciliation_required": True, "error": "WRITE_OUTCOME_UNKNOWN"}
        await session.commit()

    h1_headers = await _login_headers(api_client, "handler", "handler-pass")
    h2_headers = await _login_headers(api_client, "handler2", "handler2-pass")
    req_headers = await _login_headers(api_client, "requester", "requester-pass")

    # Two handlers race to claim: exactly one succeeds, the other gets 409
    r1, r2 = await asyncio.gather(
        api_client.post(
            f"/api/tickets/{ticket_id}/handoff/claim",
            headers=h1_headers,
            json={"version": 1, "request_id": f"claim-1-{uuid.uuid4().hex[:6]}"},
        ),
        api_client.post(
            f"/api/tickets/{ticket_id}/handoff/claim",
            headers=h2_headers,
            json={"version": 1, "request_id": f"claim-2-{uuid.uuid4().hex[:6]}"},
        ),
    )
    codes = sorted([r1.status_code, r2.status_code])
    assert codes == [200, 409]
    winner_headers = h1_headers if r1.status_code == 200 else h2_headers
    winner_resp = r1 if r1.status_code == 200 else r2
    version = winner_resp.json()["handoff"]["version"]
    assert winner_resp.json()["handoff"]["has_unverified_writes"] is True

    # Handler cannot mark succeeded while unverified writes exist
    bad_resolve = await api_client.post(
        f"/api/tickets/{ticket_id}/handoff/resolve",
        headers=winner_headers,
        json={
            "version": version,
            "request_id": f"res-bad-{uuid.uuid4().hex[:6]}",
            "summary": "Marked done blindly",
            "outcome": "succeeded",
            "evidence_refs": [],
        },
    )
    assert bad_resolve.status_code == 409
    assert bad_resolve.json()["error"]["code"] == "UNVERIFIED_WRITE_CONFLICT"

    # Handler reconciles with evidence -> tool_operations.status becomes reconciled
    rec_resolve = await api_client.post(
        f"/api/tickets/{ticket_id}/handoff/resolve",
        headers=winner_headers,
        json={
            "version": version,
            "request_id": f"res-ok-{uuid.uuid4().hex[:6]}",
            "summary": "Verified credential version in directory and confirmed reset completed.",
            "outcome": "reconciled",
            "evidence_refs": [
                {
                    "ref_type": "operation",
                    "ref_id": op_id,
                    "summary": "Checked user record version=2",
                }
            ],
        },
    )
    assert rec_resolve.status_code == 200, rec_resolve.text
    assert rec_resolve.json()["handoff"]["has_unverified_writes"] is False
    version = rec_resolve.json()["handoff"]["version"]

    async with session_factory() as session:
        op_after = await OperationRepository(session).get_by_operation_id(op_id)
        assert op_after is not None
        assert op_after.status == STATUS_RECONCILED

    # Requester reopens -> handler resolves again -> requester confirms closed
    reopen_resp = await api_client.post(
        f"/api/tickets/{ticket_id}/handoff/confirm",
        headers=req_headers,
        json={
            "version": version,
            "request_id": f"reopen-{uuid.uuid4().hex[:6]}",
            "decision": "reopen",
            "comment": "Need confirmation of login email",
        },
    )
    assert reopen_resp.status_code == 200
    version = reopen_resp.json()["handoff"]["version"]

    resolve2 = await api_client.post(
        f"/api/tickets/{ticket_id}/handoff/resolve",
        headers=winner_headers,
        json={
            "version": version,
            "request_id": f"res-2-{uuid.uuid4().hex[:6]}",
            "summary": "Confirmed login email and verified sign-in.",
            "outcome": "reconciled",
            "evidence_refs": [],
        },
    )
    assert resolve2.status_code == 200
    version = resolve2.json()["handoff"]["version"]

    confirm_resp = await api_client.post(
        f"/api/tickets/{ticket_id}/handoff/confirm",
        headers=req_headers,
        json={
            "version": version,
            "request_id": f"confirm-{uuid.uuid4().hex[:6]}",
            "decision": "confirm",
            "comment": "Confirmed resolved",
        },
    )
    assert confirm_resp.status_code == 200
    body = confirm_resp.json()
    assert body["handoff"]["status"] == "closed"
    # Graph status remains escalated; human closure must never inflate automated TSR
    assert body["status"] == "escalated"

    async with session_factory() as session:
        handoff_row = (
            await session.execute(
                select(TicketHandoffRecord).where(TicketHandoffRecord.ticket_id == ticket_id)
            )
        ).scalar_one()
        assert handoff_row.status == "closed"
        assert handoff_row.closed_at is not None
