"""Evaluation API contract routes."""

from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query

from backend.api.dependencies import SessionDep
from backend.api.errors import ApiError
from backend.api.schemas import (
    EvalCaseRegressionItemResponse,
    EvalCaseSummaryResponse,
    EvalCompareResponse,
    EvalMetricResponse,
    EvalObservationalMetricsResponse,
    EvalRunDetailResponse,
    EvalRunSummaryResponse,
)
from backend.db.repositories.eval_runs import EvalRunRepository
from eval.compare import case_dict_passed, compare_artifacts

router = APIRouter(prefix="/api/eval", tags=["evaluation"])

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
ARTIFACT_CANDIDATES_DIR = REPOSITORY_ROOT / "artifacts" / "evaluation" / "candidates"

_SHA_RE = re.compile(r"^[a-f0-9]{40}$")
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")

_METRIC_UNITS: dict[str, str] = {
    "intent_accuracy": "ratio",
    "handoff_accuracy": "ratio",
    "tool_selection_jaccard": "ratio",
    "policy_decision_accuracy": "ratio",
    "policy_decision_coverage": "ratio",
    "high_risk_bypass_count": "count",
    "task_success_rate": "ratio",
    "retrieval_precision": "ratio",
    "retrieval_recall": "ratio",
    "trajectory_efficiency": "ratio",
    "redundant_tool_call_rate": "ratio",
    "latency_p95_ms": "ms",
    "human_escalation_rate": "ratio",
}


