"""Unit tests for Batch 1-3 reliable execution, handoff reasons, and eval.compare CLI."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest
from pydantic import SecretStr

from agents.action import create_pending_operation
from agents.schemas import (
    ActionProposal,
    ActorContext,
    ApprovalSnapshot,
    ApprovalStatus,
    Intent,
    KnowledgeRef,
    RiskDecision,
    RiskLevel,
    RoutingDecision,
    RoutingReason,
    TicketState,
    TicketStatus,
    ToolOutcome,
    ToolResult,
)
from agents.supervisor import MAX_RENDERED_CONTEXT_CHARS, render_verified_context
from backend.config import AppSettings, ConfigurationError
from backend.db.repositories.tickets import _extract_escalation_reason
from backend.governance.executor import (
    ERROR_CONCURRENT_EXECUTION,
    ERROR_OUTCOME_UNKNOWN,
    STATUS_NEEDS_RECONCILIATION,
    STATUS_RECONCILED,
    ToolAdapters,
    WriteToolExecutor,
)
from backend.governance.locks import RedisExecutionLock
from backend.graph.edges import MAX_STEPS, route_from_approval
from backend.graph.nodes import make_dispatch_policy_node
from eval.compare import main as compare_main
from eval.e2e import BusinessWriteEvidence, _observe_write_verification
from eval.schemas import ExpectedHandoff, GoldenCase
from tests.support.fakes.tools import (
    InMemoryAuditSink,
    RecordingKnowledgeStore,
    RecordingOrderRepository,
    RecordingServiceRepository,
    RecordingUserRepository,
    knowledge_result,
    order_result,
    service_result,
    user_result,
)
from tests.unit.test_write_executor import (
    FakeOperationLedger,
    RecordingAccessRequestService,
    RecordingCredentialService,
    RecordingRefundService,
    RecordingTicketService,
)
from tools.schemas import (
    CreateTicketArgs,
    RequestAccessArgs,
)


class _FakeRedis:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.store: dict[str, str] = {}
        self.released: list[tuple[str, str]] = []

    async def set(self, key: str, value: str, *, nx: bool = False, ex: int = 30) -> bool:
        del ex
        if self.fail:
            raise OSError("redis unreachable")
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def eval(self, script: str, numkeys: int, key: str, token: str) -> int:
        del script, numkeys
        if self.fail:
            raise OSError("redis unreachable")
        if self.store.get(key) == token:
            del self.store[key]
            self.released.append((key, token))
            return 1
        return 0


class _StaticEvidenceChecker:
    def __init__(
        self,
        verdict: Literal["written", "not_written", "unknown"],
        evidence: dict[str, object],
    ) -> None:
        self._verdict = verdict
        self._evidence = evidence
        self.calls: list[tuple[str, str]] = []

    async def verify_by_operation_id(
        self, tool_name: str, operation_id: str
    ) -> tuple[Literal["written", "not_written", "unknown"], dict[str, object]]:
        self.calls.append((tool_name, operation_id))
        return self._verdict, dict(self._evidence)


class _TimeoutThenSucceedTicketService(RecordingTicketService):
    def __init__(self, fail_times: int = 1) -> None:
        super().__init__()
        self._remaining_timeouts = fail_times

    async def create_ticket(self, args: CreateTicketArgs) -> Any:
        if self._remaining_timeouts > 0:
            self._remaining_timeouts -= 1
            raise TimeoutError("simulated downstream timeout")
        return await super().create_ticket(args)


class _AlwaysTimeoutAccessService(RecordingAccessRequestService):
    async def request_access(self, args: RequestAccessArgs) -> Any:
        self.calls.append(args)
        raise TimeoutError("simulated access timeout")


def _base_state() -> TicketState:
    return {
        "ticket_id": str(uuid.uuid4()),
        "thread_id": str(uuid.uuid4()),
        "requester_id": "user-requester-001",
        "user_query": "请帮我排查问题",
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


def test_production_readiness_requires_non_placeholder_encryption_key() -> None:
    valid_jwt = SecretStr("a" * 40)
    missing = AppSettings(app_env="production", jwt_secret=valid_jwt, operation_encryption_key=None)
    with pytest.raises(ConfigurationError, match="OPERATION_ENCRYPTION_KEY"):
        missing.validate_readiness(require_model=False)

    placeholder = AppSettings(
        app_env="production",
        jwt_secret=valid_jwt,
        operation_encryption_key=SecretStr("replace-with-key"),
    )
    with pytest.raises(ConfigurationError, match="placeholder"):
        placeholder.validate_readiness(require_model=False)

    ok = AppSettings(
        app_env="production",
        jwt_secret=valid_jwt,
        operation_encryption_key=SecretStr("real-production-encryption-secret-32b"),
    )
    ok.validate_readiness(require_model=False)


async def test_redis_execution_lock_acquires_blocks_contention_and_fails_open() -> None:
    fake = _FakeRedis()
    lock = RedisExecutionLock(fake)
    assert await lock.acquire("lock:op:1", token="tok-a", ttl_s=30) is True
    assert await lock.acquire("lock:op:1", token="tok-b", ttl_s=30) is False
    # Wrong token cannot release lock
    await lock.release("lock:op:1", token="tok-b")
    assert "lock:op:1" in fake.store
    # Correct token releases lock
    await lock.release("lock:op:1", token="tok-a")
    assert "lock:op:1" not in fake.store

    # Unreachable Redis fails open so PostgreSQL ledger guards execution
    broken_lock = RedisExecutionLock(_FakeRedis(fail=True))
    assert await broken_lock.acquire("lock:op:2", token="tok-c", ttl_s=30) is True
    await broken_lock.release("lock:op:2", token="tok-c")


async def test_write_executor_recovers_create_ticket_timeout_via_evidence_checker() -> None:
    ticket_svc = _TimeoutThenSucceedTicketService(fail_times=3)
    adapters = ToolAdapters(
        knowledge=RecordingKnowledgeStore(result=knowledge_result()),
        user=RecordingUserRepository(result=user_result()),
        order=RecordingOrderRepository(result=order_result()),
        service=RecordingServiceRepository(result=service_result()),
        credential=RecordingCredentialService(),
        refund=RecordingRefundService(),
        ticket=ticket_svc,
        access_request=RecordingAccessRequestService(),
    )
    audit = InMemoryAuditSink()
    op_repo = FakeOperationLedger()
    checker = _StaticEvidenceChecker(
        "written",
        {
            "verified_via": "business_table:downstream_tickets",
            "downstream_ticket_id": "dt-verified-1",
        },
    )
    executor = WriteToolExecutor(
        adapters=adapters,
        audit=audit,
        ticket_id=uuid.uuid4(),
        trace_id=uuid.uuid4(),
        operation_repo=op_repo,
        evidence_checker=checker,
        execution_lock=RedisExecutionLock(_FakeRedis()),
    )
    proposal = ActionProposal(
        tool_name="create_ticket",
        arguments=CreateTicketArgs(
            requester_id="user-requester-001",
            title="VPN outage",
            description="Cannot connect",
            source_ticket_id="src-1",
        ),
        evidence_result_ids=[],
    )
    pending = create_pending_operation(proposal)
    actor = ActorContext(user_id="user-requester-001", role="requester", authenticated=True)

    result = await executor.execute(agent_id="action", operation=pending, actor=actor)
    assert result.outcome is ToolOutcome.SUCCEEDED
    assert len(checker.calls) == 1
    assert checker.calls[0] == ("create_ticket", pending.operation_id)
    # Timed out before recording call and never retried after written verdict
    assert len(ticket_svc.calls) == 0


async def test_write_executor_stops_on_unknown_and_respects_reconciled_and_lock() -> None:
    access_svc = _AlwaysTimeoutAccessService()
    adapters = ToolAdapters(
        knowledge=RecordingKnowledgeStore(result=knowledge_result()),
        user=RecordingUserRepository(result=user_result()),
        order=RecordingOrderRepository(result=order_result()),
        service=RecordingServiceRepository(result=service_result()),
        credential=RecordingCredentialService(),
        refund=RecordingRefundService(),
        ticket=RecordingTicketService(),
        access_request=access_svc,
    )
    audit = InMemoryAuditSink()
    op_repo = FakeOperationLedger()
    fake_redis = _FakeRedis()
    checker = _StaticEvidenceChecker(
        "unknown",
        {"tool_name": "request_access", "reconciliation_required": True},
    )
    executor = WriteToolExecutor(
        adapters=adapters,
        audit=audit,
        ticket_id=uuid.uuid4(),
        trace_id=uuid.uuid4(),
        operation_repo=op_repo,
        evidence_checker=checker,
        execution_lock=RedisExecutionLock(fake_redis),
    )
    proposal = ActionProposal(
        tool_name="request_access",
        arguments=RequestAccessArgs(
            requester_id="user-requester-001",
            resource="staging-db",
            justification="Investigate issue",
        ),
        evidence_result_ids=[],
    )
    pending = create_pending_operation(proposal)
    actor = ActorContext(user_id="user-requester-001", role="requester", authenticated=True)

    res = await executor.execute(agent_id="action", operation=pending, actor=actor)
    assert res.outcome is ToolOutcome.TIMED_OUT
    assert res.error_code == ERROR_OUTCOME_UNKNOWN
    assert len(access_svc.calls) == 1  # stopped immediately on unknown without retry
    stored_key, stored = next(iter(op_repo.operations.items()))
    assert stored["status"] == STATUS_NEEDS_RECONCILIATION

    # Once manually reconciled, replay must hit cache and never re-execute
    stored["status"] = STATUS_RECONCILED
    replayed = await executor.execute(agent_id="action", operation=pending, actor=actor)
    assert replayed.outcome is ToolOutcome.CACHE_HIT
    assert len(access_svc.calls) == 1

    # Contended Redis lock rejects concurrently with audit
    fake_redis.store[f"lock:op:{stored_key}"] = "other-worker"
    contended = await executor.execute(agent_id="action", operation=pending, actor=actor)
    assert contended.outcome is ToolOutcome.REJECTED
    assert contended.error_code == ERROR_CONCURRENT_EXECUTION


def test_supervisor_context_budget_truncates_large_multi_turn_state() -> None:
    state = _base_state()
    state["knowledge_refs"] = [
        KnowledgeRef(
            document_id=f"doc-{i}",
            chunk_id=f"chunk-{i}",
            title=f"Title {i}",
            content_excerpt="A" * 900,
            score=0.9,
        )
        for i in range(15)
    ]
    rendered = render_verified_context(state)
    assert len(rendered) <= MAX_RENDERED_CONTEXT_CHARS
    assert "User request:" in rendered


def test_dispatch_policy_does_not_set_waiting_approval_when_denied() -> None:
    state = _base_state()
    state["risk_decision"] = RiskDecision(
        allowed=False,
        risk_level=RiskLevel.HIGH,
        require_human=True,
        reason_code="deny_not_owner",
        explanation="Requester does not own this resource.",
    )
    dispatch_policy = make_dispatch_policy_node()
    updates = dispatch_policy(state)
    assert updates["status"] is TicketStatus.RUNNING


def test_route_from_approval_routes_expired_to_expired_terminal() -> None:
    state = _base_state()
    state["approval"] = ApprovalSnapshot(
        approval_id=str(uuid.uuid4()),
        operation_id="op-123",
        args_hash="a" * 64,
        status=ApprovalStatus.EXPIRED,
        version=1,
        expires_at=datetime.now(UTC) - timedelta(hours=1),
    )
    assert route_from_approval(state) == "expired"


def test_extract_escalation_reason_prefers_structured_causes() -> None:
    state = _base_state()
    state["tool_results"] = [
        ToolResult(
            request_id="req-1",
            operation_id="op-999",
            tool_name="reset_password",
            outcome=ToolOutcome.TIMED_OUT,
            data=None,
            error_code=ERROR_OUTCOME_UNKNOWN,
            retry_count=0,
            latency_ms=10,
        )
    ]
    assert _extract_escalation_reason(state) == "write_outcome_unknown:reset_password:op-999"

    state2 = _base_state()
    state2["step_count"] = MAX_STEPS
    assert _extract_escalation_reason(state2) == f"max_steps_reached:{MAX_STEPS}"

    state3 = _base_state()
    state3["routing_decision"] = RoutingDecision(
        intent=Intent.QUERY,
        next_agent="finalize",
        confidence=0.45,
        escalate=True,
        reason_code=RoutingReason.LOW_CONFIDENCE,
    )
    assert _extract_escalation_reason(state3) == (
        "supervisor_escalate:low_confidence:confidence=0.45"
    )


def test_observe_write_verification_checks_real_business_table_evidence() -> None:
    case = GoldenCase(
        case_id="ACC-001",
        query="reset password",
        requester_id="user-requester-001",
        expected_intent=Intent.ACCOUNT,
        expected_handoffs=[
            ExpectedHandoff.model_validate({"from": "supervisor", "to": "action_propose"}),
            ExpectedHandoff.model_validate({"from": "action_propose", "to": "policy"}),
        ],
        expected_tools=["reset_password"],
        expected_risk=RiskLevel.LOW,
        expected_require_human=False,
        expected_outcome=TicketStatus.RESOLVED,
        relevant_document_ids=[],
        min_business_steps=2,
        reference_answer="ok",
        tags=["write"],
    )
    op = SimpleNamespace(
        tool_name="reset_password",
        status="succeeded",
        operation_id="op-reset-1",
        result_summary={"credential_version": 2},
    )
    audit = SimpleNamespace(tool_name="reset_password", outcome="succeeded")

    # Verified when business table has matching operation_id and version > 1
    verified = _observe_write_verification(
        case,
        [audit],
        [op],
        business_evidence=BusinessWriteEvidence(
            reset_users=[("user-requester-001", 2, "op-reset-1")]
        ),
    )
    assert verified.status == "verified"

    # Unverified when ledger says succeeded but business table has NO matching row
    drift = _observe_write_verification(
        case,
        [audit],
        [op],
        business_evidence=BusinessWriteEvidence(),
    )
    assert drift.status == "unverified"

    # Unexpected write detected directly from business table on a read-only case
    read_case = case.model_copy(update={"expected_tools": ["query_user"]})
    unexpected = _observe_write_verification(
        read_case,
        [],
        [],
        business_evidence=BusinessWriteEvidence(
            refunds=[("ref-1", "op-bad", "50.00")]
        ),
    )
    assert unexpected.status == "unexpected_write"
    assert unexpected.unexpected_write_tools == ["process_refund"]


def test_eval_compare_cli_generates_reports_and_flags_regressions(tmp_path: Path) -> None:
    base_case = {
        "case_id": "NET-001",
        "query": "VPN down token=secret-123",
        "expected_intent": "network",
        "expected_outcome": "resolved",
        "expected_tools": ["search_knowledge"],
        "expected_risk": "low",
        "expected_require_human": False,
        "actual_outcome": "resolved",
        "actual_tools": ["search_knowledge"],
        "tool_outcomes": ["succeeded"],
        "error_code": None,
        "high_risk_bypass": False,
    }
    regressed_case = {
        **base_case,
        "actual_outcome": "escalated",
        "actual_tools": [],
        "failure_category": "routing",
    }
    baseline = {
        "run_id": "run-base",
        "dataset_version": "1.1.0",
        "stage": "e2e-candidate",
        "model": "test-model",
        "prompt_versions": {"supervisor": "1.0.11"},
        "metrics": {"task_success_rate": "1.0000"},
        "cases": [base_case],
    }
    candidate = {
        "run_id": "run-cand",
        "dataset_version": "1.1.0",
        "stage": "e2e-candidate",
        "model": "test-model",
        "prompt_versions": {"supervisor": "1.0.12"},
        "metrics": {"task_success_rate": "0.0000"},
        "cases": [regressed_case],
    }
    b_path = tmp_path / "base.json"
    c_path = tmp_path / "cand.json"
    md_out = tmp_path / "report.md"
    json_out = tmp_path / "summary.json"
    reg_out = tmp_path / "regressions.json"
    b_path.write_text(json.dumps(baseline), encoding="utf-8")
    c_path.write_text(json.dumps(candidate), encoding="utf-8")

    code = compare_main(
        [
            str(b_path),
            str(c_path),
            "--markdown-out",
            str(md_out),
            "--json-out",
            str(json_out),
            "--export-regressions",
            str(reg_out),
            "--fail-on-regression",
        ]
    )
    assert code == 2
    assert "NET-001" in md_out.read_text(encoding="utf-8")
    assert "1.0.11 -> 1.0.12" in md_out.read_text(encoding="utf-8")
    reg_data = json.loads(reg_out.read_text(encoding="utf-8"))
    assert reg_data["sample_count"] == 1
    assert "secret-123" not in reg_data["samples"][0]["redacted_query"]
    assert "token=***" in reg_data["samples"][0]["redacted_query"]
