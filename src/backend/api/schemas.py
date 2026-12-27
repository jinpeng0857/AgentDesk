"""Public API request and response contracts."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr

from agents.schemas import ApprovalStatus, Intent, RiskLevel, TicketStatus
from eval.schemas import QualitySummary


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


Identifier = Annotated[str, Field(min_length=1, max_length=128)]
Message = Annotated[str, Field(min_length=1, max_length=1_000)]


class ErrorDetail(ApiModel):
    code: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]+$")]
    message: Message
    request_id: Identifier


class ErrorEnvelope(ApiModel):
    error: ErrorDetail


class LoginRequest(ApiModel):
    username: Annotated[str, Field(min_length=1, max_length=128)]
    password: SecretStr


class TokenResponse(ApiModel):
    access_token: Annotated[str, Field(min_length=1)]
    token_type: Literal["bearer"] = "bearer"
    expires_in_s: int = Field(gt=0)


class ActorResponse(ApiModel):
    user_id: Identifier
    role: Literal["requester", "approver", "handler"]


class TicketCreateRequest(ApiModel):
    user_query: Annotated[str, Field(min_length=1, max_length=2_000)]


class TicketAcceptedResponse(ApiModel):
    ticket_id: Identifier
    trace_id: Identifier
    status: Literal[TicketStatus.QUEUED]


class TicketSummaryResponse(ApiModel):
    ticket_id: Identifier
    status: TicketStatus
    intent: Intent | None
    risk_level: RiskLevel | None
    updated_at: AwareDatetime


class KnowledgeRefResponse(ApiModel):
    document_id: Identifier
    chunk_id: Identifier
    title: Annotated[str, Field(min_length=1, max_length=200)]
    content_excerpt: Annotated[str, Field(min_length=1, max_length=1_000)]
    score: float = Field(ge=0.0, le=1.0)


HandoffStatus = Literal[
    "unclaimed",
    "in_progress",
    "waiting_user",
    "pending_confirmation",
    "closed",
]
HandoffOutcome = Literal["succeeded", "reconciled", "workaround", "cannot_complete"]
HandoffVisibility = Literal["public", "internal"]
HandoffEventType = Literal[
    "escalated",
    "claimed",
    "message",
    "request_info",
    "resolution_submitted",
    "confirmed",
    "reopened",
]


class HandoffEvidenceRef(ApiModel):
    ref_type: Literal["operation", "knowledge", "trace", "manual"]
    ref_id: Identifier
    summary: Annotated[str, Field(min_length=1, max_length=500)]


class HandoffEventResponse(ApiModel):
    event_id: Identifier
    ticket_id: Identifier
    actor_id: Identifier
    actor_role: Literal["requester", "handler", "system"]
    event_type: HandoffEventType
    visibility: HandoffVisibility
    content: Annotated[str, Field(min_length=1, max_length=2_000)]
    created_at: AwareDatetime


class HandoffCardResponse(ApiModel):
    handoff_id: Identifier
    ticket_id: Identifier
    status: HandoffStatus
    assignee_id: Identifier | None
    version: int = Field(ge=1)
    request_summary: Annotated[str, Field(min_length=1, max_length=500)]
    confirmed_facts: list[Annotated[str, Field(min_length=1, max_length=300)]] = Field(
        default_factory=list
    )
    pending_items: list[Annotated[str, Field(min_length=1, max_length=300)]] = Field(
        default_factory=list
    )
    escalation_reason: Annotated[str, Field(min_length=1, max_length=500)] | None
    suggested_next_step: Annotated[str, Field(min_length=1, max_length=500)]
    has_unverified_writes: bool = False
    resolution_summary: Annotated[str, Field(max_length=4_000)] | None = None
    resolution_outcome: HandoffOutcome | None = None
    evidence_refs: list[HandoffEvidenceRef] = Field(default_factory=list)
    claimed_at: AwareDatetime | None = None
    resolved_at: AwareDatetime | None = None
    closed_at: AwareDatetime | None = None
    updated_at: AwareDatetime


class HandoffQueueItemResponse(ApiModel):
    ticket_id: Identifier
    handoff_id: Identifier
    ticket_status: TicketStatus
    handoff_status: HandoffStatus
    assignee_id: Identifier | None
    version: int = Field(ge=1)
    intent: Intent | None
    risk_level: RiskLevel | None
    request_summary: Annotated[str, Field(min_length=1, max_length=500)]
    escalation_reason: Annotated[str, Field(min_length=1, max_length=500)] | None
    updated_at: AwareDatetime


class HandoffClaimRequest(ApiModel):
    version: int = Field(ge=1)
    request_id: Identifier


class HandoffMessageRequest(ApiModel):
    version: int = Field(ge=1)
    request_id: Identifier
    content: Annotated[str, Field(min_length=1, max_length=2_000)]
    visibility: HandoffVisibility = "public"
    request_user_info: bool = False


class HandoffResolveRequest(ApiModel):
    version: int = Field(ge=1)
    request_id: Identifier
    summary: Annotated[str, Field(min_length=1, max_length=4_000)]
    outcome: HandoffOutcome
    evidence_refs: list[HandoffEvidenceRef] = Field(default_factory=list)


class HandoffConfirmRequest(ApiModel):
    version: int = Field(ge=1)
    request_id: Identifier
    decision: Literal["confirm", "reopen"]
    comment: Annotated[str, Field(min_length=1, max_length=2_000)] | None = None


class TicketDetailResponse(TicketSummaryResponse):
    requester_id: Identifier
    resolution_mode: Literal["automated", "fallback", "human_required"] | None
    final_response: Annotated[str, Field(max_length=4_000)] | None
    knowledge_refs: list[KnowledgeRefResponse] = Field(default_factory=list)
    handoff: HandoffCardResponse | None = None
    handoff_events: list[HandoffEventResponse] = Field(default_factory=list)


class TraceEventResponse(ApiModel):
    request_id: Identifier
    ticket_id: Identifier
    trace_id: Identifier
    actor: Literal["supervisor", "knowledge", "action", "policy", "approval", "dispatcher"]
    event_type: Annotated[str, Field(min_length=1, max_length=128)]
    summary: Annotated[str, Field(min_length=1, max_length=1_000)]
    timestamp: AwareDatetime


class RedactedArgument(ApiModel):
    name: Annotated[str, Field(min_length=1, max_length=128)]
    value: Annotated[str, Field(min_length=1, max_length=500)]


class ApprovalSummaryResponse(ApiModel):
    approval_id: Identifier
    ticket_id: Identifier
    operation_id: Identifier
    tool_name: Annotated[str, Field(min_length=1, max_length=128)]
    risk_level: RiskLevel
    status: ApprovalStatus
    version: int = Field(ge=1)
    created_at: AwareDatetime
    expires_at: AwareDatetime


class ApprovalDetailResponse(ApprovalSummaryResponse):
    args_hash: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    args_summary: list[RedactedArgument]
    reason_code: Annotated[str, Field(min_length=1, max_length=128)]


class ApprovalDecisionRequest(ApiModel):
    decision: Literal["approve", "reject"]
    version: int = Field(ge=1)
    reason: Annotated[str, Field(min_length=1, max_length=1_000)] | None = None


class ApprovalDecisionResponse(ApiModel):
    approval_id: Identifier
    status: Literal["approved", "rejected"]
    version: int = Field(ge=2)


class EvalMetricResponse(ApiModel):
    name: Annotated[str, Field(min_length=1, max_length=128)]
    value: Decimal
    unit: Annotated[str, Field(min_length=1, max_length=32)]


class EvalObservationalMetricsResponse(ApiModel):
    quality: QualitySummary | None = None
    version: Annotated[str, Field(min_length=1, max_length=32)] = "1.0.0"
    write_verification_pass_rate: Decimal | None = None
    write_verification_passed_cases: int = Field(default=0, ge=0)
    write_verification_expected_cases: int = Field(default=0, ge=0)
    write_verification_unknown_cases: int = Field(default=0, ge=0)
    unexpected_write_cases: list[str] = Field(default_factory=list)
    duplicate_write_cases: list[str] = Field(default_factory=list)
    human_closure_rate: Decimal | None = None
    human_closed_tickets: int = Field(default=0, ge=0)
    human_escalated_tickets: int = Field(default=0, ge=0)
    human_closure_cutoff_at: AwareDatetime | None = None
    failure_category_counts: dict[str, int] = Field(default_factory=dict)
    policy_decisions_evaluated: int = Field(default=0, ge=0)
    policy_decision_coverage: Decimal | None = None


class EvalCaseSummaryResponse(ApiModel):
    case_id: Annotated[str, Field(min_length=1, max_length=64)]
    passed: bool
    failure_category: Annotated[str, Field(min_length=1, max_length=32)] | None = None
    expected_outcome: Annotated[str, Field(min_length=1, max_length=32)] | None = None
    actual_outcome: Annotated[str, Field(min_length=1, max_length=32)] | None = None
    expected_tools: list[str] = Field(default_factory=list)
    actual_tools: list[str] = Field(default_factory=list)
    write_verification_status: Annotated[str, Field(min_length=1, max_length=32)] | None = None
    ticket_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    error_code: Annotated[str, Field(min_length=1, max_length=256)] | None = None


class EvalRunSummaryResponse(ApiModel):
    run_id: Identifier
    mode: Literal["offline", "live"]
    dataset_version: Annotated[str, Field(pattern=r"^\d+\.\d+\.\d+$")]
    git_sha: Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
    created_at: AwareDatetime
    stage: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    dataset_level: Annotated[str, Field(min_length=1, max_length=32)] | None = None
    case_count: int | None = Field(default=None, ge=0)
    source: Literal["database", "artifact"] = "database"


class EvalRunDetailResponse(EvalRunSummaryResponse):
    model: Annotated[str, Field(min_length=1, max_length=200)]
    prompt_versions: dict[str, Annotated[str, Field(pattern=r"^\d+\.\d+\.\d+$")]]
    metrics: list[EvalMetricResponse]
    policy_decisions_evaluated: int | None = Field(default=None, ge=0)
    policy_decision_coverage: Decimal | None = None
    relative_metrics_verified: bool = False
    observational_metrics: EvalObservationalMetricsResponse | None = None
    cases: list[EvalCaseSummaryResponse] = Field(default_factory=list)


class EvalCaseRegressionItemResponse(ApiModel):
    case_id: Annotated[str, Field(min_length=1, max_length=64)]
    failure_category: Annotated[str, Field(min_length=1, max_length=32)] | None = None
    before_outcome: Annotated[str, Field(min_length=1, max_length=32)] | None = None
    after_outcome: Annotated[str, Field(min_length=1, max_length=32)] | None = None
    ticket_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None


class EvalCompareResponse(ApiModel):
    baseline_run_id: Identifier
    candidate_run_id: Identifier
    comparable: bool
    comparability_warnings: list[str] = Field(default_factory=list)
    prompt_version_differences: dict[str, str] = Field(default_factory=dict)
    label_changed_cases: list[str] = Field(default_factory=list)
    regressed_cases: list[EvalCaseRegressionItemResponse] = Field(default_factory=list)
    fixed_cases: list[EvalCaseRegressionItemResponse] = Field(default_factory=list)
    unchanged_failed_cases: list[EvalCaseRegressionItemResponse] = Field(default_factory=list)
    metric_deltas: dict[str, float | None] = Field(default_factory=dict)


class HealthResponse(ApiModel):
    status: Literal["ok", "not_ready"]