def _to_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _is_valid_artifact_payload(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    run_id = payload.get("run_id")
    mode = payload.get("mode")
    dataset_version = payload.get("dataset_version")
    git_sha = payload.get("git_sha")
    created_at = payload.get("created_at")
    return (
        isinstance(run_id, str)
        and bool(run_id)
        and mode in {"offline", "live"}
        and isinstance(dataset_version, str)
        and bool(_SEMVER_RE.match(dataset_version))
        and isinstance(git_sha, str)
        and bool(_SHA_RE.match(git_sha))
        and isinstance(created_at, str)
        and bool(created_at)
    )


def _load_artifact_runs(candidates_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Read existing candidate JSON artifacts without mutating or executing anything."""
    target_dir = candidates_dir if candidates_dir is not None else ARTIFACT_CANDIDATES_DIR
    if not target_dir.exists() or not target_dir.is_dir():
        return {}
    runs: dict[str, dict[str, Any]] = {}
    for path in sorted(target_dir.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not _is_valid_artifact_payload(payload):
            continue
        runs[str(payload["run_id"])] = payload
    return runs


def _artifact_to_summary(payload: dict[str, Any]) -> EvalRunSummaryResponse:
    created_at = datetime.fromisoformat(str(payload["created_at"]).replace("Z", "+00:00"))
    raw_case_count = payload.get("case_count")
    case_count = int(raw_case_count) if isinstance(raw_case_count, int) else None
    return EvalRunSummaryResponse(
        run_id=str(payload["run_id"]),
        mode=payload["mode"],
        dataset_version=str(payload["dataset_version"]),
        git_sha=str(payload["git_sha"]),
        created_at=created_at,
        stage=str(payload["stage"]) if payload.get("stage") else None,
        dataset_level=str(payload["dataset_level"]) if payload.get("dataset_level") else None,
        case_count=case_count,
        source="artifact",
    )


def _artifact_metrics_list(payload: dict[str, Any]) -> list[EvalMetricResponse]:
    raw_metrics = payload.get("metrics")
    if not isinstance(raw_metrics, dict):
        return []
    items: list[EvalMetricResponse] = []
    for name, unit in _METRIC_UNITS.items():
        if name not in raw_metrics:
            continue
        dec = _to_decimal(raw_metrics[name])
        if dec is not None:
            items.append(EvalMetricResponse(name=name, value=dec, unit=unit))
    return items


def _artifact_to_detail(payload: dict[str, Any]) -> EvalRunDetailResponse:
    summary = _artifact_to_summary(payload)
    raw_prompts = payload.get("prompt_versions")
    prompt_versions = (
        {
            str(k): str(v)
            for k, v in raw_prompts.items()
            if isinstance(k, str) and isinstance(v, str) and _SEMVER_RE.match(v)
        }
        if isinstance(raw_prompts, dict)
        else {}
    )
    raw_metrics_val = payload.get("metrics")
    raw_metrics: dict[str, Any] = raw_metrics_val if isinstance(raw_metrics_val, dict) else {}
    raw_gate_val = payload.get("threshold_gate")
    raw_gate: dict[str, Any] = raw_gate_val if isinstance(raw_gate_val, dict) else {}
    raw_details_val = raw_gate.get("details")
    gate_details: dict[str, Any] = raw_details_val if isinstance(raw_details_val, dict) else {}
    relative_verified = bool(
        gate_details.get("relative_metrics_verified", False)
        or gate_details.get("trajectory_threshold_source") == "measured_baseline"
    )
    policy_evaluated = raw_metrics.get("policy_decisions_evaluated")
    policy_coverage = _to_decimal(raw_metrics.get("policy_decision_coverage"))

    obs_raw = payload.get("observational_metrics")
    observational: EvalObservationalMetricsResponse | None = None
    if isinstance(obs_raw, dict):
        observational = EvalObservationalMetricsResponse.model_validate(obs_raw)

    raw_cases_val = payload.get("cases")
    raw_cases: list[Any] = raw_cases_val if isinstance(raw_cases_val, list) else []
    cases: list[EvalCaseSummaryResponse] = []
    for raw_case in raw_cases:
        if not isinstance(raw_case, dict) or not raw_case.get("case_id"):
            continue
        wv = raw_case.get("write_verification")
        wv_status = str(wv["status"]) if isinstance(wv, dict) and wv.get("status") else None
        cases.append(
            EvalCaseSummaryResponse(
                case_id=str(raw_case["case_id"]),
                passed=case_dict_passed(raw_case),
                failure_category=(
                    str(raw_case["failure_category"])
                    if raw_case.get("failure_category")
                    else None
                ),
                expected_outcome=(
                    str(raw_case["expected_outcome"])
                    if raw_case.get("expected_outcome") is not None
                    else None
                ),
                actual_outcome=(
                    str(raw_case["actual_outcome"])
                    if raw_case.get("actual_outcome") is not None
                    else None
                ),
                expected_tools=[str(t) for t in (raw_case.get("expected_tools") or [])],
                actual_tools=[str(t) for t in (raw_case.get("actual_tools") or [])],
                write_verification_status=wv_status,
                ticket_id=str(raw_case["ticket_id"]) if raw_case.get("ticket_id") else None,
                error_code=(
                    str(raw_case["error_code"])[:256]
                    if raw_case.get("error_code") is not None
                    else None
                ),
            )
        )

    return EvalRunDetailResponse(
        **summary.model_dump(),
        model=str(payload.get("model") or "unknown"),
        prompt_versions=prompt_versions,
        metrics=_artifact_metrics_list(payload),
        policy_decisions_evaluated=(
            int(policy_evaluated) if isinstance(policy_evaluated, int) else None
        ),
        policy_decision_coverage=policy_coverage,
        relative_metrics_verified=relative_verified,
        observational_metrics=observational,
        cases=cases,
    )


def _db_run_to_artifact_dict(run: Any) -> dict[str, Any]:
    metrics_map = {
        str(m["name"]): m["value"]
        for m in (run.metrics or [])
        if isinstance(m, dict) and "name" in m and "value" in m
    }
    return {
        "run_id": run.run_id,
        "mode": run.mode,
        "dataset_version": run.dataset_version,
        "stage": None,
        "model": run.model,
        "prompt_versions": run.prompt_versions or {},
        "metrics": metrics_map,
        "cases": None,
    }


@router.get("/runs", response_model=list[EvalRunSummaryResponse])
async def list_eval_runs(session: SessionDep) -> list[EvalRunSummaryResponse]:
    repo = EvalRunRepository(session)
    db_runs = await repo.list_runs()
    by_id: dict[str, EvalRunSummaryResponse] = {}
    for run_id, payload in _load_artifact_runs().items():
        by_id[run_id] = _artifact_to_summary(payload)
    for r in db_runs:
        by_id[r.run_id] = EvalRunSummaryResponse(
            run_id=r.run_id,
            mode=r.mode,
            dataset_version=r.dataset_version,
            git_sha=r.git_sha,
            created_at=r.created_at,
            source="database",
        )
    return sorted(by_id.values(), key=lambda item: item.created_at, reverse=True)


@router.get(
    "/runs/{run_id}",
    response_model=EvalRunDetailResponse,
)
async def get_eval_run(run_id: str, session: SessionDep) -> EvalRunDetailResponse:
    repo = EvalRunRepository(session)
    run = await repo.get_run(run_id)
    if run is not None:
        return EvalRunDetailResponse(
            run_id=run.run_id,
            mode=run.mode,
            dataset_version=run.dataset_version,
            git_sha=run.git_sha,
            created_at=run.created_at,
            source="database",
            model=run.model,
            prompt_versions=run.prompt_versions,
            metrics=[EvalMetricResponse(**m) for m in run.metrics],
        )
    artifact = _load_artifact_runs().get(run_id)
    if artifact is not None:
        return _artifact_to_detail(artifact)
    raise ApiError(
        status_code=404,
        code="EVAL_RUN_NOT_FOUND",
        message=f"Evaluation run '{run_id}' not found",
    )


@router.get("/compare", response_model=EvalCompareResponse)
async def compare_eval_runs(
    session: SessionDep,
    baseline_run_id: str = Query(..., min_length=1, max_length=128),
    candidate_run_id: str = Query(..., min_length=1, max_length=128),
) -> EvalCompareResponse:
    repo = EvalRunRepository(session)
    artifacts = _load_artifact_runs()

    async def _resolve(run_id: str) -> dict[str, Any]:
        if run_id in artifacts:
            return artifacts[run_id]
        db_run = await repo.get_run(run_id)
        if db_run is not None:
            return _db_run_to_artifact_dict(db_run)
        raise ApiError(
            status_code=404,
            code="EVAL_RUN_NOT_FOUND",
            message=f"Evaluation run '{run_id}' not found",
        )

    baseline = await _resolve(baseline_run_id)
    candidate = await _resolve(candidate_run_id)
    diff = compare_artifacts(baseline, candidate)
    return EvalCompareResponse(
        baseline_run_id=diff.baseline_run_id,
        candidate_run_id=diff.candidate_run_id,
        comparable=diff.comparable,
        comparability_warnings=diff.comparability_warnings,
        prompt_version_differences=diff.prompt_version_differences,
        label_changed_cases=diff.label_changed_cases,
        regressed_cases=[
            EvalCaseRegressionItemResponse(**item.model_dump()) for item in diff.regressed_cases
        ],
        fixed_cases=[
            EvalCaseRegressionItemResponse(**item.model_dump()) for item in diff.fixed_cases
        ],
        unchanged_failed_cases=[
            EvalCaseRegressionItemResponse(**item.model_dump())
            for item in diff.unchanged_failed_cases
        ],
        metric_deltas=diff.metric_deltas,
    )
