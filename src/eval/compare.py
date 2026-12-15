"""Artifact comparison, regression detection, and redacted failure sample export."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from eval.schemas import CaseRegressionItem, FailureCategory, RunComparisonSummary

_VALID_CATEGORIES: frozenset[str] = frozenset(
    {
        "routing",
        "retrieval",
        "parameters",
        "authorization",
        "execution",
        "recovery",
        "handoff",
        "eval_label",
    }
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|credential|authorization)\b\s*[:=]\s*\S+"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]+")
_CARD_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")


def redact_eval_text(value: str, *, max_chars: int = 2_000) -> str:
    """Redact credentials, tokens, and card-like numbers before exporting samples."""
    sanitized = _BEARER_RE.sub("Bearer ***", value)
    sanitized = _SECRET_ASSIGNMENT_RE.sub(lambda m: f"{m.group(1)}=***", sanitized)
    sanitized = _CARD_RE.sub("***", sanitized)
    return sanitized.strip()[:max_chars]


def case_dict_passed(case: dict[str, Any]) -> bool:
    """Evaluate pass/fail from a serialized EvalCaseResult dict."""
    actual_outcome = case.get("actual_outcome")
    expected_outcome = case.get("expected_outcome")
    if actual_outcome is None or expected_outcome is None:
        return False
    if str(actual_outcome).lower() != str(expected_outcome).lower():
        return False
    expected_tools = case.get("expected_tools") or []
    actual_tools = case.get("actual_tools") or []
    if Counter(actual_tools) != Counter(expected_tools):
        return False
    if case.get("error_code") is not None:
        return False
    if bool(case.get("high_risk_bypass", False)):
        return False
    tool_outcomes = case.get("tool_outcomes") or []
    if any(outcome == "failed_final" for outcome in tool_outcomes):
        return False
    wv = case.get("write_verification")
    return not (
        isinstance(wv, dict)
        and wv.get("status")
        in {
            "unverified",
            "unknown",
            "unexpected_write",
            "duplicate_write",
        }
    )


def _case_label_signature(case: dict[str, Any]) -> tuple[Any, ...]:
    return (
        str(case.get("expected_intent", "")).lower(),
        str(case.get("expected_outcome", "")).lower(),
        tuple(sorted(str(t) for t in (case.get("expected_tools") or []))),
        str(case.get("expected_risk", "")).lower(),
        bool(case.get("expected_require_human", False)),
    )


def _normalize_category(raw: Any) -> FailureCategory | None:
    if isinstance(raw, str) and raw in _VALID_CATEGORIES:
        return raw  # type: ignore[return-value]
    return None


def _numeric_metric(raw: Any) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def compare_artifacts(
    baseline: dict[str, Any],
    candidate: dict[str, Any],
) -> RunComparisonSummary:
    """Compare two evaluation artifacts with strict comparability guards."""
    warnings: list[str] = []
    baseline_run_id = str(baseline.get("run_id") or "")
    candidate_run_id = str(candidate.get("run_id") or "")

    required_fields = ("run_id", "dataset_version", "stage", "model", "cases")
    for label, payload in (("baseline", baseline), ("candidate", candidate)):
        missing = [field for field in required_fields if payload.get(field) is None]
        if missing:
            warnings.append(f"{label} missing required metadata: {', '.join(missing)}")

    for field in ("dataset_version", "stage", "model"):
        b_val = baseline.get(field)
        c_val = candidate.get(field)
        if b_val is not None and c_val is not None and b_val != c_val:
            warnings.append(f"{field} mismatch: {b_val} vs {c_val}")

    b_prompts = baseline.get("prompt_versions") or {}
    c_prompts = candidate.get("prompt_versions") or {}
    prompt_diffs: dict[str, str] = {}
    if isinstance(b_prompts, dict) and isinstance(c_prompts, dict):
        for agent in sorted(set(b_prompts) | set(c_prompts)):
            if b_prompts.get(agent) != c_prompts.get(agent):
                prompt_diffs[agent] = (
                    f"{b_prompts.get(agent, '<missing>')} -> {c_prompts.get(agent, '<missing>')}"
                )

    raw_b_val = baseline.get("cases")
    raw_c_val = candidate.get("cases")
    raw_b_cases: list[Any] = raw_b_val if isinstance(raw_b_val, list) else []
    raw_c_cases: list[Any] = raw_c_val if isinstance(raw_c_val, list) else []

    b_counts = Counter(str(c.get("case_id", "")) for c in raw_b_cases if isinstance(c, dict))
    c_counts = Counter(str(c.get("case_id", "")) for c in raw_c_cases if isinstance(c, dict))
    b_dups = sorted(cid for cid, cnt in b_counts.items() if cid and cnt > 1)
    c_dups = sorted(cid for cid, cnt in c_counts.items() if cid and cnt > 1)
    if b_dups:
        warnings.append(f"baseline contains duplicate case_id(s): {', '.join(b_dups)}")
    if c_dups:
        warnings.append(f"candidate contains duplicate case_id(s): {', '.join(c_dups)}")

    b_map = {
        str(c["case_id"]): c
        for c in raw_b_cases
        if isinstance(c, dict) and c.get("case_id")
    }
    c_map = {
        str(c["case_id"]): c
        for c in raw_c_cases
        if isinstance(c, dict) and c.get("case_id")
    }

    missing_in_candidate = sorted(set(b_map) - set(c_map))
    missing_in_baseline = sorted(set(c_map) - set(b_map))
    if missing_in_candidate:
        warnings.append(
            f"candidate missing {len(missing_in_candidate)} case(s): "
            f"{', '.join(missing_in_candidate[:5])}"
        )
    if missing_in_baseline:
        warnings.append(
            f"baseline missing {len(missing_in_baseline)} case(s): "
            f"{', '.join(missing_in_baseline[:5])}"
        )

    label_changed_cases: list[str] = []
    regressed_cases: list[CaseRegressionItem] = []
    fixed_cases: list[CaseRegressionItem] = []
    unchanged_failed_cases: list[CaseRegressionItem] = []

    for case_id in sorted(set(b_map) & set(c_map)):
        b_case = b_map[case_id]
        c_case = c_map[case_id]
        if _case_label_signature(b_case) != _case_label_signature(c_case):
            label_changed_cases.append(case_id)
            continue

        b_passed = case_dict_passed(b_case)
        c_passed = case_dict_passed(c_case)
        item = CaseRegressionItem(
            case_id=case_id,
            failure_category=_normalize_category(
                c_case.get("failure_category") or b_case.get("failure_category")
            ),
            before_outcome=str(b_case.get("actual_outcome"))
            if b_case.get("actual_outcome") is not None
            else None,
            after_outcome=str(c_case.get("actual_outcome"))
            if c_case.get("actual_outcome") is not None
            else None,
            ticket_id=str(c_case.get("ticket_id")) if c_case.get("ticket_id") else None,
        )
        if b_passed and not c_passed:
            regressed_cases.append(item)
        elif not b_passed and c_passed:
            fixed_cases.append(item)
        elif not b_passed and not c_passed:
            unchanged_failed_cases.append(item)

    if label_changed_cases:
        warnings.append(
            f"expected labels changed on {len(label_changed_cases)} case(s); "
            "excluded from direct diff"
        )

    metric_deltas: dict[str, float | None] = {}
    raw_b_metrics = baseline.get("metrics")
    raw_c_metrics = candidate.get("metrics")
    b_metrics: dict[str, Any] = raw_b_metrics if isinstance(raw_b_metrics, dict) else {}
    c_metrics: dict[str, Any] = raw_c_metrics if isinstance(raw_c_metrics, dict) else {}
    for key in sorted(set(b_metrics) | set(c_metrics)):
        b_num = _numeric_metric(b_metrics.get(key))
        c_num = _numeric_metric(c_metrics.get(key))
        if b_num is not None and c_num is not None:
            metric_deltas[key] = round(c_num - b_num, 6)

    return RunComparisonSummary(
        baseline_run_id=baseline_run_id or "unknown",
        candidate_run_id=candidate_run_id or "unknown",
        comparable=len(warnings) == 0,
        comparability_warnings=warnings,
        prompt_version_differences=prompt_diffs,
        label_changed_cases=label_changed_cases,
        regressed_cases=regressed_cases,
        fixed_cases=fixed_cases,
        unchanged_failed_cases=unchanged_failed_cases,
        metric_deltas=metric_deltas,
    )


def build_redacted_failure_samples(artifact: dict[str, Any]) -> list[dict[str, Any]]:
    """Export failed cases with redacted queries for human review before dataset intake.

    Expected labels are preserved verbatim and never overwritten with actual outputs.
    """
    raw_cases = artifact.get("cases")
    if not isinstance(raw_cases, list):
        return []
    samples: list[dict[str, Any]] = []
    for case in raw_cases:
        if not isinstance(case, dict) or case_dict_passed(case):
            continue
        samples.append(
            {
                "source_run_id": artifact.get("run_id"),
                "source_dataset_version": artifact.get("dataset_version"),
                "case_id": case.get("case_id"),
                "redacted_query": redact_eval_text(str(case.get("query") or "")),
                "failure_category": case.get("failure_category"),
                "expected_intent": case.get("expected_intent"),
                "expected_outcome": case.get("expected_outcome"),
                "expected_tools": case.get("expected_tools") or [],
                "actual_outcome": case.get("actual_outcome"),
                "actual_tools": case.get("actual_tools") or [],
                "error_code": case.get("error_code"),
                "review_status": "pending_human_review",
            }
        )
    return samples
