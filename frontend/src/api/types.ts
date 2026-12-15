/**
 * Frontend API types derived directly from OpenAPI generated types.
 * Strict constraint: do not redeclare fields; only alias generated schemas.
 */

import type { components } from '../types/api'

export type LoginRequest = components['schemas']['LoginRequest']
export type TokenResponse = components['schemas']['TokenResponse']
export type ActorResponse = components['schemas']['ActorResponse']
export type TicketCreateRequest = components['schemas']['TicketCreateRequest']
export type TicketAcceptedResponse = components['schemas']['TicketAcceptedResponse']
export type TicketSummaryResponse = components['schemas']['TicketSummaryResponse']
export type TicketDetailResponse = components['schemas']['TicketDetailResponse']
export type KnowledgeRefResponse = components['schemas']['KnowledgeRefResponse']
export type TicketStatus = components['schemas']['TicketStatus']
export type TraceEventResponse = components['schemas']['TraceEventResponse']
export type ErrorEnvelope = components['schemas']['ErrorEnvelope']
export type ErrorDetail = components['schemas']['ErrorDetail']
export type Intent = components['schemas']['Intent']
export type RiskLevel = components['schemas']['RiskLevel']
export type ApprovalDecisionRequest = components['schemas']['ApprovalDecisionRequest']
export type ApprovalDecisionResponse = components['schemas']['ApprovalDecisionResponse']
export type ApprovalDetailResponse = components['schemas']['ApprovalDetailResponse']
export type ApprovalStatus = components['schemas']['ApprovalStatus']
export type ApprovalSummaryResponse = components['schemas']['ApprovalSummaryResponse']
export type RedactedArgument = components['schemas']['RedactedArgument']
export type EvalMetricResponse = components['schemas']['EvalMetricResponse']
export type EvalObservationalMetricsResponse =
  components['schemas']['EvalObservationalMetricsResponse']
export type EvalCaseSummaryResponse = components['schemas']['EvalCaseSummaryResponse']
export type EvalRunSummaryResponse = components['schemas']['EvalRunSummaryResponse']
export type EvalRunDetailResponse = components['schemas']['EvalRunDetailResponse']
export type EvalCaseRegressionItemResponse =
  components['schemas']['EvalCaseRegressionItemResponse']
export type EvalCompareResponse = components['schemas']['EvalCompareResponse']
export type HandoffCardResponse = components['schemas']['HandoffCardResponse']
export type HandoffEventResponse = components['schemas']['HandoffEventResponse']
export type HandoffEvidenceRef = components['schemas']['HandoffEvidenceRef']
export type HandoffQueueItemResponse = components['schemas']['HandoffQueueItemResponse']
export type HandoffClaimRequest = components['schemas']['HandoffClaimRequest']
export type HandoffMessageRequest = components['schemas']['HandoffMessageRequest']
export type HandoffResolveRequest = components['schemas']['HandoffResolveRequest']
export type HandoffConfirmRequest = components['schemas']['HandoffConfirmRequest']

