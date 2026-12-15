"""Integration tests for Batch 2 human handoff collaboration workflows."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agents.schemas import AgentStep, Intent, RiskLevel, TicketState, TicketStatus
from backend.db.models import (
    JobOutboxRecord,
    TicketHandoffEventRecord,
    TicketHandoffRecord,
    TicketRecord,
    ToolOperationRecord,
)
from backend.db.repositories.tickets import TicketRepository
from tests.integration.conftest import (
    APPROVER_PASSWORD,
    APPROVER_USERNAME,
    REQUESTER_ID,
    REQUESTER_PASSWORD,
    REQUESTER_USERNAME,
)

HANDLER1_ID = "user-handler-001"
HANDLER1_USERNAME = "handler"
HANDLER1_PASSWORD = "handler-pass"
HANDLER2_ID = "user-handler-002"
HANDLER2_USERNAME = "handler2"
HANDLER2_PASSWORD = "handler2-pass"
REQUESTER2_USERNAME = "requester2"
REQUESTER2_PASSWORD = "requester2-pass"


async def _login_client(api_app: FastAPI, username: str, password: str) -> AsyncClient:
    transport = ASGITransport(app=api_app)
    client = AsyncClient(transport=transport, base_url="http://test")
    resp = await client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
    return client


async def _seed_escalated_ticket(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    requester_id: str = REQUESTER_ID,
    query: str = "My account password reset timed out with token=abc123secret",
    unverified_op_id: str | None = None,
) -> uuid.UUID:
    ticket_id = uuid.uuid4()
    trace_id = uuid.uuid4()
    now = datetime.now(UTC)

    async with session_factory() as session:
        repo = TicketRepository(session)
        await repo.add(
            TicketRecord(
                id=ticket_id,
                thread_id=str(ticket_id),
                requester_id=requester_id,
                user_query=query,
                trace_id=trace_id,
                status=TicketStatus.QUEUED.value,
                step_count=0,
            )
        )
        state: TicketState = {
            "ticket_id": str(ticket_id),
            "thread_id": str(ticket_id),
            "requester_id": requester_id,
            "user_query": query,
            "trace_id": str(trace_id),
            "status": TicketStatus.ESCALATED,
            "intent": Intent.ACCOUNT,
            "routing_decision": None,
            "knowledge_refs": [],
            "action_proposal": None,
            "pending_operation": None,
            "tool_results": [],
            "risk_decision": None,
            "approval": None,
            "agent_history": [
                AgentStep(
                    step=1,
                    actor="dispatcher",
                    action="escalate:write_outcome_unknown",
                    timestamp=now,
                )
            ],
            "step_count": 1,
            "resolution_mode": None,
            "final_response": None,
        }
        await repo.sync_projection(state)
        # Repeat sync must be idempotent and never create a duplicate handoff.
        await repo.sync_projection(state)

        if unverified_op_id is not None:
            session.add(
                ToolOperationRecord(
                    ticket_id=ticket_id,
                    operation_id=unverified_op_id,
                    tool_name="reset_password",
                    args_hash="b" * 64,
                    idempotency_key=f"reset_password:{unverified_op_id}",
                    status="failed_final",
                    result_summary={
                        "reconciliation_required": True,
                        "error": "WRITE_OUTCOME_UNKNOWN",
                    },
                )
            )
        await session.commit()

    return ticket_id


@pytest.mark.asyncio
async def test_handoff_concurrent_claim_permissions_and_full_lifecycle(
    api_app: FastAPI,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_users: None,
) -> None:
    # Seed one escalated ticket and one waiting_approval ticket.
    escalated_id = await _seed_escalated_ticket(
        session_factory,
        unverified_op_id="op-unverified-001",
    )
    waiting_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            TicketRecord(
                id=waiting_id,
                thread_id=str(waiting_id),
                requester_id=REQUESTER_ID,
                user_query="Refund $500",
                trace_id=uuid.uuid4(),
                status=TicketStatus.WAITING_APPROVAL.value,
                intent=Intent.HIGH_RISK.value,
                risk_level=RiskLevel.HIGH.value,
                step_count=2,
            )
        )
        await session.commit()

    requester = await _login_client(api_app, REQUESTER_USERNAME, REQUESTER_PASSWORD)
    requester2 = await _login_client(api_app, REQUESTER2_USERNAME, REQUESTER2_PASSWORD)
    approver = await _login_client(api_app, APPROVER_USERNAME, APPROVER_PASSWORD)
    handler1 = await _login_client(api_app, HANDLER1_USERNAME, HANDLER1_PASSWORD)
    handler2 = await _login_client(api_app, HANDLER2_USERNAME, HANDLER2_PASSWORD)

    try:
        # 1. Approver and requester cannot access handler queue; handler cannot access approvals.
        assert (await approver.get("/api/tickets/handoffs")).status_code == 403
        assert (await requester.get("/api/tickets/handoffs")).status_code == 403
        assert (await handler1.get("/api/approvals")).status_code == 403

        # 2. Waiting-approval ticket never enters handoff queue.
        queue_resp = await handler1.get("/api/tickets/handoffs?scope=unclaimed")
        assert queue_resp.status_code == 200
        queue_ids = [item["ticket_id"] for item in queue_resp.json()]
        assert str(escalated_id) in queue_ids
        assert str(waiting_id) not in queue_ids
        # Redacted summary does not leak secret token.
        matching_item = next(
            item for item in queue_resp.json() if item["ticket_id"] == str(escalated_id)
        )
        assert "abc123secret" not in matching_item["request_summary"]

        # 3. Two handlers claim concurrently -> exactly one wins, the other gets 409.
        claim_1, claim_2 = await asyncio.gather(
            handler1.post(
                f"/api/tickets/{escalated_id}/handoff/claim",
                json={"version": 1, "request_id": "claim-h1"},
            ),
            handler2.post(
                f"/api/tickets/{escalated_id}/handoff/claim",
                json={"version": 1, "request_id": "claim-h2"},
            ),
        )
        statuses = sorted([claim_1.status_code, claim_2.status_code])
        assert statuses == [200, 409]
        winner, winner_resp, loser = (
            (handler1, claim_1, handler2)
            if claim_1.status_code == 200
            else (handler2, claim_2, handler1)
        )
        winner_id = HANDLER1_ID if winner is handler1 else HANDLER2_ID
        assert winner_resp.json()["handoff"]["status"] == "in_progress"
        assert winner_resp.json()["handoff"]["assignee_id"] == winner_id
        version = winner_resp.json()["handoff"]["version"]
        assert version == 2

        # Duplicate claim with same request_id is idempotent (no version bump).
        dup_claim = await winner.post(
            f"/api/tickets/{escalated_id}/handoff/claim",
            json={
                "version": 1,
                "request_id": "claim-h1" if winner is handler1 else "claim-h2",
            },
        )
        assert dup_claim.status_code == 200
        assert dup_claim.json()["handoff"]["version"] == 2

        # 4. Non-assigned handler and other requester cannot read or write.
        assert (await loser.get(f"/api/tickets/{escalated_id}")).status_code == 404
        assert (
            await loser.post(
                f"/api/tickets/{escalated_id}/handoff/messages",
                json={
                    "version": version,
                    "request_id": "loser-msg",
                    "content": "Trying to hijack",
                },
            )
        ).status_code == 403
        assert (await requester2.get(f"/api/tickets/{escalated_id}")).status_code == 404

        # 5. Internal note is visible to assigned handler, hidden from requester.
        internal_resp = await winner.post(
            f"/api/tickets/{escalated_id}/handoff/messages",
            json={
                "version": version,
                "request_id": "internal-note-1",
                "content": "Internal check: directory sync lag observed.",
                "visibility": "internal",
            },
        )
        assert internal_resp.status_code == 200
        version = internal_resp.json()["handoff"]["version"]
        assert any(
            ev["visibility"] == "internal" for ev in internal_resp.json()["handoff_events"]
        )

        req_view = await requester.get(f"/api/tickets/{escalated_id}")
        assert req_view.status_code == 200
        assert all(ev["visibility"] == "public" for ev in req_view.json()["handoff_events"])
        assert "directory sync lag" not in str(req_view.json()["handoff_events"])

        # 6. Handler requests user info -> waiting_user; requester replies -> in_progress
        # without enqueuing any graph job.
        req_info_resp = await winner.post(
            f"/api/tickets/{escalated_id}/handoff/messages",
            json={
                "version": version,
                "request_id": "req-info-1",
                "content": "Please confirm your employee badge number.",
                "visibility": "public",
                "request_user_info": True,
            },
        )
        assert req_info_resp.status_code == 200
        assert req_info_resp.json()["handoff"]["status"] == "waiting_user"
        version = req_info_resp.json()["handoff"]["version"]

        reply_resp = await requester.post(
            f"/api/tickets/{escalated_id}/handoff/messages",
            json={
                "version": version,
                "request_id": "user-reply-1",
                "content": "Badge number is EMP-4242.",
                "visibility": "public",
            },
        )
        assert reply_resp.status_code == 200
        assert reply_resp.json()["handoff"]["status"] == "in_progress"
        version = reply_resp.json()["handoff"]["version"]

        async with session_factory() as session:
            outbox_rows = (
                await session.execute(
                    select(JobOutboxRecord).where(JobOutboxRecord.ticket_id == escalated_id)
                )
            ).scalars().all()
            assert len(outbox_rows) == 0

        # 7. Unverified write blocks marking resolution outcome="succeeded" (409).
        bad_resolve = await winner.post(
            f"/api/tickets/{escalated_id}/handoff/resolve",
            json={
                "version": version,
                "request_id": "resolve-bad",
                "summary": "Claiming it succeeded",
                "outcome": "succeeded",
            },
        )
        assert bad_resolve.status_code == 409
        assert bad_resolve.json()["error"]["code"] == "UNVERIFIED_WRITE_CONFLICT"

        # Submitting with outcome="reconciled" succeeds and preserves operation evidence.
        resolve_resp = await winner.post(
            f"/api/tickets/{escalated_id}/handoff/resolve",
            json={
                "version": version,
                "request_id": "resolve-1",
                "summary": "Verified directory account state manually and reset credentials.",
                "outcome": "reconciled",
            },
        )
        assert resolve_resp.status_code == 200
        assert resolve_resp.json()["handoff"]["status"] == "pending_confirmation"
        evidence_ids = [
            ref["ref_id"] for ref in resolve_resp.json()["handoff"]["evidence_refs"]
        ]
        assert "op-unverified-001" in evidence_ids
        version = resolve_resp.json()["handoff"]["version"]

        # 8. Requester reopens -> returns to in_progress with original assignee & history.
        reopen_resp = await requester.post(
            f"/api/tickets/{escalated_id}/handoff/confirm",
            json={
                "version": version,
                "request_id": "reopen-1",
                "decision": "reopen",
                "comment": "Still unable to sign in on VPN.",
            },
        )
        assert reopen_resp.status_code == 200
        assert reopen_resp.json()["handoff"]["status"] == "in_progress"
        assert reopen_resp.json()["handoff"]["assignee_id"] == winner_id
        version = reopen_resp.json()["handoff"]["version"]

        # Handler resolves again -> requester confirms -> closed.
        resolve_resp_2 = await winner.post(
            f"/api/tickets/{escalated_id}/handoff/resolve",
            json={
                "version": version,
                "request_id": "resolve-2",
                "summary": "Synced VPN profile as well; please re-test.",
                "outcome": "reconciled",
            },
        )
        assert resolve_resp_2.status_code == 200
        version = resolve_resp_2.json()["handoff"]["version"]

        confirm_resp = await requester.post(
            f"/api/tickets/{escalated_id}/handoff/confirm",
            json={
                "version": version,
                "request_id": "confirm-1",
                "decision": "confirm",
                "comment": "Confirmed working now.",
            },
        )
        assert confirm_resp.status_code == 200
        assert confirm_resp.json()["handoff"]["status"] == "closed"
        # Graph status remains escalated so automated success rate is unaffected.
        assert confirm_resp.json()["status"] == "escalated"

        # 9. Refresh recovery & late worker projection cannot overwrite closed handoff.
        async with session_factory() as session:
            repo = TicketRepository(session)
            late_state: TicketState = {
                "ticket_id": str(escalated_id),
                "thread_id": str(escalated_id),
                "requester_id": REQUESTER_ID,
                "user_query": "stale",
                "trace_id": str(uuid.uuid4()),
                "status": TicketStatus.RUNNING,
                "intent": Intent.ACCOUNT,
                "routing_decision": None,
                "knowledge_refs": [],
                "action_proposal": None,
                "pending_operation": None,
                "tool_results": [],
                "risk_decision": None,
                "approval": None,
                "agent_history": [],
                "step_count": 1,
                "resolution_mode": None,
                "final_response": None,
            }
            await repo.sync_projection(late_state)
            await session.commit()

            handoff_row = (
                await session.execute(
                    select(TicketHandoffRecord).where(
                        TicketHandoffRecord.ticket_id == escalated_id
                    )
                )
            ).scalar_one()
            assert handoff_row.status == "closed"
            assert handoff_row.assignee_id == winner_id
            events = (
                await session.execute(
                    select(TicketHandoffEventRecord).where(
                        TicketHandoffEventRecord.ticket_id == escalated_id
                    )
                )
            ).scalars().all()
            assert len([e for e in events if e.event_type == "claimed"]) == 1

        refreshed = await requester.get(f"/api/tickets/{escalated_id}")
        assert refreshed.status_code == 200
        assert refreshed.json()["status"] == "escalated"
        assert refreshed.json()["handoff"]["status"] == "closed"
    finally:
        await requester.aclose()
        await requester2.aclose()
        await approver.aclose()
        await handler1.aclose()
        await handler2.aclose()
