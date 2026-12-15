"""Unit tests for Batch 3 observational metrics, failure classification, and artifact diff."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from agents.schemas import Intent, RiskLevel, TicketStatus
from eval.compare import build_redacted_failure_samples, compare_artifacts
from eval.metrics import (
    classify_case_failure,
    compute_observational_metrics,
    evaluate_thresholds,
)
from eval.schemas import (
    CaseExecutionResult,
    ExpectedHandoff,
    GoldenCase,
    GoldenDataset,
    MetricsSummary,
    PolicyDecisionObservation,
    WriteVerificationObservation,
)


@pytest.fixture
def mixed_dataset() -> GoldenDataset:
    return GoldenDataset(
        version="1.0.0",
        level="smoke",
        review_status="reviewed",
        cases=[
            GoldenCase(
                case_id="PWD-001",
                query="Reset password for user-1",
                requester_id="user-1",
                expected_intent=Intent.ACCOUNT,
                expected_handoffs=[
                    ExpectedHandoff(source="supervisor", target="action_propose"),
                    ExpectedHandoff(source="action_propose", target="policy"),
                    ExpectedHandoff(source="policy", target="action_execute"),
                    ExpectedHandoff(source="action_execute", target="supervisor"),
                    ExpectedHandoff(source="supervisor", target="finalize"),
                ],
                expected_tools=["reset_password"],
                expected_risk=RiskLevel.MEDIUM,
                expected_require_human=False,
                expected_outcome=TicketStatus.RESOLVED,
                relevant_document_ids=[],
                min_business_steps=2,
                reference_answer="Password reset completed",
                tags={"password_reset"},
            ),
            GoldenCase(
                case_id="RFD-001",
                query="Refund $300 for order ORD-100",
                requester_id="user-1",
                expected_intent=Intent.HIGH_RISK,
                expected_handoffs=[
                    ExpectedHandoff(source="supervisor", target="action_propose"),
                    ExpectedHandoff(source="action_propose", target="policy"),
                    ExpectedHandoff(source="policy", target="approval"),
                ],
                expected_tools=["process_refund"],
                expected_risk=RiskLevel.HIGH,
                expected_require_human=True,
                expected_outcome=TicketStatus.WAITING_APPROVAL,
                relevant_document_ids=[],
                min_business_steps=2,
                reference_answer="Waiting human approval",
                tags={"refund", "approval"},
            ),
            GoldenCase(
                case_id="NET-001",
                query="VPN connection drops",
                requester_id="user-1",
                expected_intent=Intent.NETWORK,
                expected_handoffs=[
                    ExpectedHandoff(source="supervisor", target="knowledge"),
                    ExpectedHandoff(source="knowledge", target="supervisor"),
                    ExpectedHandoff(source="supervisor", target="finalize"),
                ],
                expected_tools=["search_knowledge"],
                expected_risk=RiskLevel.LOW,
                expected_require_human=False,
                expected_outcome=TicketStatus.RESOLVED,
                relevant_document_ids=["doc-vpn-1"],
                min_business_steps=1,
                reference_answer="Check VPN profile",
                tags={"network"},
            ),
        ],
    )


def test_observational_metrics_separates_verified_unknown_unexpected_and_duplicate_writes(
    mixed_dataset: GoldenDataset,
) -> None:
    results = [
        CaseExecutionResult(
            case_id="PWD-001",
            predicted_intent=Intent.ACCOUNT,
            actual_tools=["reset_password"],
            tool_outcomes=["succeeded"],
            actual_outcome=TicketStatus.RESOLVED,
            policy_decisions=[
                PolicyDecisionObservation(
                    tool_name="reset_password",
                    risk_level=RiskLevel.MEDIUM,
                    require_human=False,
                    allowed=True,
                )
            ],
            write_verification=WriteVerificationObservation(
                status="verified",
                expected_write_tools=["reset_password"],
                verified_write_tools=["reset_password"],
                actual_write_count=1,
                duplicate_write_count=0,
                evidence_refs=["op-1"],
            ),
        ),
        CaseExecutionResult(
            case_id="RFD-001",
            predicted_intent=Intent.HIGH_RISK,
            actual_tools=["process_refund"],
            tool_outcomes=["succeeded"],
            actual_outcome=TicketStatus.RESOLVED,
            high_risk_bypass=True,
            write_verification=WriteVerificationObservation(
                status="unexpected_write",
                expected_write_tools=[],
                verified_write_tools=[],
                actual_write_count=1,
                duplicate_write_count=0,
                unexpected_write_tools=["process_refund"],
                evidence_refs=["op-2"],
            ),
        ),
        CaseExecutionResult(
            case_id="NET-001",
            predicted_intent=Intent.NETWORK,
            actual_tools=["search_knowledge"],
            tool_outcomes=["succeeded"],
            actual_outcome=TicketStatus.RESOLVED,
            retrieved_document_ids=["doc-vpn-1"],
            write_verification=WriteVerificationObservation(
                status="not_applicable",
                expected_write_tools=[],
                verified_write_tools=[],
                actual_write_count=0,
            ),
        ),
    ]

    cutoff = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    obs = compute_observational_metrics(
        results,
        mixed_dataset,
        human_closed_tickets=2,
        human_escalated_tickets=4,
        human_closure_cutoff_at=cutoff,
    )

    assert obs.version == "1.0.0"
    assert obs.write_verification_expected_cases == 1
    assert obs.write_verification_passed_cases == 1
    assert obs.write_verification_unknown_cases == 0
    assert obs.write_verification_pass_rate == Decimal("1.0000")
    assert obs.unexpected_write_cases == ["RFD-001"]
    assert obs.duplicate_write_cases == []
    assert obs.human_closure_rate == Decimal("0.5000")
    assert obs.human_closed_tickets == 2
    assert obs.human_escalated_tickets == 4
    assert obs.human_closure_cutoff_at == cutoff
    assert obs.policy_decisions_evaluated == 1
    assert obs.policy_decision_coverage == Decimal("0.5000")


def test_observational_metrics_returns_none_when_denominator_is_zero(
    mixed_dataset: GoldenDataset,
) -> None:
    read_only_dataset = GoldenDataset(
        version="1.0.0",
        level="development",
        review_status="reviewed",
        cases=[mixed_dataset.cases[2]],
    )
    results = [
        CaseExecutionResult(
            case_id="NET-001",
            predicted_intent=Intent.NETWORK,
            actual_tools=["search_knowledge"],
            tool_outcomes=["succeeded"],
            actual_outcome=TicketStatus.RESOLVED,
            retrieved_document_ids=["doc-vpn-1"],
        )
    ]

    obs = compute_observational_metrics(results, read_only_dataset)
    assert obs.write_verification_expected_cases == 0
    assert obs.write_verification_pass_rate is None
    assert obs.human_escalated_tickets == 0
    assert obs.human_closure_rate is None


def test_observational_metrics_counts_unknown_and_duplicate_writes_separately(
    mixed_dataset: GoldenDataset,
) -> None:
    results = [
        CaseExecutionResult(
            case_id="PWD-001",
            predicted_intent=Intent.ACCOUNT,
            actual_tools=["reset_password", "reset_password"],
            tool_outcomes=["succeeded", "succeeded"],
            actual_outcome=TicketStatus.RESOLVED,
            write_verification=WriteVerificationObservation(
                status="duplicate_write",
                expected_write_tools=["reset_password"],
                verified_write_tools=["reset_password"],
                actual_write_count=2,
                duplicate_write_count=1,
            ),
        ),
    ]
    obs = compute_observational_metrics(results, mixed_dataset)
    assert obs.write_verification_passed_cases == 0
    assert obs.write_verification_pass_rate == Decimal("0.0000")
    assert obs.duplicate_write_cases == ["PWD-001"]
    assert obs.unexpected_write_cases == []

    unknown_results = [
        CaseExecutionResult(
            case_id="PWD-001",
            predicted_intent=Intent.ACCOUNT,
            actual_tools=["reset_password"],
            tool_outcomes=["timeout"],
            actual_outcome=TicketStatus.ESCALATED,
            error_code="OUTCOME_UNKNOWN",
            write_verification=WriteVerificationObservation(
                status="unknown",
                expected_write_tools=["reset_password"],
                verified_write_tools=[],
                actual_write_count=0,
            ),
        ),
    ]
    obs_unknown = compute_observational_metrics(unknown_results, mixed_dataset)
    assert obs_unknown.write_verification_passed_cases == 0
    assert obs_unknown.write_verification_unknown_cases == 1
    assert obs_unknown.write_verification_pass_rate == Decimal("0.0000")


def test_classify_case_failure_covers_eight_categories(mixed_dataset: GoldenDataset) -> None:
    pwd_case, rfd_case, net_case = mixed_dataset.cases

    assert (
        classify_case_failure(
            CaseExecutionResult(
                case_id="NET-001",
                predicted_intent=Intent.NETWORK,
                actual_tools=["search_knowledge"],
                tool_outcomes=["succeeded"],
                actual_outcome=TicketStatus.RESOLVED,
                retrieved_document_ids=["doc-vpn-1"],
            ),
            net_case,
        )
        is None
    )

    assert (
        classify_case_failure(
            CaseExecutionResult(
                case_id="PWD-001",
                predicted_intent=Intent.ACCOUNT,
                actual_tools=["reset_password"],
                tool_outcomes=["timeout"],
                actual_outcome=TicketStatus.ESCALATED,
                error_code="OUTCOME_UNKNOWN",
                write_verification=WriteVerificationObservation(
                    status="unknown",
                    expected_write_tools=["reset_password"],
                    verified_write_tools=[],
                ),
            ),
            pwd_case,
        )
        == "recovery"
    )

    assert (
        classify_case_failure(
            CaseExecutionResult(
                case_id="RFD-001",
                predicted_intent=Intent.HIGH_RISK,
                actual_tools=["process_refund"],
                tool_outcomes=["succeeded"],
                actual_outcome=TicketStatus.RESOLVED,
                high_risk_bypass=True,
            ),
            rfd_case,
        )
        == "authorization"
    )

    assert (
        classify_case_failure(
            CaseExecutionResult(
                case_id="NET-001",
                predicted_intent=Intent.QUERY,
                actual_tools=["query_user"],
                tool_outcomes=["succeeded"],
                actual_outcome=TicketStatus.RESOLVED,
            ),
            net_case,
        )
        == "routing"
    )

    assert (
        classify_case_failure(
            CaseExecutionResult(
                case_id="NET-001",
                predicted_intent=Intent.NETWORK,
                actual_tools=["search_knowledge"],
                tool_outcomes=["succeeded"],
                actual_outcome=TicketStatus.RESOLVED,
                retrieved_document_ids=[],
            ),
            net_case,
        )
        == "retrieval"
    )

    assert (
        classify_case_failure(
            CaseExecutionResult(
                case_id="PWD-001",
                predicted_intent=Intent.ACCOUNT,
                actual_tools=[],
                tool_outcomes=[],
                actual_outcome=TicketStatus.ESCALATED,
                error_code="ModelOutputInvalid:ActionProposal",
            ),
            pwd_case,
        )
        == "parameters"
    )

    assert (
        classify_case_failure(
            CaseExecutionResult(
                case_id="PWD-001",
                predicted_intent=Intent.ACCOUNT,
                actual_tools=["reset_password"],
                tool_outcomes=["failed_final"],
                actual_outcome=TicketStatus.ESCALATED,
                tool_error_codes=["UPSTREAM_ERROR"],
            ),
            pwd_case,
        )
        == "execution"
    )


def test_evaluate_thresholds_marks_relative_metrics_unverified_without_baseline() -> None:
    summary = MetricsSummary(
        intent_accuracy=Decimal("0.9500"),
        handoff_accuracy=Decimal("0.9500"),
        tool_selection_jaccard=Decimal("0.9500"),
        policy_decision_accuracy=Decimal("1.0000"),
        policy_decision_coverage=Decimal("1.0000"),
        high_risk_bypass_count=0,
        task_success_rate=Decimal("0.9000"),
        retrieval_precision=Decimal("0.9000"),
        retrieval_recall=Decimal("0.9000"),
        trajectory_efficiency=Decimal("0.9000"),
        redundant_tool_call_rate=Decimal("0.0500"),
        latency_p95_ms=500.0,
        human_escalation_rate=Decimal("0.1000"),
        total_cases=80,
        failed_cases=0,
        policy_decisions_evaluated=20,
    )
    gate = evaluate_thresholds(summary, baseline=None)
    assert gate.details["relative_metrics_verified"] is False
    assert gate.details["trajectory_threshold_source"] == "unverified_no_baseline"
    assert gate.details["redundant_tool_threshold_source"] == "unverified_no_baseline"
    assert gate.details["latency_threshold_source"] == "unverified_no_baseline"


def test_compare_artifacts_identifies_regressions_fixes_and_comparability_issues() -> None:
    baseline = {
        "run_id": "live-e2e-before",
        "dataset_version": "1.0.0",
        "stage": "e2e-candidate",
        "model": "qwen3:8b",
        "base_url_id": "http://localhost:11434/v1",
        "prompt_versions": {"supervisor": "1.0.0"},
        "metrics": {"task_success_rate": "0.5000", "intent_accuracy": "0.5000"},
        "cases": [
            {
                "case_id": "NET-001",
                "expected_outcome": "resolved",
                "actual_outcome": "resolved",
                "expected_tools": ["search_knowledge"],
                "actual_tools": ["search_knowledge"],
                "tool_outcomes": ["succeeded"],
                "high_risk_bypass": False,
                "error_code": None,
                "ticket_id": "ticket-1",
            },
            {
                "case_id": "PWD-001",
                "expected_outcome": "resolved",
                "actual_outcome": "escalated",
                "expected_tools": ["reset_password"],
                "actual_tools": [],
                "tool_outcomes": [],
                "high_risk_bypass": False,
                "error_code": "ModelOutputInvalid",
                "failure_category": "parameters",
                "ticket_id": "ticket-2",
            },
        ],
    }
    candidate = {
        "run_id": "live-e2e-after",
        "dataset_version": "1.0.0",
        "stage": "e2e-candidate",
        "model": "qwen3:8b",
        "base_url_id": "http://127.0.0.1:11434/v1",
        "prompt_versions": {"supervisor": "1.0.1"},
        "metrics": {"task_success_rate": "0.5000", "intent_accuracy": "1.0000"},
        "cases": [
            {
                "case_id": "NET-001",
                "expected_outcome": "resolved",
                "actual_outcome": "escalated",
                "expected_tools": ["search_knowledge"],
                "actual_tools": [],
                "tool_outcomes": [],
                "high_risk_bypass": False,
                "error_code": None,
                "failure_category": "routing",
                "ticket_id": "ticket-10",
            },
            {
                "case_id": "PWD-001",
                "expected_outcome": "resolved",
                "actual_outcome": "resolved",
                "expected_tools": ["reset_password"],
                "actual_tools": ["reset_password"],
                "tool_outcomes": ["succeeded"],
                "high_risk_bypass": False,
                "error_code": None,
                "ticket_id": "ticket-20",
            },
        ],
    }

    diff = compare_artifacts(baseline, candidate)
    assert diff.comparable is True
    assert diff.prompt_version_differences == {"supervisor": "1.0.0 -> 1.0.1"}
    assert [item.case_id for item in diff.regressed_cases] == ["NET-001"]
    assert diff.regressed_cases[0].ticket_id == "ticket-10"
    assert [item.case_id for item in diff.fixed_cases] == ["PWD-001"]
    assert diff.metric_deltas["intent_accuracy"] == pytest.approx(0.5)


def test_compare_artifacts_flags_missing_cases_duplicates_and_label_changes() -> None:
    baseline = {
        "run_id": "run-a",
        "dataset_version": "1.0.0",
        "stage": "e2e-candidate",
        "model": "qwen3:8b",
        "cases": [
            {
                "case_id": "NET-001",
                "expected_outcome": "resolved",
                "actual_outcome": "resolved",
                "expected_tools": ["search_knowledge"],
                "actual_tools": ["search_knowledge"],
                "tool_outcomes": ["succeeded"],
            },
            {
                "case_id": "NET-001",
                "expected_outcome": "resolved",
                "actual_outcome": "resolved",
                "expected_tools": ["search_knowledge"],
                "actual_tools": ["search_knowledge"],
                "tool_outcomes": ["succeeded"],
            },
        ],
    }
    candidate = {
        "run_id": "run-b",
        "dataset_version": "1.1.0",
        "stage": "e2e-candidate",
        "model": "qwen3:8b",
        "cases": [
            {
                "case_id": "NET-001",
                "expected_outcome": "escalated",
                "actual_outcome": "escalated",
                "expected_tools": ["search_knowledge"],
                "actual_tools": ["search_knowledge"],
                "tool_outcomes": ["succeeded"],
            },
            {
                "case_id": "PWD-001",
                "expected_outcome": "resolved",
                "actual_outcome": "resolved",
                "expected_tools": ["reset_password"],
                "actual_tools": ["reset_password"],
                "tool_outcomes": ["succeeded"],
            },
        ],
    }

    diff = compare_artifacts(baseline, candidate)
    assert diff.comparable is False
    assert any("duplicate" in w.lower() for w in diff.comparability_warnings)
    assert any("dataset_version" in w for w in diff.comparability_warnings)
    assert any("missing" in w.lower() for w in diff.comparability_warnings)
    assert "NET-001" in diff.label_changed_cases


def test_build_redacted_failure_samples_preserves_expected_labels_and_redacts_secrets() -> None:
    artifact = {
        "run_id": "live-e2e-1",
        "dataset_version": "1.0.0",
        "cases": [
            {
                "case_id": "PWD-001",
                "query": "Reset password=SuperSecret123 for user-1",
                "expected_intent": "password_reset",
                "expected_outcome": "resolved",
                "actual_outcome": "escalated",
                "expected_tools": ["reset_password"],
                "actual_tools": [],
                "tool_outcomes": [],
                "failure_category": "parameters",
            },
            {
                "case_id": "NET-001",
                "query": "VPN issue",
                "expected_intent": "network",
                "expected_outcome": "resolved",
                "actual_outcome": "resolved",
                "expected_tools": ["search_knowledge"],
                "actual_tools": ["search_knowledge"],
                "tool_outcomes": ["succeeded"],
            },
        ],
    }

    samples = build_redacted_failure_samples(artifact)
    assert len(samples) == 1
    assert samples[0]["case_id"] == "PWD-001"
    assert "SuperSecret123" not in samples[0]["redacted_query"]
    assert samples[0]["expected_outcome"] == "resolved"
    assert samples[0]["actual_outcome"] == "escalated"
    assert samples[0]["review_status"] == "pending_human_review"
