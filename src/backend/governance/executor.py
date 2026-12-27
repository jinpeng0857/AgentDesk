"""Read-only tool execution gateway.

The order is fixed and intentional:

    registry lookup → input schema → agent whitelist → phase 1 read capability
    → timeout → execution → output schema → redaction → audit

Both the whitelist and the read-capability gate run *before* any adapter is
resolved, so in this phase a write tool can never reach an implementation even if
one is wired by mistake. Every attempt, including rejections, is audited.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from time import perf_counter
from typing import Any, Literal, Protocol, cast

from pydantic import BaseModel, ValidationError

from agents.policy import PHASE1_READ_TOOLS, WriteCapabilityDisabled, assess_risk
from agents.schemas import (
    ActorContext,
    ApprovalSnapshot,
    ApprovalStatus,
    PendingOperation,
    PolicyReason,
    ResourceContext,
    ToolOutcome,
    ToolResult,
)
from backend.db.repositories.operations import OperationRepository, SessionOperationRepository
from backend.governance.audit import AuditSink, ToolAttempt, redact_mapping
from backend.governance.encryption import ResultEncryptor
from backend.governance.idempotency import (
    canonical_json,
    compute_args_hash,
    derive_idempotency_key,
    validate_approval_binding,
)
from backend.governance.locks import ExecutionLock
from tools.context import (
    AccessRequestService,
    CredentialService,
    KnowledgeStore,
    OrderRepository,
    RefundService,
    ServiceRepository,
    TicketService,
    UserRepository,
)
from tools.registry import AGENT_TOOL_WHITELIST, TOOL_MODEL_PAIRS, TOOL_REGISTRY, ToolSpec
from tools.schemas import (
    CheckServiceArgs,
    CreateTicketArgs,
    ProcessRefundArgs,
    QueryOrderArgs,
    QueryUserArgs,
    RequestAccessArgs,
    ResetPasswordArgs,
    SearchKnowledgeArgs,
    SearchKnowledgeResult,
    ToolName,
    ToolResultUnion,
)

ERROR_UNKNOWN_TOOL = "UNKNOWN_TOOL"
ERROR_NOT_PERMITTED = "TOOL_NOT_PERMITTED_FOR_AGENT"
ERROR_WRITE_DISABLED = "WRITE_CAPABILITY_DISABLED"
ERROR_INVALID_ARGUMENTS = "INVALID_ARGUMENTS"
ERROR_POLICY_DENIED = "POLICY_DENIED"
ERROR_APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
ERROR_APPROVAL_MISMATCH = "APPROVAL_MISMATCH"
ERROR_CONCURRENT_EXECUTION = "CONCURRENT_EXECUTION"
ERROR_TIMEOUT = "TOOL_TIMEOUT"
ERROR_OUTCOME_UNKNOWN = "WRITE_OUTCOME_UNKNOWN"
ERROR_EXECUTION = "TOOL_EXECUTION_FAILED"
ERROR_INVALID_RESULT = "INVALID_TOOL_RESULT"
STATUS_NEEDS_RECONCILIATION = "needs_reconciliation"
STATUS_RECONCILED = "reconciled"
MAX_TOOL_ATTEMPTS: int = 3


class WriteEvidenceChecker(Protocol):
    """Independent read-only verifier checking business write tables by operation_id."""

    async def verify_by_operation_id(
        self,
        tool_name: str,
        operation_id: str,
    ) -> tuple[Literal["written", "not_written", "unknown"], dict[str, object]]: ...


def _read_result_summary(tool_name: str, data: BaseModel) -> dict[str, object]:
    """Keep knowledge IDs for retrieval scoring without persisting document text."""
    if tool_name == "search_knowledge" and isinstance(data, SearchKnowledgeResult):
        return {
            "kind": "search_knowledge",
            "document_ids": list(dict.fromkeys(ref.document_id for ref in data.refs)),
            "ref_count": len(data.refs),
        }
    return redact_mapping(data.model_dump(mode="json"))


@dataclass(frozen=True)
class ToolAdapters:
    """The eight domain Protocols the gateway may dispatch to."""

    knowledge: KnowledgeStore
    user: UserRepository
    order: OrderRepository
    service: ServiceRepository
    credential: CredentialService
    refund: RefundService
    ticket: TicketService
    access_request: AccessRequestService


def _elapsed_ms(started: float) -> int:
    return max(0, int((perf_counter() - started) * 1000))


def _unknown_evidence(tool_name: str, operation_id: str | None) -> tuple[str, dict[str, object]]:
    return (
        "unknown",
        {
            "tool_name": tool_name,
            "operation_id": operation_id,
            "reconciliation_required": True,
            "error": ERROR_OUTCOME_UNKNOWN,
        },
    )


def _dump_args_for_audit(
    args: Mapping[str, object] | BaseModel | None,
    *,
    mode: Literal["json", "python"],
) -> dict[str, object]:
    if isinstance(args, BaseModel):
        return redact_mapping(args.model_dump(mode=mode))
    if isinstance(args, Mapping):
        return redact_mapping(dict(args))
    return {}


async def _dispatch_adapter(adapters: ToolAdapters, tool_name: str, args: BaseModel) -> BaseModel:
    match args:
        case SearchKnowledgeArgs():
            return await adapters.knowledge.search(args)
        case QueryUserArgs():
            return await adapters.user.query_user(args)
        case QueryOrderArgs():
            return await adapters.order.query_order(args)
        case CheckServiceArgs():
            return await adapters.service.check_service(args)
        case CreateTicketArgs():
            return await adapters.ticket.create_ticket(args)
        case RequestAccessArgs():
            return await adapters.access_request.request_access(args)
        case ResetPasswordArgs():
            return await adapters.credential.reset_password(args)
        case ProcessRefundArgs():
            return await adapters.refund.process_refund(args)
    raise ValueError(f"no adapter mapping for {tool_name!r}")


async def _record_and_build(
    *,
    audit: AuditSink,
    ticket_id: uuid.UUID,
    trace_id: uuid.UUID,
    request_id: str,
    agent_id: str,
    tool_name: str,
    operation_id: str | None,
    args_summary: dict[str, object],
    result_summary: dict[str, object] | None,
    outcome: ToolOutcome,
    started: float,
    data: ToolResultUnion | None = None,
    error_code: str | None = None,
    retry_count: int = 0,
) -> ToolResult:
    latency_ms = _elapsed_ms(started)
    await audit.record(
        ToolAttempt(
            request_id=request_id,
            ticket_id=ticket_id,
            trace_id=trace_id,
            operation_id=operation_id,
            agent_id=agent_id,
            tool_name=tool_name,
            args_summary=args_summary,
            result_summary=result_summary,
            outcome=outcome,
            latency_ms=latency_ms,
            retry_count=retry_count,
        )
    )
    return ToolResult(
        request_id=request_id,
        operation_id=operation_id,
        tool_name=cast(ToolName, tool_name),
        outcome=outcome,
        data=data,
        error_code=error_code,
        retry_count=retry_count,
        latency_ms=latency_ms,
    )


class ReadToolExecutor:
    """Single entry point for every tool attempt in the read-only phase."""

    def __init__(
        self,
        *,
        adapters: ToolAdapters,
        audit: AuditSink,
        ticket_id: uuid.UUID,
        trace_id: uuid.UUID,
        registry: Mapping[str, ToolSpec] = TOOL_REGISTRY,
    ) -> None:
        self._adapters = adapters
        self._audit = audit
        self._ticket_id = ticket_id
        self._trace_id = trace_id
        self._registry = registry

    async def execute(
        self,
        *,
        agent_id: str,
        tool_name: str,
        raw_args: Mapping[str, object],
        ticket_id: uuid.UUID | None = None,
        trace_id: uuid.UUID | None = None,
    ) -> ToolResult:
        request_id = uuid.uuid4().hex
        started = perf_counter()
        eff_ticket_id = ticket_id or self._ticket_id
        eff_trace_id = trace_id or self._trace_id

        async def finish(
            args_obj: Mapping[str, object] | BaseModel,
            outcome: ToolOutcome,
            error_code: str | None,
            *,
            data: ToolResultUnion | None = None,
            result_summary: dict[str, object] | None = None,
            retry_count: int = 0,
        ) -> ToolResult:
            return await _record_and_build(
                audit=self._audit,
                ticket_id=eff_ticket_id,
                trace_id=eff_trace_id,
                request_id=request_id,
                agent_id=agent_id,
                tool_name=tool_name,
                operation_id=None,
                args_summary=_dump_args_for_audit(args_obj, mode="json"),
                result_summary=result_summary,
                outcome=outcome,
                started=started,
                data=data,
                error_code=error_code,
                retry_count=retry_count,
            )

        spec = self._registry.get(tool_name)
        if spec is None:
            return await finish(raw_args, ToolOutcome.REJECTED, ERROR_UNKNOWN_TOOL)
        if tool_name not in AGENT_TOOL_WHITELIST.get(agent_id, ()):
            return await finish(raw_args, ToolOutcome.REJECTED, ERROR_NOT_PERMITTED)
        if tool_name not in PHASE1_READ_TOOLS:
            return await finish(raw_args, ToolOutcome.REJECTED, ERROR_WRITE_DISABLED)

        input_model, result_model = TOOL_MODEL_PAIRS[cast(ToolName, tool_name)]
        try:
            validated = input_model.model_validate(dict(raw_args))
        except ValidationError:
            return await finish(raw_args, ToolOutcome.REJECTED, ERROR_INVALID_ARGUMENTS)

        produced: BaseModel | None = None
        last_retry_count = 0
        for attempt_idx in range(MAX_TOOL_ATTEMPTS):
            last_retry_count = attempt_idx
            attempt_started = perf_counter()
            try:
                async with asyncio.timeout(spec.timeout_s):
                    produced = await _dispatch_adapter(self._adapters, tool_name, validated)
                break
            except TimeoutError:
                await self._audit.record(
                    ToolAttempt(
                        request_id=request_id,
                        ticket_id=eff_ticket_id,
                        trace_id=eff_trace_id,
                        agent_id=agent_id,
                        tool_name=tool_name,
                        args_summary=_dump_args_for_audit(validated, mode="json"),
                        result_summary=None,
                        outcome=ToolOutcome.TIMED_OUT,
                        latency_ms=_elapsed_ms(attempt_started),
                        retry_count=attempt_idx,
                    )
                )
                if attempt_idx == MAX_TOOL_ATTEMPTS - 1:
                    return ToolResult(
                        request_id=request_id,
                        operation_id=None,
                        tool_name=cast(ToolName, tool_name),
                        outcome=ToolOutcome.TIMED_OUT,
                        data=None,
                        error_code=ERROR_TIMEOUT,
                        retry_count=attempt_idx,
                        latency_ms=_elapsed_ms(started),
                    )
            except WriteCapabilityDisabled:
                return await finish(
                    validated, ToolOutcome.REJECTED, ERROR_WRITE_DISABLED, retry_count=attempt_idx
                )
            except Exception:
                return await finish(
                    validated, ToolOutcome.FAILED_FINAL, ERROR_EXECUTION, retry_count=attempt_idx
                )

        try:
            data = result_model.model_validate(produced)
        except ValidationError:
            return await finish(
                validated,
                ToolOutcome.FAILED_FINAL,
                ERROR_INVALID_RESULT,
                retry_count=last_retry_count,
            )

        return await finish(
            validated,
            ToolOutcome.SUCCEEDED,
            None,
            data=cast(ToolResultUnion, data),
            result_summary=_read_result_summary(tool_name, data),
            retry_count=last_retry_count,
        )


class WriteToolExecutor:
    """Unified execution gateway for write operations with idempotency, approval, and audit.

    The execution order is fixed and audited:
        registry lookup → agent whitelist → input validation → policy & approval evaluation
        → idempotency & ledger lease → timeout / retry → adapter execution
        → result validation → redaction → audit logging
    """

    def __init__(
        self,
        *,
        adapters: ToolAdapters,
        audit: AuditSink,
        ticket_id: uuid.UUID,
        trace_id: uuid.UUID,
        operation_repo: OperationRepository | SessionOperationRepository | Any | None = None,
        registry: Mapping[str, ToolSpec] = TOOL_REGISTRY,
        encryptor: ResultEncryptor | None = None,
        evidence_checker: WriteEvidenceChecker | None = None,
        execution_lock: ExecutionLock | None = None,
        lock_ttl_s: int = 30,
    ) -> None:
        self._adapters = adapters
        self._audit = audit
        self._ticket_id = ticket_id
        self._trace_id = trace_id
        self._operation_repo = operation_repo
        self._registry = registry
        self._encryptor = encryptor or ResultEncryptor()
        self._evidence_checker = evidence_checker
        self._execution_lock = execution_lock
        self._lock_ttl_s = lock_ttl_s

    async def _finish(
        self,
        *,
        request_id: str,
        agent_id: str,
        tool_name: str,
        operation_id: str | None,
        args_obj: Mapping[str, object] | BaseModel | None,
        outcome: ToolOutcome,
        error_code: str | None,
        started: float,
        data: ToolResultUnion | None = None,
        result_summary: dict[str, object] | None = None,
        retry_count: int = 0,
    ) -> ToolResult:
        return await _record_and_build(
            audit=self._audit,
            ticket_id=self._ticket_id,
            trace_id=self._trace_id,
            request_id=request_id,
            agent_id=agent_id,
            tool_name=tool_name,
            operation_id=operation_id,
            args_summary=_dump_args_for_audit(args_obj, mode="python"),
            result_summary=result_summary,
            outcome=outcome,
            started=started,
            data=data,
            error_code=error_code,
            retry_count=retry_count,
        )

    async def execute(
        self,
        *,
        agent_id: str,
        operation: PendingOperation,
        actor: ActorContext,
        resource: ResourceContext | None = None,
        approval: ApprovalSnapshot | None = None,
    ) -> ToolResult:
        request_id = uuid.uuid4().hex
        started = perf_counter()

        if isinstance(operation, Mapping):
            tool_name = str(operation.get("tool_name", ""))
            operation_id = operation.get("operation_id")
            raw_args = operation.get("validated_args") or operation.get("arguments")
            args_hash = operation.get("args_hash")
        else:
            tool_name = getattr(operation, "tool_name", "")
            operation_id = getattr(operation, "operation_id", None)
            raw_args = getattr(operation, "validated_args", None)
            args_hash = getattr(operation, "args_hash", None)

        async def refuse(
            args_obj: Mapping[str, object] | BaseModel | None, error_code: str
        ) -> ToolResult:
            return await self._finish(
                request_id=request_id,
                agent_id=agent_id,
                tool_name=tool_name,
                operation_id=operation_id,
                args_obj=args_obj,
                outcome=ToolOutcome.REJECTED,
                error_code=error_code,
                started=started,
            )

        spec = self._registry.get(tool_name)
        if spec is None:
            return await refuse(raw_args, ERROR_UNKNOWN_TOOL)
        if tool_name not in AGENT_TOOL_WHITELIST.get(agent_id, ()) or spec.side_effects != "write":
            return await refuse(raw_args, ERROR_NOT_PERMITTED)
        if tool_name not in TOOL_MODEL_PAIRS:
            return await refuse(raw_args, ERROR_UNKNOWN_TOOL)

        input_model, result_model = TOOL_MODEL_PAIRS[tool_name]
        if isinstance(raw_args, BaseModel):
            validated = raw_args
        else:
            try:
                validated = input_model.model_validate(dict(raw_args or {}))
            except ValidationError:
                return await refuse(raw_args, ERROR_INVALID_ARGUMENTS)

        computed_args_hash = compute_args_hash(validated)
        if args_hash and args_hash != computed_args_hash:
            return await refuse(validated, ERROR_APPROVAL_MISMATCH)
        args_hash = computed_args_hash
        idempotency_key = derive_idempotency_key(tool_name, operation_id or "", args_hash)

        decision = assess_risk(operation, actor=actor, resource=resource)
        if not decision.allowed:
            # Crash-recovery replay: if this exact operation already succeeded/reconciled,
            # return the durable cache hit instead of misclassifying as stale-resource denial.
            if self._operation_repo is not None and decision.reason_code in (
                PolicyReason.DENY_STALE_RESOURCE,
                PolicyReason.DENY_RESOURCE_STATE,
                PolicyReason.DENY_INSUFFICIENT_REFUNDABLE_AMOUNT,
            ):
                prior = await self._operation_repo.get_by_idempotency_key(idempotency_key)
                if prior is not None and getattr(prior, "status", None) in (
                    "succeeded",
                    STATUS_RECONCILED,
                ):
                    return await self._handle_cache_hit(
                        request_id=request_id,
                        agent_id=agent_id,
                        tool_name=tool_name,
                        operation_id=operation_id,
                        validated=validated,
                        existing=prior,
                        result_model=result_model,
                        started=started,
                    )
            return await refuse(validated, ERROR_POLICY_DENIED)

        if decision.require_human:
            if (
                approval is None
                or approval.status != ApprovalStatus.APPROVED
                or approval.expires_at < datetime.now(UTC)
            ):
                return await refuse(validated, ERROR_APPROVAL_REQUIRED)
            try:
                validate_approval_binding(
                    approved_operation_id=approval.operation_id,
                    approved_args_hash=approval.args_hash,
                    pending_operation_id=operation_id or "",
                    pending_args_hash=args_hash,
                )
            except ValueError:
                return await refuse(validated, ERROR_APPROVAL_MISMATCH)

        lock_key = f"lock:op:{idempotency_key}"
        lock_acquired = False
        if self._execution_lock is not None:
            lock_acquired = await self._execution_lock.acquire(
                lock_key, token=request_id, ttl_s=self._lock_ttl_s
            )
            if not lock_acquired:
                return await refuse(validated, ERROR_CONCURRENT_EXECUTION)

        try:
            return await self._execute_locked(
                request_id=request_id,
                agent_id=agent_id,
                tool_name=tool_name,
                operation_id=operation_id,
                validated=validated,
                args_hash=args_hash,
                idempotency_key=idempotency_key,
                spec=spec,
                result_model=result_model,
                started=started,
            )
        finally:
            if lock_acquired and self._execution_lock is not None:
                await self._execution_lock.release(lock_key, token=request_id)

    async def _reconcile_written_to_cache_hit(
        self,
        *,
        request_id: str,
        agent_id: str,
        tool_name: str,
        operation_id: str | None,
        validated: BaseModel,
        idempotency_key: str,
        evidence: dict[str, object],
        result_model: type[BaseModel],
        started: float,
    ) -> ToolResult:
        assert self._operation_repo is not None
        await self._operation_repo.record_success(
            idempotency_key, encrypted_result=None, result_summary=evidence
        )
        existing = await self._operation_repo.get_by_idempotency_key(idempotency_key)
        return await self._handle_cache_hit(
            request_id=request_id,
            agent_id=agent_id,
            tool_name=tool_name,
            operation_id=operation_id,
            validated=validated,
            existing=existing,
            result_model=result_model,
            started=started,
        )

    async def _execute_locked(
        self,
        *,
        request_id: str,
        agent_id: str,
        tool_name: str,
        operation_id: str | None,
        validated: BaseModel,
        args_hash: str,
        idempotency_key: str,
        spec: ToolSpec,
        result_model: type[BaseModel],
        started: float,
    ) -> ToolResult:
        if self._operation_repo is not None:
            existing = await self._operation_repo.get_by_idempotency_key(idempotency_key)
            if existing is not None:
                existing_status = getattr(existing, "status", None)
                if existing_status in ("succeeded", STATUS_RECONCILED):
                    return await self._handle_cache_hit(
                        request_id=request_id,
                        agent_id=agent_id,
                        tool_name=tool_name,
                        operation_id=operation_id,
                        validated=validated,
                        existing=existing,
                        result_model=result_model,
                        started=started,
                    )
                if existing_status == STATUS_NEEDS_RECONCILIATION:
                    verdict, evidence = await self._verify_write_evidence(
                        tool_name=tool_name,
                        validated=validated,
                        operation_id=operation_id,
                        pre_state=None,
                    )
                    if verdict == "written":
                        return await self._reconcile_written_to_cache_hit(
                            request_id=request_id,
                            agent_id=agent_id,
                            tool_name=tool_name,
                            operation_id=operation_id,
                            validated=validated,
                            idempotency_key=idempotency_key,
                            evidence=evidence,
                            result_model=result_model,
                            started=started,
                        )
                    if verdict == "unknown":
                        return await self._record_unknown_outcome(
                            request_id=request_id,
                            agent_id=agent_id,
                            tool_name=tool_name,
                            operation_id=operation_id,
                            validated=validated,
                            idempotency_key=idempotency_key,
                            evidence=evidence,
                            started=started,
                            retry_count=0,
                        )

                if not await self._operation_repo.acquire_lease(
                    idempotency_key, lease_holder=request_id
                ):
                    return await self._finish(
                        request_id=request_id,
                        agent_id=agent_id,
                        tool_name=tool_name,
                        operation_id=operation_id,
                        args_obj=validated,
                        outcome=ToolOutcome.REJECTED,
                        error_code=ERROR_CONCURRENT_EXECUTION,
                        started=started,
                    )
                # After reclaiming a stale running lease, verify whether the prior
                # attempt already committed before re-executing the write.
                if existing_status == "running":
                    verdict, evidence = await self._verify_write_evidence(
                        tool_name=tool_name,
                        validated=validated,
                        operation_id=operation_id,
                        pre_state=None,
                    )
                    if verdict == "written":
                        return await self._reconcile_written_to_cache_hit(
                            request_id=request_id,
                            agent_id=agent_id,
                            tool_name=tool_name,
                            operation_id=operation_id,
                            validated=validated,
                            idempotency_key=idempotency_key,
                            evidence=evidence,
                            result_model=result_model,
                            started=started,
                        )
            else:
                created = await self._operation_repo.create_operation(
                    ticket_id=self._ticket_id,
                    operation_id=operation_id or "",
                    tool_name=tool_name,
                    args_hash=args_hash,
                    idempotency_key=idempotency_key,
                    status="running",
                    lease_holder=request_id,
                )
                if created is None:
                    existing = await self._operation_repo.get_by_idempotency_key(idempotency_key)
                    if existing is not None and getattr(existing, "status", None) in (
                        "succeeded",
                        STATUS_RECONCILED,
                    ):
                        return await self._handle_cache_hit(
                            request_id=request_id,
                            agent_id=agent_id,
                            tool_name=tool_name,
                            operation_id=operation_id,
                            validated=validated,
                            existing=existing,
                            result_model=result_model,
                            started=started,
                        )
                    if not await self._operation_repo.acquire_lease(
                        idempotency_key, lease_holder=request_id
                    ):
                        return await self._finish(
                            request_id=request_id,
                            agent_id=agent_id,
                            tool_name=tool_name,
                            operation_id=operation_id,
                            args_obj=validated,
                            outcome=ToolOutcome.REJECTED,
                            error_code=ERROR_CONCURRENT_EXECUTION,
                            started=started,
                        )

        pre_state = await self._snapshot_pre_write_state(validated)

        produced: BaseModel | None = None
        last_retry_count = 0
        for attempt_idx in range(MAX_TOOL_ATTEMPTS):
            last_retry_count = attempt_idx
            attempt_started = perf_counter()
            try:
                async with asyncio.timeout(spec.timeout_s):
                    produced = await _dispatch_adapter(self._adapters, tool_name, validated)
                break
            except TimeoutError:
                await self._audit.record(
                    ToolAttempt(
                        request_id=request_id,
                        ticket_id=self._ticket_id,
                        trace_id=self._trace_id,
                        operation_id=operation_id,
                        agent_id=agent_id,
                        tool_name=tool_name,
                        args_summary=_dump_args_for_audit(validated, mode="python"),
                        result_summary=None,
                        outcome=ToolOutcome.TIMED_OUT,
                        latency_ms=_elapsed_ms(attempt_started),
                        retry_count=attempt_idx,
                    )
                )
                verdict, evidence = await self._verify_write_evidence(
                    tool_name=tool_name,
                    validated=validated,
                    operation_id=operation_id,
                    pre_state=pre_state,
                )
                if verdict == "written":
                    if self._operation_repo is not None:
                        await self._operation_repo.record_success(
                            idempotency_key, encrypted_result=None, result_summary=evidence
                        )
                    return await self._finish(
                        request_id=request_id,
                        agent_id=agent_id,
                        tool_name=tool_name,
                        operation_id=operation_id,
                        args_obj=validated,
                        outcome=ToolOutcome.SUCCEEDED,
                        error_code=None,
                        started=started,
                        result_summary=evidence,
                        retry_count=attempt_idx,
                    )
                if verdict == "unknown":
                    return await self._record_unknown_outcome(
                        request_id=request_id,
                        agent_id=agent_id,
                        tool_name=tool_name,
                        operation_id=operation_id,
                        validated=validated,
                        idempotency_key=idempotency_key,
                        evidence=evidence,
                        started=started,
                        retry_count=attempt_idx,
                    )
                if attempt_idx == MAX_TOOL_ATTEMPTS - 1:
                    if self._operation_repo is not None:
                        await self._operation_repo.record_failure(
                            idempotency_key,
                            status="failed_final",
                            result_summary={"error": ERROR_TIMEOUT},
                        )
                    return ToolResult(
                        request_id=request_id,
                        operation_id=operation_id,
                        tool_name=cast(ToolName, tool_name),
                        outcome=ToolOutcome.TIMED_OUT,
                        data=None,
                        error_code=ERROR_TIMEOUT,
                        retry_count=attempt_idx,
                        latency_ms=_elapsed_ms(started),
                    )
            except Exception as exc:
                if self._operation_repo is not None:
                    await self._operation_repo.record_failure(
                        idempotency_key,
                        status="failed_final",
                        result_summary={"error": str(exc)[:200]},
                    )
                return await self._finish(
                    request_id=request_id,
                    agent_id=agent_id,
                    tool_name=tool_name,
                    operation_id=operation_id,
                    args_obj=validated,
                    outcome=ToolOutcome.FAILED_FINAL,
                    error_code=ERROR_EXECUTION,
                    started=started,
                    retry_count=attempt_idx,
                )

        try:
            data = result_model.model_validate(produced)
        except ValidationError:
            if self._operation_repo is not None:
                await self._operation_repo.record_failure(
                    idempotency_key,
                    status="failed_final",
                    result_summary={"error": ERROR_INVALID_RESULT},
                )
            return await self._finish(
                request_id=request_id,
                agent_id=agent_id,
                tool_name=tool_name,
                operation_id=operation_id,
                args_obj=validated,
                outcome=ToolOutcome.FAILED_FINAL,
                error_code=ERROR_INVALID_RESULT,
                started=started,
                retry_count=last_retry_count,
            )

        result_dict = data.model_dump(mode="python")
        result_summary = redact_mapping(result_dict)
        if self._operation_repo is not None:
            encrypted_payload = self._encryptor.encrypt(canonical_json(result_dict))
            await self._operation_repo.record_success(
                idempotency_key,
                encrypted_result=encrypted_payload,
                result_summary=result_summary,
            )

        return await self._finish(
            request_id=request_id,
            agent_id=agent_id,
            tool_name=tool_name,
            operation_id=operation_id,
            args_obj=validated,
            outcome=ToolOutcome.SUCCEEDED,
            error_code=None,
            started=started,
            data=cast(ToolResultUnion, data),
            result_summary=result_summary,
            retry_count=last_retry_count,
        )

    async def _handle_cache_hit(
        self,
        *,
        request_id: str,
        agent_id: str,
        tool_name: str,
        operation_id: str | None,
        validated: BaseModel,
        existing: Any,
        result_model: type[BaseModel],
        started: float,
    ) -> ToolResult:
        cached_data: ToolResultUnion | None = None
        enc = getattr(existing, "encrypted_result", None)
        if enc:
            with contextlib.suppress(Exception):
                cached_data = cast(
                    ToolResultUnion,
                    result_model.model_validate(json.loads(self._encryptor.decrypt(enc))),
                )
            if cached_data is None:
                with contextlib.suppress(Exception):
                    cached_data = cast(
                        ToolResultUnion,
                        result_model.model_validate(json.loads(enc)),
                    )
        if cached_data is None:
            summary_dict = getattr(existing, "result_summary", None)
            if summary_dict:
                with contextlib.suppress(Exception):
                    cached_data = cast(
                        ToolResultUnion,
                        result_model.model_validate(summary_dict),
                    )
        res_summary = getattr(existing, "result_summary", None) or (
            redact_mapping(cached_data.model_dump(mode="python")) if cached_data else {}
        )
        return await self._finish(
            request_id=request_id,
            agent_id=agent_id,
            tool_name=tool_name,
            operation_id=operation_id,
            args_obj=validated,
            outcome=ToolOutcome.CACHE_HIT,
            error_code=None,
            started=started,
            data=cached_data,
            result_summary=res_summary,
        )

    async def _snapshot_pre_write_state(
        self, validated: BaseModel
    ) -> dict[str, object] | None:
        """Capture pre-write business state for independent post-timeout verification."""
        if isinstance(validated, ResetPasswordArgs):
            return {"account_version": validated.account_version}
        if isinstance(validated, ProcessRefundArgs):
            try:
                order = await self._adapters.order.query_order(
                    QueryOrderArgs(order_id=validated.order_id)
                )
            except Exception:
                return None
            if order.found:
                return {
                    "order_version": order.version,
                    "refundable_amount": order.refundable_amount,
                }
        return None

    async def _verify_write_evidence(
        self,
        *,
        tool_name: str,
        validated: BaseModel,
        operation_id: str | None,
        pre_state: dict[str, object] | None,
    ) -> tuple[str, dict[str, object]]:
        """Independently verify whether a timed-out or stale write actually committed."""
        if self._evidence_checker is not None and operation_id:
            return await self._evidence_checker.verify_by_operation_id(tool_name, operation_id)

        if isinstance(validated, ResetPasswordArgs):
            try:
                user = await self._adapters.user.query_user(
                    QueryUserArgs(user_id=validated.user_id)
                )
            except Exception:
                return _unknown_evidence(tool_name, operation_id)
            verdict = "written" if user.version > validated.account_version else "not_written"
            return (
                verdict,
                {
                    "verified_via": "query_user",
                    "user_id": user.user_id,
                    "credential_version": user.version,
                    "operation_id": operation_id,
                },
            )

        if isinstance(validated, ProcessRefundArgs):
            if pre_state is None:
                return _unknown_evidence(tool_name, operation_id)
            try:
                order = await self._adapters.order.query_order(
                    QueryOrderArgs(order_id=validated.order_id)
                )
            except Exception:
                return _unknown_evidence(tool_name, operation_id)
            pre_version = pre_state.get("order_version")
            pre_refundable = pre_state.get("refundable_amount")
            if order.found and isinstance(pre_version, int) and order.version is not None:
                if order.version > pre_version or (
                    isinstance(pre_refundable, Decimal)
                    and order.refundable_amount is not None
                    and order.refundable_amount < pre_refundable
                ):
                    return (
                        "written",
                        {
                            "verified_via": "query_order",
                            "order_id": order.order_id,
                            "order_version": order.version,
                            "refundable_amount": str(order.refundable_amount),
                            "operation_id": operation_id,
                        },
                    )
                return (
                    "not_written",
                    {
                        "verified_via": "query_order",
                        "order_id": order.order_id,
                        "order_version": order.version,
                        "operation_id": operation_id,
                    },
                )
            return _unknown_evidence(tool_name, operation_id)

        return _unknown_evidence(tool_name, operation_id)

    async def _record_unknown_outcome(
        self,
        *,
        request_id: str,
        agent_id: str,
        tool_name: str,
        operation_id: str | None,
        validated: BaseModel,
        idempotency_key: str,
        evidence: dict[str, object],
        started: float,
        retry_count: int,
    ) -> ToolResult:
        """Stop automatic retries and mark operation for human reconciliation."""
        summary = dict(evidence)
        summary["reconciliation_required"] = True
        summary["error"] = ERROR_OUTCOME_UNKNOWN
        if self._operation_repo is not None:
            await self._operation_repo.record_failure(
                idempotency_key,
                status=STATUS_NEEDS_RECONCILIATION,
                result_summary=summary,
            )
        return await self._finish(
            request_id=request_id,
            agent_id=agent_id,
            tool_name=tool_name,
            operation_id=operation_id,
            args_obj=validated,
            outcome=ToolOutcome.TIMED_OUT,
            error_code=ERROR_OUTCOME_UNKNOWN,
            started=started,
            result_summary=summary,
            retry_count=retry_count,
        )
