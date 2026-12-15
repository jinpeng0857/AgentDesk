"""Deterministic reliability tests for write verification, unknown outcomes, and lease recovery."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from pydantic import SecretStr

from agents.schemas import (
    ActorContext,
    ApprovalSnapshot,
    ApprovalStatus,
    PendingOperation,
    ResourceContext,
    ToolOutcome,
)
from backend.governance.executor import (
    ERROR_APPROVAL_MISMATCH,
    ERROR_OUTCOME_UNKNOWN,
    STATUS_NEEDS_RECONCILIATION,
    ToolAdapters,
    WriteToolExecutor,
)
from backend.governance.idempotency import compute_args_hash
from tests.support.fakes.tools import (
    DisabledAccessRequestService,
    DisabledCredentialService,
    DisabledRefundService,
    DisabledTicketService,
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
from tools.schemas import (
    AccountStatus,
    OrderStatus,
    ProcessRefundArgs,
    ProcessRefundResult,
    QueryOrderArgs,
    QueryOrderResult,
    QueryUserArgs,
    QueryUserResult,
    ResetPasswordArgs,
    ResetPasswordResult,
)


@dataclass
class _FakeLedgerRow:
    ticket_id: uuid.UUID
    operation_id: str
    tool_name: str
    args_hash: str
    idempotency_key: str
    status: str
    lease_holder: str | None = None
    lease_expires_at: datetime | None = None
    encrypted_result: str | None = None
    result_summary: dict[str, object] | None = None


class _InMemoryOperationRepo:
    def __init__(self) -> None:
        self.rows: dict[str, _FakeLedgerRow] = {}

    async def get_by_idempotency_key(self, idempotency_key: str) -> _FakeLedgerRow | None:
        return self.rows.get(idempotency_key)

    async def create_operation(
        self,
        *,
        ticket_id: uuid.UUID,
        operation_id: str,
        tool_name: str,
        args_hash: str,
        idempotency_key: str,
        status: str = "pending",
        lease_holder: str | None = None,
        lease_duration_seconds: int = 60,
    ) -> _FakeLedgerRow | None:
        if idempotency_key in self.rows:
            return None
        row = _FakeLedgerRow(
            ticket_id=ticket_id,
            operation_id=operation_id,
            tool_name=tool_name,
            args_hash=args_hash,
            idempotency_key=idempotency_key,
            status=status,
            lease_holder=lease_holder,
            lease_expires_at=(
                datetime.now(UTC) + timedelta(seconds=lease_duration_seconds)
                if lease_holder
                else None
            ),
        )
        self.rows[idempotency_key] = row
        return row

    async def acquire_lease(
        self,
        idempotency_key: str,
        *,
        lease_holder: str,
        duration_seconds: int = 60,
    ) -> bool:
        row = self.rows.get(idempotency_key)
        if row is None or row.status == "succeeded":
            return False
        now = datetime.now(UTC)
        if (
            row.lease_holder is None
            or (row.lease_expires_at is not None and row.lease_expires_at < now)
            or row.status in ("pending", "failed_retryable")
        ):
            row.lease_holder = lease_holder
            row.lease_expires_at = now + timedelta(seconds=duration_seconds)
            row.status = "running"
            return True
        return False

    async def record_success(
        self,
        idempotency_key: str,
        *,
        encrypted_result: str | None = None,
        result_summary: dict[str, object] | None = None,
    ) -> _FakeLedgerRow:
        row = self.rows[idempotency_key]
        row.status = "succeeded"
        row.encrypted_result = encrypted_result
        row.result_summary = result_summary
        row.lease_holder = None
        row.lease_expires_at = None
        return row

    async def record_failure(
        self,
        idempotency_key: str,
        *,
        status: str,
        result_summary: dict[str, object] | None = None,
    ) -> _FakeLedgerRow:
        row = self.rows[idempotency_key]
        row.status = status
        row.result_summary = result_summary
        row.lease_holder = None
        row.lease_expires_at = None
        return row


class _StatefulUserRepo:
    def __init__(self, *, user_id: str, version: int = 1, fail_reads: bool = False) -> None:
        self.user_id = user_id
        self.version = version
        self.fail_reads = fail_reads

    async def query_user(self, args: QueryUserArgs) -> QueryUserResult:
        if self.fail_reads:
            raise TimeoutError("user read timed out")
        return QueryUserResult(
            user_id=args.user_id,
            account_status=AccountStatus.ACTIVE,
            masked_email="a***@example.com",
            version=self.version,
        )


class _FaultyCredentialService:
    """Injects deterministic timeout faults before or after mutating user state."""

    def __init__(self, user_repo: _StatefulUserRepo, mode: str) -> None:
        self._user_repo = user_repo
        self._mode = mode
        self.calls = 0
        self.mutations = 0

    async def reset_password(self, args: ResetPasswordArgs) -> ResetPasswordResult:
        self.calls += 1
        if self._mode == "commit_then_timeout":
            self._user_repo.version += 1
            self.mutations += 1
            raise TimeoutError("receipt lost after commit")
        if self._mode == "fail_first_then_succeed":
            if self.calls == 1:
                raise TimeoutError("timeout before write")
            self._user_repo.version += 1
            self.mutations += 1
            return ResetPasswordResult(
                user_id=args.user_id,
                temporary_password=SecretStr("Tmp-Safe123456"),
                credential_version=self._user_repo.version,
            )
        if self._mode == "timeout_unknown":
            raise TimeoutError("ambiguous timeout")
        raise AssertionError(f"unknown mode {self._mode}")


class _StatefulOrderRepo:
    def __init__(self, *, order_id: str, requester_id: str, amount: Decimal) -> None:
        self.order_id = order_id
        self.requester_id = requester_id
        self.refundable_amount = amount
        self.version = 1

    async def query_order(self, args: QueryOrderArgs) -> QueryOrderResult:
        return QueryOrderResult(
            order_id=self.order_id,
            found=True,
            requester_id=self.requester_id,
            status=OrderStatus.PAID,
            refundable_amount=self.refundable_amount,
            currency="USD",
            version=self.version,
        )


class _CommitThenTimeoutRefundService:
    def __init__(self, order_repo: _StatefulOrderRepo) -> None:
        self._order_repo = order_repo
        self.calls = 0
        self.mutations = 0

    async def process_refund(self, args: ProcessRefundArgs) -> ProcessRefundResult:
        self.calls += 1
        self._order_repo.refundable_amount -= args.amount
        self._order_repo.version += 1
        self.mutations += 1
        raise TimeoutError("refund committed but receipt timed out")


def _make_reset_operation(user_id: str, account_version: int = 1) -> PendingOperation:
    args = ResetPasswordArgs(
        user_id=user_id,
        account_version=account_version,
    )
    return PendingOperation(
        operation_id=f"op-{uuid.uuid4().hex[:12]}",
        tool_name="reset_password",
        validated_args=args,
        args_hash=compute_args_hash(args),
        side_effects="write",
        evidence_result_ids=[],
        proposed_by="action",
        proposed_at=datetime.now(UTC),
        schema_version="1.0.0",
    )


async def test_reset_password_receipt_lost_after_commit_verifies_and_writes_once() -> None:
    user_repo = _StatefulUserRepo(user_id="usr-alice", version=1)
    cred_svc = _FaultyCredentialService(user_repo, mode="commit_then_timeout")
    ledger = _InMemoryOperationRepo()
    audit = InMemoryAuditSink()

    executor = WriteToolExecutor(
        adapters=ToolAdapters(
            knowledge=RecordingKnowledgeStore(result=knowledge_result()),
            user=user_repo,
            order=RecordingOrderRepository(result=order_result()),
            service=RecordingServiceRepository(result=service_result()),
            credential=cred_svc,
            refund=DisabledRefundService(),
            ticket=DisabledTicketService(),
            access_request=DisabledAccessRequestService(),
        ),
        audit=audit,
        ticket_id=uuid.uuid4(),
        trace_id=uuid.uuid4(),
        operation_repo=ledger,  # type: ignore[arg-type]
    )

    op = _make_reset_operation("usr-alice", account_version=1)
    result = await executor.execute(
        agent_id="action",
        operation=op,
        actor=ActorContext(user_id="usr-alice", role="requester", authenticated=True),
        resource=ResourceContext(
            resource_type="user",
            resource_id="usr-alice",
            owner_id="usr-alice",
            status="active",
            version=1,
        ),
    )

    assert result.outcome == ToolOutcome.SUCCEEDED
    assert cred_svc.calls == 1
    assert cred_svc.mutations == 1
    assert user_repo.version == 2
    row = next(iter(ledger.rows.values()))
    assert row.status == "succeeded"
    assert row.result_summary is not None
    assert row.result_summary["verified_via"] == "query_user"
    assert "temporary_password" not in str(row.result_summary)
    assert [a.outcome for a in audit.attempts] == [ToolOutcome.TIMED_OUT, ToolOutcome.SUCCEEDED]


async def test_reset_password_timeout_before_write_retries_and_succeeds_once() -> None:
    user_repo = _StatefulUserRepo(user_id="usr-alice", version=1)
    cred_svc = _FaultyCredentialService(user_repo, mode="fail_first_then_succeed")
    ledger = _InMemoryOperationRepo()
    audit = InMemoryAuditSink()

    executor = WriteToolExecutor(
        adapters=ToolAdapters(
            knowledge=RecordingKnowledgeStore(result=knowledge_result()),
            user=user_repo,
            order=RecordingOrderRepository(result=order_result()),
            service=RecordingServiceRepository(result=service_result()),
            credential=cred_svc,
            refund=DisabledRefundService(),
            ticket=DisabledTicketService(),
            access_request=DisabledAccessRequestService(),
        ),
        audit=audit,
        ticket_id=uuid.uuid4(),
        trace_id=uuid.uuid4(),
        operation_repo=ledger,  # type: ignore[arg-type]
    )

    op = _make_reset_operation("usr-alice", account_version=1)
    result = await executor.execute(
        agent_id="action",
        operation=op,
        actor=ActorContext(user_id="usr-alice", role="requester", authenticated=True),
        resource=ResourceContext(
            resource_type="user",
            resource_id="usr-alice",
            owner_id="usr-alice",
            status="active",
            version=1,
        ),
    )

    assert result.outcome == ToolOutcome.SUCCEEDED
    assert cred_svc.calls == 2
    assert cred_svc.mutations == 1
    assert user_repo.version == 2


async def test_reset_password_unknown_outcome_stops_retries_and_marks_reconciliation() -> None:
    user_repo = _StatefulUserRepo(user_id="usr-alice", version=1, fail_reads=True)
    cred_svc = _FaultyCredentialService(user_repo, mode="timeout_unknown")
    ledger = _InMemoryOperationRepo()
    audit = InMemoryAuditSink()

    executor = WriteToolExecutor(
        adapters=ToolAdapters(
            knowledge=RecordingKnowledgeStore(result=knowledge_result()),
            user=user_repo,
            order=RecordingOrderRepository(result=order_result()),
            service=RecordingServiceRepository(result=service_result()),
            credential=cred_svc,
            refund=DisabledRefundService(),
            ticket=DisabledTicketService(),
            access_request=DisabledAccessRequestService(),
        ),
        audit=audit,
        ticket_id=uuid.uuid4(),
        trace_id=uuid.uuid4(),
        operation_repo=ledger,  # type: ignore[arg-type]
    )

    op = _make_reset_operation("usr-alice", account_version=1)
    first = await executor.execute(
        agent_id="action",
        operation=op,
        actor=ActorContext(user_id="usr-alice", role="requester", authenticated=True),
        resource=ResourceContext(
            resource_type="user",
            resource_id="usr-alice",
            owner_id="usr-alice",
            status="active",
            version=1,
        ),
    )

    assert first.outcome == ToolOutcome.TIMED_OUT
    assert first.error_code == ERROR_OUTCOME_UNKNOWN
    assert cred_svc.calls == 1
    row = next(iter(ledger.rows.values()))
    assert row.status == STATUS_NEEDS_RECONCILIATION

    # Replaying the same operation while still unknown must not re-send the write.
    second = await executor.execute(
        agent_id="action",
        operation=op,
        actor=ActorContext(user_id="usr-alice", role="requester", authenticated=True),
        resource=ResourceContext(
            resource_type="user",
            resource_id="usr-alice",
            owner_id="usr-alice",
            status="active",
            version=1,
        ),
    )
    assert second.outcome == ToolOutcome.TIMED_OUT
    assert second.error_code == ERROR_OUTCOME_UNKNOWN
    assert cred_svc.calls == 1


async def test_stale_lease_recovery_verifies_existing_write_without_reexecution() -> None:
    user_repo = _StatefulUserRepo(user_id="usr-alice", version=2)
    cred_svc = _FaultyCredentialService(user_repo, mode="commit_then_timeout")
    ledger = _InMemoryOperationRepo()
    audit = InMemoryAuditSink()
    ticket_id = uuid.uuid4()

    op = _make_reset_operation("usr-alice", account_version=1)
    from backend.governance.idempotency import derive_idempotency_key

    idem_key = derive_idempotency_key("reset_password", op.operation_id, op.args_hash)
    ledger.rows[idem_key] = _FakeLedgerRow(
        ticket_id=ticket_id,
        operation_id=op.operation_id,
        tool_name="reset_password",
        args_hash=op.args_hash,
        idempotency_key=idem_key,
        status="running",
        lease_holder="crashed-worker",
        lease_expires_at=datetime.now(UTC) - timedelta(seconds=5),
    )

    executor = WriteToolExecutor(
        adapters=ToolAdapters(
            knowledge=RecordingKnowledgeStore(result=knowledge_result()),
            user=user_repo,
            order=RecordingOrderRepository(result=order_result()),
            service=RecordingServiceRepository(result=service_result()),
            credential=cred_svc,
            refund=DisabledRefundService(),
            ticket=DisabledTicketService(),
            access_request=DisabledAccessRequestService(),
        ),
        audit=audit,
        ticket_id=ticket_id,
        trace_id=uuid.uuid4(),
        operation_repo=ledger,  # type: ignore[arg-type]
    )

    result = await executor.execute(
        agent_id="action",
        operation=op,
        actor=ActorContext(user_id="usr-alice", role="requester", authenticated=True),
        resource=ResourceContext(
            resource_type="user",
            resource_id="usr-alice",
            owner_id="usr-alice",
            status="active",
            version=1,
        ),
    )

    assert result.outcome == ToolOutcome.CACHE_HIT
    assert cred_svc.calls == 0
    assert ledger.rows[idem_key].status == "succeeded"


async def test_tampered_args_hash_is_refused_before_execution() -> None:
    user_repo = _StatefulUserRepo(user_id="usr-alice", version=1)
    cred_svc = _FaultyCredentialService(user_repo, mode="fail_first_then_succeed")
    audit = InMemoryAuditSink()

    executor = WriteToolExecutor(
        adapters=ToolAdapters(
            knowledge=RecordingKnowledgeStore(result=knowledge_result()),
            user=user_repo,
            order=RecordingOrderRepository(result=order_result()),
            service=RecordingServiceRepository(result=service_result()),
            credential=cred_svc,
            refund=DisabledRefundService(),
            ticket=DisabledTicketService(),
            access_request=DisabledAccessRequestService(),
        ),
        audit=audit,
        ticket_id=uuid.uuid4(),
        trace_id=uuid.uuid4(),
    )

    args = ResetPasswordArgs(user_id="usr-alice", account_version=1)
    tampered_op = PendingOperation(
        operation_id="op-tampered",
        tool_name="reset_password",
        validated_args=args,
        args_hash="0" * 64,
        side_effects="write",
        evidence_result_ids=[],
        proposed_by="action",
        proposed_at=datetime.now(UTC),
        schema_version="1.0.0",
    )
    result = await executor.execute(
        agent_id="action",
        operation=tampered_op,
        actor=ActorContext(user_id="usr-alice", role="requester", authenticated=True),
        resource=ResourceContext(
            resource_type="user",
            resource_id="usr-alice",
            owner_id="usr-alice",
            status="active",
            version=1,
        ),
    )

    assert result.outcome == ToolOutcome.REJECTED
    assert result.error_code == ERROR_APPROVAL_MISMATCH
    assert cred_svc.calls == 0
    assert len(audit.attempts) == 1
    assert audit.attempts[0].outcome == ToolOutcome.REJECTED


async def test_refund_receipt_lost_after_commit_verifies_order_and_writes_once() -> None:
    order_repo = _StatefulOrderRepo(
        order_id="ord-100",
        requester_id="usr-alice",
        amount=Decimal("200.00"),
    )
    refund_svc = _CommitThenTimeoutRefundService(order_repo)
    ledger = _InMemoryOperationRepo()
    audit = InMemoryAuditSink()

    executor = WriteToolExecutor(
        adapters=ToolAdapters(
            knowledge=RecordingKnowledgeStore(result=knowledge_result()),
            user=RecordingUserRepository(result=user_result()),
            order=order_repo,
            service=RecordingServiceRepository(result=service_result()),
            credential=DisabledCredentialService(),
            refund=refund_svc,
            ticket=DisabledTicketService(),
            access_request=DisabledAccessRequestService(),
        ),
        audit=audit,
        ticket_id=uuid.uuid4(),
        trace_id=uuid.uuid4(),
        operation_repo=ledger,  # type: ignore[arg-type]
    )

    args = ProcessRefundArgs(
        order_id="ord-100",
        requester_id="usr-alice",
        amount=Decimal("150.00"),
        currency="USD",
        order_version=1,
    )
    op = PendingOperation(
        operation_id="op-refund-1",
        tool_name="process_refund",
        validated_args=args,
        args_hash=compute_args_hash(args),
        side_effects="write",
        evidence_result_ids=[],
        proposed_by="action",
        proposed_at=datetime.now(UTC),
        schema_version="1.0.0",
    )
    approval = ApprovalSnapshot(
        approval_id=str(uuid.uuid4()),
        operation_id=op.operation_id,
        args_hash=op.args_hash,
        status=ApprovalStatus.APPROVED,
        version=1,
        expires_at=datetime.now(UTC) + timedelta(minutes=15),
    )

    result = await executor.execute(
        agent_id="action",
        operation=op,
        actor=ActorContext(user_id="usr-alice", role="requester", authenticated=True),
        resource=ResourceContext(
            resource_type="order",
            resource_id="ord-100",
            owner_id="usr-alice",
            status="paid",
            version=1,
            refundable_amount=Decimal("200.00"),
        ),
        approval=approval,
    )

    assert result.outcome == ToolOutcome.SUCCEEDED
    assert refund_svc.calls == 1
    assert refund_svc.mutations == 1
    assert order_repo.refundable_amount == Decimal("50.00")
    assert order_repo.version == 2
    row = next(iter(ledger.rows.values()))
    assert row.status == "succeeded"
    assert row.result_summary is not None
    assert row.result_summary["verified_via"] == "query_order"
