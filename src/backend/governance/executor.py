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
from typing import Any, cast

from pydantic import BaseModel, ValidationError

from agents.policy import PHASE1_READ_TOOLS, WriteCapabilityDisabled, assess_risk
from agents.schemas import (
    ActorContext,
    ApprovalSnapshot,
    ApprovalStatus,
    PendingOperation,
    ResourceContext,
    ToolOutcome,
    ToolResult,
)
from backend.db.repositories.operations import OperationRepository
from backend.governance.audit import AuditSink, ToolAttempt, redact_mapping
from backend.governance.encryption import ResultEncryptor
from backend.governance.idempotency import (
    canonical_json,
    compute_args_hash,
    derive_idempotency_key,
    validate_approval_binding,
)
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
MAX_TOOL_ATTEMPTS: int = 3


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
    ) -> ToolResult:
        request_id = uuid.uuid4().hex
        started = perf_counter()

        spec = self._registry.get(tool_name)
        if spec is None:
            return await self._refuse(
                request_id, agent_id, tool_name, raw_args, ERROR_UNKNOWN_TOOL, started
            )

        if tool_name not in AGENT_TOOL_WHITELIST.get(agent_id, ()):
            return await self._refuse(
                request_id, agent_id, tool_name, raw_args, ERROR_NOT_PERMITTED, started
            )

        if tool_name not in PHASE1_READ_TOOLS:
            return await self._refuse(
                request_id, agent_id, tool_name, raw_args, ERROR_WRITE_DISABLED, started
            )

        input_model, result_model = TOOL_MODEL_PAIRS[cast(ToolName, tool_name)]
        try:
            validated = input_model.model_validate(dict(raw_args))
        except ValidationError:
            return await self._refuse(
                request_id, agent_id, tool_name, raw_args, ERROR_INVALID_ARGUMENTS, started
            )

        produced: BaseModel | None = None
        last_retry_count = 0
        for attempt_idx in range(MAX_TOOL_ATTEMPTS):
            last_retry_count = attempt_idx
            attempt_started = perf_counter()
            try:
                async with asyncio.timeout(spec.timeout_s):
                    produced = await self._dispatch(tool_name, validated)
                break
            except TimeoutError:
                await self._audit.record(
                    ToolAttempt(
                        request_id=request_id,
                        ticket_id=self._ticket_id,
                        trace_id=self._trace_id,
                        agent_id=agent_id,
                        tool_name=tool_name,
                        args_summary=redact_mapping(validated.model_dump(mode="json")),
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
                continue
            except WriteCapabilityDisabled:
                return await self._reject(
                    request_id,
                    agent_id,
                    tool_name,
                    validated,
                    ToolOutcome.REJECTED,
                    ERROR_WRITE_DISABLED,
                    started,
                    retry_count=attempt_idx,
                )
            except Exception:
                # Unknown failure: classified as final so it is not retried blindly.
                return await self._reject(
                    request_id,
                    agent_id,
                    tool_name,
                    validated,
                    ToolOutcome.FAILED_FINAL,
                    ERROR_EXECUTION,
                    started,
                    retry_count=attempt_idx,
                )

        try:
            data = result_model.model_validate(produced)
        except ValidationError:
            return await self._reject(
                request_id,
                agent_id,
                tool_name,
                validated,
                ToolOutcome.FAILED_FINAL,
                ERROR_INVALID_RESULT,
                started,
                retry_count=last_retry_count,
            )

        latency_ms = _elapsed_ms(started)
        await self._audit.record(
            ToolAttempt(
                request_id=request_id,
                ticket_id=self._ticket_id,
                trace_id=self._trace_id,
                agent_id=agent_id,
                tool_name=tool_name,
                args_summary=redact_mapping(validated.model_dump(mode="json")),
                result_summary=_read_result_summary(tool_name, data),
                outcome=ToolOutcome.SUCCEEDED,
                latency_ms=latency_ms,
                retry_count=last_retry_count,
            )
        )
        return ToolResult(
            request_id=request_id,
            operation_id=None,
            tool_name=cast(ToolName, tool_name),
            outcome=ToolOutcome.SUCCEEDED,
            data=cast(ToolResultUnion, data),
            error_code=None,
            retry_count=last_retry_count,
            latency_ms=latency_ms,
        )

    async def _refuse(
        self,
        request_id: str,
        agent_id: str,
        tool_name: str,
        raw_args: Mapping[str, object],
        error_code: str,
        started: float,
    ) -> ToolResult:
        """Reject before any adapter lookup; the raw arguments are still redacted."""
        latency_ms = _elapsed_ms(started)
        await self._audit.record(
            ToolAttempt(
                request_id=request_id,
                ticket_id=self._ticket_id,
                trace_id=self._trace_id,
                agent_id=agent_id,
                tool_name=tool_name,
                args_summary=redact_mapping(raw_args),
                result_summary=None,
                outcome=ToolOutcome.REJECTED,
                latency_ms=latency_ms,
            )
        )
        return ToolResult(
            request_id=request_id,
            operation_id=None,
            tool_name=cast(ToolName, tool_name),
            outcome=ToolOutcome.REJECTED,
            data=None,
            error_code=error_code,
            retry_count=0,
            latency_ms=latency_ms,
        )

    async def _reject(
        self,
        request_id: str,
        agent_id: str,
        tool_name: str,
        validated: BaseModel,
        outcome: ToolOutcome,
        error_code: str,
        started: float,
        retry_count: int = 0,
    ) -> ToolResult:
        latency_ms = _elapsed_ms(started)
        await self._audit.record(
            ToolAttempt(
                request_id=request_id,
                ticket_id=self._ticket_id,
                trace_id=self._trace_id,
                agent_id=agent_id,
                tool_name=tool_name,
                args_summary=redact_mapping(validated.model_dump(mode="json")),
                result_summary=None,
                outcome=outcome,
                latency_ms=latency_ms,
                retry_count=retry_count,
            )
        )
        return ToolResult(
            request_id=request_id,
            operation_id=None,
            tool_name=cast(ToolName, tool_name),
            outcome=outcome,
            data=None,
            error_code=error_code,
            retry_count=retry_count,
            latency_ms=latency_ms,
        )

    async def _dispatch(self, tool_name: str, args: BaseModel) -> BaseModel:
        adapters = self._adapters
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
        operation_repo: OperationRepository | None = None,
        registry: Mapping[str, ToolSpec] = TOOL_REGISTRY,
        encryptor: ResultEncryptor | None = None,
    ) -> None:
        self._adapters = adapters
        self._audit = audit
        self._ticket_id = ticket_id
        self._trace_id = trace_id
        self._operation_repo = operation_repo
        self._registry = registry
        self._encryptor = encryptor or ResultEncryptor()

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

        spec = self._registry.get(tool_name)
        if spec is None:
            return await self._refuse(
                request_id,
                agent_id,
                tool_name,
                operation_id,
                raw_args,
                ERROR_UNKNOWN_TOOL,
                started,
            )

        if tool_name not in AGENT_TOOL_WHITELIST.get(agent_id, ()):
            return await self._refuse(
                request_id,
                agent_id,
                tool_name,
                operation_id,
                raw_args,
                ERROR_NOT_PERMITTED,
                started,
            )

        if spec.side_effects != "write":
            return await self._refuse(
                request_id,
                agent_id,
                tool_name,
                operation_id,
                raw_args,
                ERROR_NOT_PERMITTED,
                started,
            )

        if tool_name not in TOOL_MODEL_PAIRS:
            return await self._refuse(
                request_id,
                agent_id,
                tool_name,
                operation_id,
                raw_args,
                ERROR_UNKNOWN_TOOL,
                started,
            )

        input_model, result_model = TOOL_MODEL_PAIRS[tool_name]
        if isinstance(raw_args, BaseModel):
            validated = raw_args
        else:
            try:
                validated = input_model.model_validate(dict(raw_args or {}))
            except ValidationError:
                return await self._refuse(
                    request_id,
                    agent_id,
                    tool_name,
                    operation_id,
                    raw_args,
                    ERROR_INVALID_ARGUMENTS,
                    started,
                )

        computed_args_hash = compute_args_hash(validated)
        if args_hash and args_hash != computed_args_hash:
            return await self._refuse(
                request_id,
                agent_id,
                tool_name,
                operation_id,
                validated,
                ERROR_APPROVAL_MISMATCH,
                started,
            )
        args_hash = computed_args_hash
        idempotency_key = derive_idempotency_key(tool_name, operation_id or "", args_hash)

        # Policy & Approval check
        decision = assess_risk(operation, actor=actor, resource=resource)
        if not decision.allowed:
            return await self._refuse(
                request_id,
                agent_id,
                tool_name,
                operation_id,
                validated,
                ERROR_POLICY_DENIED,
                started,
            )

        if decision.require_human:
            if approval is None:
                return await self._refuse(
                    request_id,
                    agent_id,
                    tool_name,
                    operation_id,
                    validated,
                    ERROR_APPROVAL_REQUIRED,
                    started,
                )
            if approval.status != ApprovalStatus.APPROVED:
                return await self._refuse(
                    request_id,
                    agent_id,
                    tool_name,
                    operation_id,
                    validated,
                    ERROR_APPROVAL_REQUIRED,
                    started,
                )
            if approval.expires_at < datetime.now(UTC):
                return await self._refuse(
                    request_id,
                    agent_id,
                    tool_name,
                    operation_id,
                    validated,
                    ERROR_APPROVAL_REQUIRED,
                    started,
                )
            try:
                validate_approval_binding(
                    approved_operation_id=approval.operation_id,
                    approved_args_hash=approval.args_hash,
                    pending_operation_id=operation_id or "",
                    pending_args_hash=args_hash,
                )
            except ValueError:
                return await self._refuse(
                    request_id,
                    agent_id,
                    tool_name,
                    operation_id,
                    validated,
                    ERROR_APPROVAL_MISMATCH,
                    started,
                )

        # Ledger check
        if self._operation_repo is not None:
            existing = await self._operation_repo.get_by_idempotency_key(idempotency_key)
            if existing is not None:
                existing_status = getattr(existing, "status", None)
                if existing_status == "succeeded":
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
                        await self._operation_repo.record_success(
                            idempotency_key,
                            encrypted_result=None,
                            result_summary=evidence,
                        )
                        existing = await self._operation_repo.get_by_idempotency_key(
                            idempotency_key
                        )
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

                acquired = await self._operation_repo.acquire_lease(
                    idempotency_key, lease_holder=request_id
                )
                if not acquired:
                    return await self._refuse(
                        request_id,
                        agent_id,
                        tool_name,
                        operation_id,
                        validated,
                        ERROR_CONCURRENT_EXECUTION,
                        started,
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
                        await self._operation_repo.record_success(
                            idempotency_key,
                            encrypted_result=None,
                            result_summary=evidence,
                        )
                        existing = await self._operation_repo.get_by_idempotency_key(
                            idempotency_key
                        )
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
                    if existing is not None and getattr(existing, "status", None) == "succeeded":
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
                    acquired = await self._operation_repo.acquire_lease(
                        idempotency_key, lease_holder=request_id
                    )
                    if not acquired:
                        return await self._refuse(
                            request_id,
                            agent_id,
                            tool_name,
                            operation_id,
                            validated,
                            ERROR_CONCURRENT_EXECUTION,
                            started,
                        )

        pre_state = await self._snapshot_pre_write_state(validated)

        # Execution
        produced: BaseModel | None = None
        last_retry_count = 0
        for attempt_idx in range(MAX_TOOL_ATTEMPTS):
            last_retry_count = attempt_idx
            attempt_started = perf_counter()
            try:
                async with asyncio.timeout(spec.timeout_s):
                    produced = await self._dispatch(tool_name, validated)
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
                        args_summary=redact_mapping(validated.model_dump(mode="python")),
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
                            idempotency_key,
                            encrypted_result=None,
                            result_summary=evidence,
                        )
                    latency_ms = _elapsed_ms(started)
                    await self._audit.record(
                        ToolAttempt(
                            request_id=request_id,
                            ticket_id=self._ticket_id,
                            trace_id=self._trace_id,
                            operation_id=operation_id,
                            agent_id=agent_id,
                            tool_name=tool_name,
                            args_summary=redact_mapping(validated.model_dump(mode="python")),
                            result_summary=evidence,
                            outcome=ToolOutcome.SUCCEEDED,
                            latency_ms=latency_ms,
                            retry_count=attempt_idx,
                        )
                    )
                    return ToolResult(
                        request_id=request_id,
                        operation_id=operation_id,
                        tool_name=tool_name,
                        outcome=ToolOutcome.SUCCEEDED,
                        data=None,
                        error_code=None,
                        retry_count=attempt_idx,
                        latency_ms=latency_ms,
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
                        tool_name=tool_name,
                        outcome=ToolOutcome.TIMED_OUT,
                        data=None,
                        error_code=ERROR_TIMEOUT,
                        retry_count=attempt_idx,
                        latency_ms=_elapsed_ms(started),
                    )
                continue
            except Exception as exc:
                if self._operation_repo is not None:
                    await self._operation_repo.record_failure(
                        idempotency_key,
                        status="failed_final",
                        result_summary={"error": str(exc)[:200]},
                    )
                return await self._reject(
                    request_id,
                    agent_id,
                    tool_name,
                    operation_id,
                    validated,
                    ToolOutcome.FAILED_FINAL,
                    ERROR_EXECUTION,
                    started,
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
            return await self._reject(
                request_id,
                agent_id,
                tool_name,
                operation_id,
                validated,
                ToolOutcome.FAILED_FINAL,
                ERROR_INVALID_RESULT,
                started,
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

        latency_ms = _elapsed_ms(started)
        await self._audit.record(
            ToolAttempt(
                request_id=request_id,
                ticket_id=self._ticket_id,
                trace_id=self._trace_id,
                operation_id=operation_id,
                agent_id=agent_id,
                tool_name=tool_name,
                args_summary=redact_mapping(validated.model_dump(mode="python")),
                result_summary=result_summary,
                outcome=ToolOutcome.SUCCEEDED,
                latency_ms=latency_ms,
                retry_count=last_retry_count,
            )
        )
        return ToolResult(
            request_id=request_id,
            operation_id=operation_id,
            tool_name=tool_name,
            outcome=ToolOutcome.SUCCEEDED,
            data=cast(ToolResultUnion, data),
            error_code=None,
            retry_count=last_retry_count,
            latency_ms=latency_ms,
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
                decrypted = self._encryptor.decrypt(enc)
                cached_data = cast(
                    ToolResultUnion,
                    result_model.model_validate(json.loads(decrypted)),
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
        latency_ms = _elapsed_ms(started)
        res_summary = getattr(existing, "result_summary", None) or (
            redact_mapping(cached_data.model_dump(mode="python")) if cached_data else {}
        )
        await self._audit.record(
            ToolAttempt(
                request_id=request_id,
                ticket_id=self._ticket_id,
                trace_id=self._trace_id,
                operation_id=operation_id,
                agent_id=agent_id,
                tool_name=tool_name,
                args_summary=redact_mapping(validated.model_dump(mode="python")),
                result_summary=res_summary,
                outcome=ToolOutcome.CACHE_HIT,
                latency_ms=latency_ms,
            )
        )
        return ToolResult(
            request_id=request_id,
            operation_id=operation_id,
            tool_name=cast(ToolName, tool_name),
            outcome=ToolOutcome.CACHE_HIT,
            data=cached_data,
            error_code=None,
            retry_count=0,
            latency_ms=latency_ms,
        )

    async def _refuse(
        self,
        request_id: str,
        agent_id: str,
        tool_name: str,
        operation_id: str | None,
        raw_args: Mapping[str, object] | BaseModel | None,
        error_code: str,
        started: float,
    ) -> ToolResult:
        latency_ms = _elapsed_ms(started)
        if isinstance(raw_args, BaseModel):
            args_dict: dict[str, object] = raw_args.model_dump(mode="python")
        elif isinstance(raw_args, Mapping):
            args_dict = dict(raw_args)
        else:
            args_dict = {}
        await self._audit.record(
            ToolAttempt(
                request_id=request_id,
                ticket_id=self._ticket_id,
                trace_id=self._trace_id,
                operation_id=operation_id,
                agent_id=agent_id,
                tool_name=tool_name,
                args_summary=redact_mapping(args_dict),
                result_summary=None,
                outcome=ToolOutcome.REJECTED,
                latency_ms=latency_ms,
            )
        )
        return ToolResult(
            request_id=request_id,
            operation_id=operation_id,
            tool_name=cast(ToolName, tool_name),
            outcome=ToolOutcome.REJECTED,
            data=None,
            error_code=error_code,
            retry_count=0,
            latency_ms=latency_ms,
        )

    async def _reject(
        self,
        request_id: str,
        agent_id: str,
        tool_name: str,
        operation_id: str | None,
        validated: BaseModel,
        outcome: ToolOutcome,
        error_code: str,
        started: float,
        retry_count: int = 0,
    ) -> ToolResult:
        latency_ms = _elapsed_ms(started)
        await self._audit.record(
            ToolAttempt(
                request_id=request_id,
                ticket_id=self._ticket_id,
                trace_id=self._trace_id,
                operation_id=operation_id,
                agent_id=agent_id,
                tool_name=tool_name,
                args_summary=redact_mapping(validated.model_dump(mode="python")),
                result_summary=None,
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
            data=None,
            error_code=error_code,
            retry_count=retry_count,
            latency_ms=latency_ms,
        )

    async def _snapshot_pre_write_state(
        self,
        validated: BaseModel,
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
        return None

    async def _verify_write_evidence(
        self,
        *,
        tool_name: str,
        validated: BaseModel,
        operation_id: str | None,
        pre_state: dict[str, object] | None,
    ) -> tuple[str, dict[str, object]]:
        """Independently verify whether a timed-out or stale write actually committed.

        Returns ("written" | "not_written" | "unknown", redacted_evidence_summary).
        """
        if isinstance(validated, ResetPasswordArgs):
            try:
                user = await self._adapters.user.query_user(
                    QueryUserArgs(user_id=validated.user_id)
                )
            except Exception:
                return (
                    "unknown",
                    {
                        "tool_name": tool_name,
                        "operation_id": operation_id,
                        "reconciliation_required": True,
                        "error": ERROR_OUTCOME_UNKNOWN,
                    },
                )
            if user.version > validated.account_version:
                return (
                    "written",
                    {
                        "verified_via": "query_user",
                        "user_id": user.user_id,
                        "credential_version": user.version,
                        "operation_id": operation_id,
                    },
                )
            return (
                "not_written",
                {
                    "verified_via": "query_user",
                    "user_id": user.user_id,
                    "credential_version": user.version,
                    "operation_id": operation_id,
                },
            )

        if isinstance(validated, ProcessRefundArgs):
            if pre_state is None:
                return (
                    "unknown",
                    {
                        "tool_name": tool_name,
                        "operation_id": operation_id,
                        "reconciliation_required": True,
                        "error": ERROR_OUTCOME_UNKNOWN,
                    },
                )
            try:
                order = await self._adapters.order.query_order(
                    QueryOrderArgs(order_id=validated.order_id)
                )
            except Exception:
                return (
                    "unknown",
                    {
                        "tool_name": tool_name,
                        "operation_id": operation_id,
                        "reconciliation_required": True,
                        "error": ERROR_OUTCOME_UNKNOWN,
                    },
                )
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
            return (
                "unknown",
                {
                    "tool_name": tool_name,
                    "operation_id": operation_id,
                    "reconciliation_required": True,
                    "error": ERROR_OUTCOME_UNKNOWN,
                },
            )

        return (
            "unknown",
            {
                "tool_name": tool_name,
                "operation_id": operation_id,
                "reconciliation_required": True,
                "error": ERROR_OUTCOME_UNKNOWN,
            },
        )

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
        latency_ms = _elapsed_ms(started)
        await self._audit.record(
            ToolAttempt(
                request_id=request_id,
                ticket_id=self._ticket_id,
                trace_id=self._trace_id,
                operation_id=operation_id,
                agent_id=agent_id,
                tool_name=tool_name,
                args_summary=redact_mapping(validated.model_dump(mode="python")),
                result_summary=summary,
                outcome=ToolOutcome.TIMED_OUT,
                latency_ms=latency_ms,
                retry_count=retry_count,
            )
        )
        return ToolResult(
            request_id=request_id,
            operation_id=operation_id,
            tool_name=cast(ToolName, tool_name),
            outcome=ToolOutcome.TIMED_OUT,
            data=None,
            error_code=ERROR_OUTCOME_UNKNOWN,
            retry_count=retry_count,
            latency_ms=latency_ms,
        )

    async def _dispatch(self, tool_name: str, args: BaseModel) -> BaseModel:
        adapters = self._adapters
        match args:
            case CreateTicketArgs():
                return await adapters.ticket.create_ticket(args)
            case RequestAccessArgs():
                return await adapters.access_request.request_access(args)
            case ResetPasswordArgs():
                return await adapters.credential.reset_password(args)
            case ProcessRefundArgs():
                return await adapters.refund.process_refund(args)
            case SearchKnowledgeArgs():
                return await adapters.knowledge.search(args)
            case QueryUserArgs():
                return await adapters.user.query_user(args)
            case QueryOrderArgs():
                return await adapters.order.query_order(args)
            case CheckServiceArgs():
                return await adapters.service.check_service(args)
        raise ValueError(f"no adapter mapping for {tool_name!r}")
