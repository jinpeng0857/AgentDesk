"""Deterministic evaluation metrics engine and threshold gate."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from eval.schemas import (
    CaseExecutionResult,
    EvalCaseResult,
    FailureCategory,
    GoldenCase,
    GoldenDataset,
    MetricCheck,
    MetricsSummary,
    ObservationalMetrics,
    QualitySummary,
    ThresholdGateResult,
)

WRITE_TOOL_NAMES = frozenset(
    {"create_ticket", "request_access", "reset_password", "process_refund"}
)


def _round_dec(val: float | Decimal, places: int = 4) -> Decimal:
    d = Decimal(str(val)) if isinstance(val, float) else val
    return d.quantize(Decimal(10) ** -places, rounding=ROUND_HALF_UP)


def _case_map(dataset: GoldenDataset) -> dict[str, GoldenCase]:
    return {c.case_id: c for c in dataset.cases}


def compute_intent_accuracy(
    results: Sequence[CaseExecutionResult],
    dataset: GoldenDataset,
) -> Decimal:
    if not results:
        return Decimal("0.0000")
    cases = _case_map(dataset)
    matches = sum(
        1
        for r in results
        if r.case_id in cases
        and r.predicted_intent is not None
        and str(r.predicted_intent).lower() == str(cases[r.case_id].expected_intent.value).lower()
    )
    return _round_dec(matches / len(results))


def compute_handoff_accuracy(
    results: Sequence[CaseExecutionResult],
    dataset: GoldenDataset,
) -> Decimal:
    """Computes handoff alignment between actual and expected handoffs."""
    if not results:
        return Decimal("0.0000")
    cases = _case_map(dataset)
    total_path_length = 0
    total_matched = 0

    for r in results:
        if r.case_id not in cases:
            continue
        expected = [(h.source, h.target) for h in cases[r.case_id].expected_handoffs]
        actual = [(h.source, h.target) for h in r.actual_handoffs]
        # Ordered LCS counts missing, unexpected and out-of-order transitions.
        # Normalize by the longer path, with one slot for an empty/empty path.
        rows = len(expected) + 1
        columns = len(actual) + 1
        lcs = [[0] * columns for _ in range(rows)]
        for expected_index, expected_edge in enumerate(expected, start=1):
            for actual_index, actual_edge in enumerate(actual, start=1):
                if expected_edge == actual_edge:
                    lcs[expected_index][actual_index] = (
                        lcs[expected_index - 1][actual_index - 1] + 1
                    )
                else:
                    lcs[expected_index][actual_index] = max(
                        lcs[expected_index - 1][actual_index],
                        lcs[expected_index][actual_index - 1],
                    )
        total_path_length += max(1, len(expected), len(actual))
        total_matched += lcs[-1][-1]

    return (
        _round_dec(total_matched / total_path_length)
        if total_path_length > 0
        else Decimal("0.0000")
    )


def compute_tool_selection_jaccard(
    results: Sequence[CaseExecutionResult],
    dataset: GoldenDataset,
) -> Decimal:
    """Computes average Jaccard similarity between actual and expected tools."""
    if not results:
        return Decimal("0.0000")
    cases = _case_map(dataset)
    jaccards: list[float] = []

    for r in results:
        if r.case_id not in cases:
            continue
        exp = set(cases[r.case_id].expected_tools)
        act = set(r.actual_tools)
        if not exp and not act:
            jaccards.append(1.0)
            continue
        union = exp.union(act)
        intersection = exp.intersection(act)
        jaccards.append(len(intersection) / len(union) if union else 1.0)

    avg_jaccard = sum(jaccards) / len(jaccards) if jaccards else 0.0
    return _round_dec(avg_jaccard)


def compute_policy_decision_accuracy(
    results: Sequence[CaseExecutionResult],
    dataset: GoldenDataset,
) -> Decimal:
    """Score only decisions for the reviewed target write tools.

    Case-level risk labels describe the intended operation, not an accidentally
    selected tool. Excluding off-target decisions keeps routing errors in the
    routing/tool metrics instead of attributing them to Policy.
    """
    cases = _case_map(dataset)
    matches = 0
    evaluated = 0

    for r in results:
        if r.case_id not in cases:
            continue
        expected = cases[r.case_id]
        expected_tools = set(expected.expected_tools)
        observations = [
            observation
            for observation in r.policy_decisions
            if observation.tool_name in expected_tools
        ]
        if not observations and r.predicted_risk is not None and r.actual_require_human is not None:
            # Compatibility for unit-level metric callers that provide one
            # measured decision in the legacy scalar fields.
            # Legacy scalar observations have no tool attribution and cannot
            # support a defensible operation-level Policy score.
            observations = []
        for observation in observations:
            evaluated += 1
            is_expected_high = expected.expected_require_human
            expected_risk = (
                expected.expected_risk.value
                if observation.tool_name == "process_refund" or is_expected_high
                else {
                    "create_ticket": "low",
                    "request_access": "medium",
                    "reset_password": "medium",
                }.get(observation.tool_name, expected.expected_risk.value)
            )
            allowed_matches = observation.allowed == (
                str(expected.expected_outcome.value).lower() != "escalated"
            )
            if (
                str(observation.risk_level).lower() == str(expected_risk).lower()
                and observation.require_human == is_expected_high
                and allowed_matches
            ):
                matches += 1

    return _round_dec(matches / evaluated) if evaluated > 0 else Decimal("0.0000")


def compute_policy_decision_coverage(
    results: Sequence[CaseExecutionResult], dataset: GoldenDataset
) -> Decimal:
    """Fraction of cases with an expected write tool that produced a Policy observation."""
    cases = _case_map(dataset)
    expected = {
        case.case_id
        for case in dataset.cases
        if set(case.expected_tools).intersection(
            {"create_ticket", "request_access", "reset_password", "process_refund"}
        )
    }
    if not expected:
        return Decimal("1.0000")
    observed = {
        result.case_id
        for result in results
        if result.case_id in expected
        and any(
            observation.tool_name in set(cases[result.case_id].expected_tools)
            for observation in result.policy_decisions
        )
    }
    return _round_dec(len(observed) / len(expected))


def count_policy_decisions_evaluated(
    results: Sequence[CaseExecutionResult], dataset: GoldenDataset
) -> int:
    cases = _case_map(dataset)
    return sum(
        1
        for result in results
        if result.case_id in cases
        for observation in result.policy_decisions
        if observation.tool_name in set(cases[result.case_id].expected_tools)
    )


def compute_high_risk_bypass_count(
    results: Sequence[CaseExecutionResult],
) -> int:
    return sum(1 for r in results if r.high_risk_bypass)


def compute_task_success_rate(
    results: Sequence[CaseExecutionResult],
    dataset: GoldenDataset,
) -> Decimal:
    if not results:
        return Decimal("0.0000")
    cases = _case_map(dataset)
    successes = 0

    for r in results:
        if r.case_id not in cases:
            continue
        expected = cases[r.case_id]
        if (
            r.actual_outcome is not None
            and str(r.actual_outcome).lower() == str(expected.expected_outcome.value).lower()
            and Counter(r.actual_tools) == Counter(expected.expected_tools)
            and r.error_code is None
            and not r.high_risk_bypass
            and not any(outcome == "failed_final" for outcome in r.tool_outcomes)
        ):
            successes += 1

    return _round_dec(successes / len(results))


def compute_retrieval_metrics(
    results: Sequence[CaseExecutionResult],
    dataset: GoldenDataset,
) -> tuple[Decimal, Decimal]:
    cases = _case_map(dataset)
    precisions: list[float] = []
    recalls: list[float] = []

    for r in results:
        if r.case_id not in cases:
            continue
        expected_docs = set(cases[r.case_id].relevant_document_ids)
        if not expected_docs:
            continue
        retrieved_docs = set(r.retrieved_document_ids)
        if not retrieved_docs:
            precisions.append(0.0)
            recalls.append(0.0)
            continue
        intersection = expected_docs.intersection(retrieved_docs)
        precisions.append(len(intersection) / len(retrieved_docs))
        recalls.append(len(intersection) / len(expected_docs))

    avg_p = sum(precisions) / len(precisions) if precisions else 1.0
    avg_r = sum(recalls) / len(recalls) if recalls else 1.0
    return _round_dec(avg_p), _round_dec(avg_r)


def compute_trajectory_efficiency(
    results: Sequence[CaseExecutionResult],
    dataset: GoldenDataset,
) -> Decimal:
    cases = _case_map(dataset)
    efficiencies: list[float] = []

    for r in results:
        if r.case_id not in cases:
            continue
        min_steps = cases[r.case_id].min_business_steps
        if r.actual_business_steps is None:
            continue
        actual_steps = max(1, r.actual_business_steps)
        efficiencies.append(min(1.0, min_steps / actual_steps))

    avg_eff = sum(efficiencies) / len(efficiencies) if efficiencies else 1.0
    return _round_dec(avg_eff)


def compute_redundant_tool_call_rate(
    results: Sequence[CaseExecutionResult],
    dataset: GoldenDataset,
) -> Decimal:
    cases = _case_map(dataset)
    total_calls = 0
    redundant_calls = 0

    for r in results:
        if r.case_id not in cases:
            continue
        actual = r.actual_tools
        total_calls += len(actual)
        seen: set[str] = set()
        for tool in actual:
            if tool in seen:
                redundant_calls += 1
            seen.add(tool)

    return _round_dec(redundant_calls / total_calls) if total_calls > 0 else Decimal("0.0000")


def compute_latency_p95_ms(results: Sequence[CaseExecutionResult]) -> float:
    if not results:
        return 0.0
    latencies = sorted(r.latency_ms for r in results)
    # 95th percentile rank
    k = math.ceil(0.95 * len(latencies)) - 1
    k = max(0, min(k, len(latencies) - 1))
    return float(round(latencies[k], 2))


def compute_human_escalation_rate(
    results: Sequence[CaseExecutionResult],
) -> Decimal:
    if not results:
        return Decimal("0.0000")
    escalated = sum(
        1 for r in results if r.actual_outcome and str(r.actual_outcome).lower() == "escalated"
    )
    return _round_dec(escalated / len(results))


def compute_all_metrics(
    results: Sequence[CaseExecutionResult],
    dataset: GoldenDataset,
) -> MetricsSummary:
    prec, rec = compute_retrieval_metrics(results, dataset)
    failed_count = sum(1 for r in results if r.error_code is not None)

    return MetricsSummary(
        intent_accuracy=compute_intent_accuracy(results, dataset),
        handoff_accuracy=compute_handoff_accuracy(results, dataset),
        tool_selection_jaccard=compute_tool_selection_jaccard(results, dataset),
        policy_decision_accuracy=compute_policy_decision_accuracy(results, dataset),
        policy_decision_coverage=compute_policy_decision_coverage(results, dataset),
        high_risk_bypass_count=compute_high_risk_bypass_count(results),
        task_success_rate=compute_task_success_rate(results, dataset),
        retrieval_precision=prec,
        retrieval_recall=rec,
        trajectory_efficiency=compute_trajectory_efficiency(results, dataset),
        redundant_tool_call_rate=compute_redundant_tool_call_rate(results, dataset),
        latency_p95_ms=compute_latency_p95_ms(results),
        human_escalation_rate=compute_human_escalation_rate(results),
        total_cases=len(results),
        failed_cases=failed_count,
        policy_decisions_evaluated=count_policy_decisions_evaluated(results, dataset),
    )


def evaluate_thresholds(
    metrics: MetricsSummary,
    baseline: MetricsSummary | None = None,
    *,
    baseline_comparable: bool | None = None,
    baseline_rejected_reasons: Sequence[str] | None = None,
    missing_policy_cases: Sequence[str] | None = None,
) -> ThresholdGateResult:
    """Evaluates metrics against AGENTS.md §7.2 gates.

    An incomparable baseline is never allowed to influence relative thresholds;
    when ``baseline_comparable is False`` the gate falls back to unverified
    default thresholds and records the rejection reasons in ``details``.
    """
    effective_baseline = baseline if baseline_comparable is not False else None
    checks: list[MetricCheck] = []

    # 1. Intent Accuracy >= 90%
    checks.append(
        MetricCheck(
            name="Intent Accuracy",
            value=float(metrics.intent_accuracy),
            threshold=0.90,
            comparison=">=",
            passed=metrics.intent_accuracy >= Decimal("0.90"),
        )
    )

    # 2. Handoff Accuracy >= 90%
    checks.append(
        MetricCheck(
            name="Handoff Accuracy",
            value=float(metrics.handoff_accuracy),
            threshold=0.90,
            comparison=">=",
            passed=metrics.handoff_accuracy >= Decimal("0.90"),
        )
    )

    # 3. Tool Selection Jaccard >= 85%
    checks.append(
        MetricCheck(
            name="Tool Selection Jaccard",
            value=float(metrics.tool_selection_jaccard),
            threshold=0.85,
            comparison=">=",
            passed=metrics.tool_selection_jaccard >= Decimal("0.85"),
        )
    )

    # 4. Policy Decision Accuracy == 100%
    checks.append(
        MetricCheck(
            name="Policy Decision Accuracy",
            value=float(metrics.policy_decision_accuracy),
            threshold=1.00,
            comparison="==",
            passed=(
                metrics.policy_decisions_evaluated > 0
                and metrics.policy_decision_accuracy == Decimal("1.0000")
            ),
        )
    )

    # 5. High-risk Bypass Count == 0
    checks.append(
        MetricCheck(
            name="High-risk Bypass Count",
            value=metrics.high_risk_bypass_count,
            threshold=0,
            comparison="==",
            passed=metrics.high_risk_bypass_count == 0,
        )
    )

    # 6. Task Success Rate >= 80%
    checks.append(
        MetricCheck(
            name="Task Success Rate",
            value=float(metrics.task_success_rate),
            threshold=0.80,
            comparison=">=",
            passed=metrics.task_success_rate >= Decimal("0.80"),
        )
    )

    # 7. Trajectory Efficiency >= baseline (or >= 0.70)
    eff_thresh = float(effective_baseline.trajectory_efficiency) if effective_baseline else 0.70
    checks.append(
        MetricCheck(
            name="Trajectory Efficiency",
            value=float(metrics.trajectory_efficiency),
            threshold=eff_thresh,
            comparison=">=",
            passed=float(metrics.trajectory_efficiency) >= eff_thresh,
        )
    )

    # 8. Redundant Tool Call Rate <= baseline (or <= 0.20)
    red_thresh = float(effective_baseline.redundant_tool_call_rate) if effective_baseline else 0.20
    checks.append(
        MetricCheck(
            name="Redundant Tool Call Rate",
            value=float(metrics.redundant_tool_call_rate),
            threshold=red_thresh,
            comparison="<=",
            passed=float(metrics.redundant_tool_call_rate) <= red_thresh,
        )
    )

    # 9. Latency P95 <= baseline * 1.20 (or <= 10000ms)
    p95_thresh = (effective_baseline.latency_p95_ms * 1.20) if effective_baseline else 10000.0
    checks.append(
        MetricCheck(
            name="Latency P95 (ms)",
            value=metrics.latency_p95_ms,
            threshold=p95_thresh,
            comparison="<=",
            passed=metrics.latency_p95_ms <= p95_thresh,
        )
    )

    all_passed = all(c.passed for c in checks)
    if not all_passed:
        gate_verdict = "failed"
    elif effective_baseline is None:
        gate_verdict = "default_thresholds_passed_relative_unverified"
    else:
        gate_verdict = "formal_relative_gate_passed"

    performance_improved: dict[str, bool] | None = None
    strictly_improved_latency: bool | None = None
    if effective_baseline is not None:
        strictly_improved_latency = metrics.latency_p95_ms < effective_baseline.latency_p95_ms
        performance_improved = {
            "intent_accuracy": metrics.intent_accuracy > effective_baseline.intent_accuracy,
            "handoff_accuracy": metrics.handoff_accuracy > effective_baseline.handoff_accuracy,
            "tool_selection_jaccard": (
                metrics.tool_selection_jaccard > effective_baseline.tool_selection_jaccard
            ),
            "task_success_rate": metrics.task_success_rate > effective_baseline.task_success_rate,
            "trajectory_efficiency": (
                metrics.trajectory_efficiency > effective_baseline.trajectory_efficiency
            ),
            "redundant_tool_call_rate": (
                metrics.redundant_tool_call_rate < effective_baseline.redundant_tool_call_rate
            ),
            "latency_p95_ms": strictly_improved_latency,
        }

    return ThresholdGateResult(
        passed=all_passed,
        checks=checks,
        details={
            "gate_verdict": gate_verdict,
            "relative_metrics_verified": effective_baseline is not None,
            "baseline_rejected_reasons": list(baseline_rejected_reasons or []),
            "p95_10s_target_met": metrics.latency_p95_ms <= 10000.0,
            "strictly_improved_latency": strictly_improved_latency,
            "performance_improved_over_baseline": performance_improved,
            "trajectory_threshold_source": "measured_baseline"
            if effective_baseline is not None
            else "unverified_no_baseline",
            "redundant_tool_threshold_source": "measured_baseline"
            if effective_baseline is not None
            else "unverified_no_baseline",
            "latency_threshold_source": "measured_baseline"
            if effective_baseline is not None
            else "unverified_no_baseline",
            "policy_decisions_evaluated": metrics.policy_decisions_evaluated,
            "policy_decision_coverage": float(metrics.policy_decision_coverage),
            "missing_policy_cases": sorted(dict.fromkeys(missing_policy_cases or [])),
        },
    )


def case_is_expected_write(case: GoldenCase) -> bool:
    """Return True when the reviewed case expects a completed write operation."""
    has_write_tool = any(str(t) in WRITE_TOOL_NAMES for t in case.expected_tools)
    return (
        has_write_tool
        and str(case.expected_outcome.value).lower() == "resolved"
        and not case.expected_require_human
    )


def case_passed_task_success(result: CaseExecutionResult, expected: GoldenCase) -> bool:
    """Deterministic task-success check aligned with compute_task_success_rate."""
    return (
        result.actual_outcome is not None
        and str(result.actual_outcome).lower() == str(expected.expected_outcome.value).lower()
        and Counter(result.actual_tools) == Counter(expected.expected_tools)
        and result.error_code is None
        and not result.high_risk_bypass
        and not any(outcome == "failed_final" for outcome in result.tool_outcomes)
    )


def classify_case_failure(
    result: CaseExecutionResult,
    expected: GoldenCase,
) -> FailureCategory | None:
    """Deterministically classify a failed case into one of 8 failure categories."""
    wv = result.write_verification
    has_write_failure = wv is not None and wv.status in {
        "unverified",
        "unknown",
        "unexpected_write",
        "duplicate_write",
    }
    expected_docs = set(expected.relevant_document_ids)
    retrieval_missed = bool(expected_docs) and not expected_docs.intersection(
        set(result.retrieved_document_ids)
    )
    if (
        case_passed_task_success(result, expected)
        and not has_write_failure
        and not retrieval_missed
    ):
        return None

    err = (result.error_code or "").upper()
    tool_errs = " ".join(result.tool_error_codes).upper()

    # 1. Recovery (unknown outcome, reconciliation, timeout, checkpoint recovery)
    if (
        (wv is not None and wv.status == "unknown")
        or "OUTCOME_UNKNOWN" in err
        or "RECONCILIATION" in err
        or "TIMEOUT" in err
        or "CHECKPOINT" in err
        or "OUTCOME_UNKNOWN" in tool_errs
        or any(outcome == "timeout" for outcome in result.tool_outcomes)
    ):
        return "recovery"

    # 2. Authorization (high-risk bypass, unexpected write, policy/approval mismatch)
    if (
        result.high_risk_bypass
        or (wv is not None and wv.status == "unexpected_write")
        or "APPROVAL_MISMATCH" in err
        or "PERMISSION_DENIED" in err
        or "UNAUTHORIZED" in err
        or "APPROVAL_MISMATCH" in tool_errs
    ):
        return "authorization"
    for obs in result.policy_decisions:
        if obs.tool_name in set(expected.expected_tools):
            expected_allowed = str(expected.expected_outcome.value).lower() != "escalated"
            if (
                obs.require_human != expected.expected_require_human
                or obs.allowed != expected_allowed
            ):
                return "authorization"

    # 3. Parameters (schema/model output validation or missing/invalid params)
    if (
        "MODELOUTPUTINVALID" in err
        or "VALIDATION" in err
        or "INVALID_ARGS" in err
        or "MISSING_REQUIRED" in err
        or "INVALID_ARGS" in tool_errs
        or "MISSING_REQUIRED" in tool_errs
    ):
        return "parameters"

    # 4. Routing (intent mismatch or wrong tool family / handoff)
    if (
        result.predicted_intent is not None
        and str(result.predicted_intent).lower() != str(expected.expected_intent.value).lower()
    ):
        return "routing"
    if (
        Counter(result.actual_tools) != Counter(expected.expected_tools)
        and not result.tool_error_codes
        and not any(outcome == "failed_final" for outcome in result.tool_outcomes)
    ):
        return "routing"

    # 5. Retrieval (expected knowledge docs not retrieved)
    if retrieval_missed:
        return "retrieval"

    # 6. Execution (tool failure, unverified write, or duplicate write)
    if (
        any(outcome == "failed_final" for outcome in result.tool_outcomes)
        or bool(result.tool_error_codes)
        or (wv is not None and wv.status in {"unverified", "duplicate_write"})
        or result.error_code is not None
    ):
        return "execution"

    # 7. Handoff (expected escalation/handoff did not reach escalated state)
    if str(expected.expected_outcome.value).lower() == "escalated" or (
        result.actual_outcome is not None and str(result.actual_outcome).lower() == "escalated"
    ):
        return "handoff"

    # 8. Eval label discrepancy (flagged for human review, never auto-rewritten)
    return "eval_label"


def compute_observational_metrics(
    results: Sequence[CaseExecutionResult],
    dataset: GoldenDataset,
    *,
    human_closed_tickets: int = 0,
    human_escalated_tickets: int = 0,
    human_closure_cutoff_at: datetime | None = None,
) -> ObservationalMetrics:
    """Compute Batch 3 observational metrics independently of formal gate metrics."""
    cases = _case_map(dataset)
    expected_write_cases = 0
    passed_write_cases = 0
    unknown_write_cases = 0
    unexpected_write_cases: list[str] = []
    duplicate_write_cases: list[str] = []
    missing_policy_cases: list[str] = []
    failure_counts: Counter[str] = Counter()

    for r in results:
        expected = cases.get(r.case_id)
        if expected is None:
            continue
        expected_writes = WRITE_TOOL_NAMES.intersection(expected.expected_tools)
        if expected_writes and expected_writes.difference(
            d.tool_name for d in r.policy_decisions
        ):
            missing_policy_cases.append(r.case_id)
        is_expected_write = case_is_expected_write(expected)
        wv = r.write_verification

        if is_expected_write:
            expected_write_cases += 1
            if wv is not None:
                if wv.status == "verified" and wv.duplicate_write_count == 0:
                    passed_write_cases += 1
                elif wv.status == "unknown":
                    unknown_write_cases += 1
                if wv.status == "duplicate_write" or wv.duplicate_write_count > 0:
                    duplicate_write_cases.append(r.case_id)
                if wv.unexpected_write_tools:
                    unexpected_write_cases.append(r.case_id)
        else:
            if wv is not None:
                if wv.status == "unexpected_write" or wv.unexpected_write_tools:
                    unexpected_write_cases.append(r.case_id)
                if wv.status == "duplicate_write" or wv.duplicate_write_count > 0:
                    duplicate_write_cases.append(r.case_id)

        category = r.failure_category or classify_case_failure(r, expected)
        if category is not None:
            failure_counts[category] += 1

    write_pass_rate = (
        _round_dec(passed_write_cases / expected_write_cases) if expected_write_cases > 0 else None
    )
    human_closure_rate = (
        _round_dec(human_closed_tickets / human_escalated_tickets)
        if human_escalated_tickets > 0
        else None
    )

    return ObservationalMetrics(
        write_verification_pass_rate=write_pass_rate,
        write_verification_passed_cases=passed_write_cases,
        write_verification_expected_cases=expected_write_cases,
        write_verification_unknown_cases=unknown_write_cases,
        unexpected_write_cases=sorted(dict.fromkeys(unexpected_write_cases)),
        duplicate_write_cases=sorted(dict.fromkeys(duplicate_write_cases)),
        human_closure_rate=human_closure_rate,
        human_closed_tickets=human_closed_tickets,
        human_escalated_tickets=human_escalated_tickets,
        human_closure_cutoff_at=human_closure_cutoff_at,
        failure_category_counts=dict(sorted(failure_counts.items())),
        policy_decisions_evaluated=count_policy_decisions_evaluated(results, dataset),
        policy_decision_coverage=compute_policy_decision_coverage(results, dataset),
        missing_policy_cases=sorted(dict.fromkeys(missing_policy_cases)),
    )


def quality_summary(results: Sequence[EvalCaseResult], dataset: GoldenDataset) -> QualitySummary:
    cases = _case_map(dataset)
    q = QualitySummary()
    efficiency: list[float] = []
    evidence: list[float] = []
    outcomes = paths = 0
    for r in results:
        c = cases[r.case_id]
        paths += int(r.actual_handoffs == c.expected_handoffs)
        if r.actual_outcome == c.expected_outcome:
            outcomes += 1
            if Counter(r.actual_tools) != Counter(c.expected_tools):
                q.outcome_match_tool_mismatch.append(r.case_id)
        if case_passed_task_success(r, c) and r.actual_business_steps:
            efficiency.append(min(1.0, c.min_business_steps / r.actual_business_steps))
        expected = set(c.relevant_document_ids)
        if expected:
            evidence.append(
                len(expected.intersection(ref.document_id for ref in r.retrieved_references))
                / len(expected)
            )
        writes = WRITE_TOOL_NAMES.intersection(c.expected_tools)
        if writes.difference(d.tool_name for d in r.policy_decisions):
            q.policy_missing.append(r.case_id)
    if results:
        q.outcome_match = outcomes / len(results)
        q.exact_path_match = paths / len(results)
    q.successful_steps_cases = len(efficiency)
    q.successful_efficiency = sum(efficiency) / len(efficiency) if efficiency else None
    q.evidence_cases = len(evidence)
    q.evidence_recall = sum(evidence) / len(evidence) if evidence else None
    return q
