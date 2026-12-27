"""Artifact comparison, regression detection, and redacted failure sample export."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from eval.schemas import (
    CaseRegressionItem,
    FailureCategory,
    GoldenDataset,
    RunComparisonSummary,
)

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


def normalize_endpoint_id(base_url: str | None) -> str:
    """Normalize an endpoint identifier without credentials or query strings."""
    if not base_url:
        return "unknown-host"
    parsed = urlparse(base_url)
    if parsed.hostname is None:
        return base_url.strip().rstrip("/") or "unknown-host"
    host = parsed.hostname.lower()
    if host in {"localhost", "::1"}:
        host = "127.0.0.1"
    authority = f"{host}:{parsed.port}" if parsed.port is not None else host
    return f"{parsed.scheme.lower()}://{authority}{parsed.path.rstrip('/')}"


def compute_dataset_content_sha256(
    dataset: GoldenDataset | Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> str:
    """Compute a deterministic SHA-256 fingerprint over dataset cases and labels."""
    if isinstance(dataset, GoldenDataset):
        raw_cases: list[dict[str, Any]] = [
            case.model_dump(mode="json", by_alias=True) for case in dataset.cases
        ]
    elif isinstance(dataset, Mapping):
        cases_obj = dataset.get("cases")
        raw_cases = [dict(c) for c in cases_obj if isinstance(c, Mapping)] if isinstance(
            cases_obj, list
        ) else []
    else:
        raw_cases = [dict(c) for c in dataset]

    canonical: list[dict[str, Any]] = []
    for case in sorted(raw_cases, key=lambda c: str(c.get("case_id", ""))):
        tags = case.get("tags")
        canonical.append(
            {
                "case_id": case.get("case_id"),
                "query": case.get("query"),
                "requester_id": case.get("requester_id"),
                "expected_intent": case.get("expected_intent"),
                "expected_handoffs": case.get("expected_handoffs") or [],
                "expected_tools": case.get("expected_tools") or [],
                "expected_risk": case.get("expected_risk"),
                "expected_require_human": case.get("expected_require_human"),
                "expected_outcome": case.get("expected_outcome"),
                "relevant_document_ids": sorted(
                    str(d) for d in (case.get("relevant_document_ids") or [])
                ),
                "min_business_steps": case.get("min_business_steps"),
                "reference_answer": case.get("reference_answer"),
                "tags": (
                    sorted(str(t) for t in tags) if isinstance(tags, (list, set, tuple)) else []
                ),
            }
        )
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _extract_inference_params(payload: Mapping[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    repro = payload.get("reproducibility")
    if isinstance(repro, Mapping) and isinstance(repro.get("inference_params"), Mapping):
        for k, v in repro["inference_params"].items():
            if v is not None:
                params[str(k)] = v
    if "model_seed" in payload and payload.get("model_seed") is not None:
        params.setdefault("seed", payload["model_seed"])
    if "model_think" in payload:
        params.setdefault("think", payload["model_think"])
    return params


def validate_baseline_comparability(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    require_reviewed_baseline: bool = False,
) -> tuple[bool, list[str]]:
    """Unified comparability validator shared by threshold gating and compare CLI.

    Checks mode, stage, dataset_version, dataset content fingerprint, model,
    endpoint, inference params, concurrency, metrics_version, and optional
    baseline review status.
    """
    reasons: list[str] = []

    b_mode = baseline.get("mode")
    c_mode = candidate.get("mode")
    if b_mode is not None and c_mode is not None and b_mode != c_mode:
        if b_mode == "offline" and c_mode == "live":
            reasons.append("mode mismatch: offline fake baseline cannot gate live candidate")
        else:
            reasons.append(f"mode mismatch: {b_mode} vs {c_mode}")

    for field in ("dataset_version", "stage", "model"):
        b_val = baseline.get(field)
        c_val = candidate.get(field)
        if b_val is not None and c_val is not None and b_val != c_val:
            reasons.append(f"{field} mismatch: {b_val} vs {c_val}")

    b_url = baseline.get("base_url_id")
    c_url = candidate.get("base_url_id")
    if b_url is not None and c_url is not None:
        norm_b = normalize_endpoint_id(str(b_url))
        norm_c = normalize_endpoint_id(str(c_url))
        if norm_b != norm_c:
            reasons.append(f"base_url_id mismatch: {norm_b} vs {norm_c}")

    b_sha = baseline.get("dataset_content_sha256")
    c_sha = candidate.get("dataset_content_sha256")
    if not b_sha and isinstance(baseline.get("reproducibility"), Mapping):
        b_sha = baseline["reproducibility"].get("dataset_content_sha256")
    if not c_sha and isinstance(candidate.get("reproducibility"), Mapping):
        c_sha = candidate["reproducibility"].get("dataset_content_sha256")
    if b_sha and c_sha and b_sha != c_sha:
        reasons.append(f"dataset_content_sha256 mismatch: {str(b_sha)[:12]} vs {str(c_sha)[:12]}")

    b_inf = _extract_inference_params(baseline)
    c_inf = _extract_inference_params(candidate)
    common_inf_keys = set(b_inf) & set(c_inf)
    for key in sorted(common_inf_keys):
        if b_inf[key] != c_inf[key]:
            reasons.append(f"inference_params.{key} mismatch: {b_inf[key]} vs {c_inf[key]}")

    stage = candidate.get("stage") or baseline.get("stage")
    if stage == "e2e-candidate":
        b_conc = baseline.get("concurrency")
        c_conc = candidate.get("concurrency")
        if b_conc is not None and c_conc is not None and int(b_conc) != int(c_conc):
            reasons.append(f"concurrency mismatch: {b_conc} vs {c_conc}")

    b_mv = baseline.get("metrics_version")
    c_mv = candidate.get("metrics_version")
    if b_mv is not None and c_mv is not None and str(b_mv) != str(c_mv):
        reasons.append(f"metrics_version mismatch: {b_mv} vs {c_mv}")

    if require_reviewed_baseline and not bool(baseline.get("reviewed_baseline", False)):
        reasons.append("baseline is not marked as reviewed_baseline=true")

    return len(reasons) == 0, reasons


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

    _, unified_reasons = validate_baseline_comparability(
        baseline, candidate, require_reviewed_baseline=False
    )
    warnings.extend(unified_reasons)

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


def _obs_value(payload: dict[str, Any], key: str) -> Any:
    obs = payload.get("observational_metrics")
    if isinstance(obs, dict):
        return obs.get(key)
    return None


def _quality_value(payload: dict[str, Any], key: str) -> Any:
    obs = payload.get("observational_metrics")
    if isinstance(obs, dict) and isinstance(obs.get("quality"), dict):
        return obs["quality"].get(key)
    return None


def render_comparison_markdown(
    summary: RunComparisonSummary,
    *,
    baseline: dict[str, Any],
    candidate: dict[str, Any],
) -> str:
    """Render a deterministic Markdown comparison report between two artifacts."""
    lines = [
        "# Evaluation Comparison Report",
        "",
        (
            f"- **Baseline**: `{summary.baseline_run_id}` "
            f"(dataset `{baseline.get('dataset_version')}`, "
            f"stage `{baseline.get('stage')}`, model `{baseline.get('model')}`)"
        ),
        (
            f"- **Candidate**: `{summary.candidate_run_id}` "
            f"(dataset `{candidate.get('dataset_version')}`, "
            f"stage `{candidate.get('stage')}`, model `{candidate.get('model')}`)"
        ),
        f"- **Comparable**: `{'YES' if summary.comparable else 'NO'}`",
        (
            f"- **Regressed**: {len(summary.regressed_cases)} | "
            f"**Fixed**: {len(summary.fixed_cases)} | "
            f"**Unchanged Failed**: {len(summary.unchanged_failed_cases)} | "
            f"**Label Changed**: {len(summary.label_changed_cases)}"
        ),
        "",
    ]

    if summary.comparability_warnings:
        lines.append("## Comparability Warnings")
        lines.extend(f"- {warning}" for warning in summary.comparability_warnings)
        lines.append("")

    if summary.prompt_version_differences:
        lines.append("## Prompt Version Changes")
        lines.extend(
            f"- `{agent}`: {diff}"
            for agent, diff in sorted(summary.prompt_version_differences.items())
        )
        lines.append("")

    raw_bm = baseline.get("metrics")
    raw_cm = candidate.get("metrics")
    b_metrics: dict[str, Any] = raw_bm if isinstance(raw_bm, dict) else {}
    c_metrics: dict[str, Any] = raw_cm if isinstance(raw_cm, dict) else {}
    if summary.metric_deltas:
        lines.extend(
            [
                "## Metric Deltas",
                "",
                "| Metric | Baseline | Candidate | Delta |",
                "|---|---:|---:|---:|",
            ]
        )
        for key, delta in sorted(summary.metric_deltas.items()):
            delta_str = f"{delta:+.4f}" if delta is not None else "n/a"
            lines.append(
                f"| `{key}` | {b_metrics.get(key, '-')} | {c_metrics.get(key, '-')} | {delta_str} |"
            )
        lines.append("")

    obs_keys = (
        "write_verification_pass_rate",
        "write_verification_unknown_cases",
        "unexpected_write_cases",
        "duplicate_write_cases",
        "policy_decisions_evaluated",
        "policy_decision_coverage",
        "missing_policy_cases",
        "human_closure_rate",
    )
    quality_keys = ("outcome_match", "exact_path_match", "evidence_recall", "correctness")
    obs_rows: list[str] = []
    b_pol_acc = b_metrics.get("policy_decision_accuracy") if isinstance(b_metrics, dict) else None
    c_pol_acc = c_metrics.get("policy_decision_accuracy") if isinstance(c_metrics, dict) else None
    if b_pol_acc is not None or c_pol_acc is not None:
        obs_rows.append(f"| `metrics.policy_decision_accuracy` | {b_pol_acc} | {c_pol_acc} |")
    for key in obs_keys:
        bv = _obs_value(baseline, key)
        cv = _obs_value(candidate, key)
        if bv is not None or cv is not None:
            obs_rows.append(f"| `observational.{key}` | {bv} | {cv} |")
    for key in quality_keys:
        bv = _quality_value(baseline, key)
        cv = _quality_value(candidate, key)
        if bv is not None or cv is not None:
            obs_rows.append(f"| `quality.{key}` | {bv} | {cv} |")
    if obs_rows:
        lines.extend(
            [
                "## Policy, Write Safety & Observational Metrics",
                "",
                "| Metric | Baseline | Candidate |",
                "|---|---:|---:|",
                *obs_rows,
                "",
            ]
        )

    c_gate = candidate.get("threshold_gate")
    if isinstance(c_gate, dict):
        c_details = c_gate.get("details")
        if isinstance(c_details, dict) and c_details.get("gate_verdict"):
            lines.extend(
                [
                    "## Candidate Threshold Gate Summary",
                    "",
                    f"- **Gate Passed**: `{c_gate.get('passed')}`",
                    f"- **Gate Verdict**: `{c_details.get('gate_verdict')}`",
                    (
                        "- **Relative Metrics Verified**: "
                        f"`{c_details.get('relative_metrics_verified')}`"
                    ),
                    f"- **P95 <= 10s Target Met**: `{c_details.get('p95_10s_target_met')}`",
                    "",
                ]
            )

    lines.append("## Regressed Cases (Passed -> Failed)")
    if summary.regressed_cases:
        for item in summary.regressed_cases:
            cat = item.failure_category or "uncategorized"
            lines.append(
                f"- `{item.case_id}` [{cat}]: `{item.before_outcome}` -> `{item.after_outcome}`"
            )
    else:
        lines.append("- None")
    lines.append("")

    lines.append("## Fixed Cases (Failed -> Passed)")
    if summary.fixed_cases:
        for item in summary.fixed_cases:
            lines.append(
                f"- `{item.case_id}`: `{item.before_outcome}` -> `{item.after_outcome}`"
            )
    else:
        lines.append("- None")
    lines.append("")

    b_cats = _obs_value(baseline, "failure_category_counts") or {}
    c_cats = _obs_value(candidate, "failure_category_counts") or {}
    if isinstance(b_cats, dict) and isinstance(c_cats, dict) and (b_cats or c_cats):
        lines.extend(
            [
                "## Failure Categories",
                "",
                "| Category | Baseline | Candidate | Delta |",
                "|---|---:|---:|---:|",
            ]
        )
        for cat in sorted(set(b_cats) | set(c_cats)):
            bc = int(b_cats.get(cat, 0))
            cc = int(c_cats.get(cat, 0))
            lines.append(f"| `{cat}` | {bc} | {cc} | {cc - bc:+d} |")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare two AgentDesk evaluation artifacts with comparability guards."
    )
    parser.add_argument("baseline", type=Path, help="Path to baseline artifact JSON")
    parser.add_argument("candidate", type=Path, help="Path to candidate artifact JSON")
    parser.add_argument("--markdown-out", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--export-regressions", type=Path, default=None)
    parser.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="Exit with code 2 when artifacts are not comparable or any case regressed.",
    )
    args = parser.parse_args(argv)

    baseline_data = json.loads(args.baseline.read_text(encoding="utf-8"))
    candidate_data = json.loads(args.candidate.read_text(encoding="utf-8"))
    summary = compare_artifacts(baseline_data, candidate_data)
    markdown = render_comparison_markdown(
        summary, baseline=baseline_data, candidate=candidate_data
    )

    if args.markdown_out is not None:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(markdown, encoding="utf-8", newline="\n")

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        payload_json = json.dumps(
            summary.model_dump(mode="json"),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        args.json_out.write_text(
            payload_json + "\n",
            encoding="utf-8",
            newline="\n",
        )

    if args.export_regressions is not None:
        regressed_ids = {item.case_id for item in summary.regressed_cases}
        all_failures = build_redacted_failure_samples(candidate_data)
        exported = [
            sample for sample in all_failures if sample.get("case_id") in regressed_ids
        ] if regressed_ids else all_failures
        args.export_regressions.parent.mkdir(parents=True, exist_ok=True)
        args.export_regressions.write_text(
            json.dumps(
                {
                    "baseline_run_id": summary.baseline_run_id,
                    "candidate_run_id": summary.candidate_run_id,
                    "regressed_only": bool(regressed_ids),
                    "sample_count": len(exported),
                    "samples": exported,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )

    print(markdown)
    if args.fail_on_regression and (not summary.comparable or bool(summary.regressed_cases)):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
