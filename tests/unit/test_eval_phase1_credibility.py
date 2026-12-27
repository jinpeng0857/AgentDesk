"""Unit tests for Phase 1 evaluation credibility, baseline guards, and diagnostics."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from agents.context import ModelCallConfig, ModelMessage
from agents.schemas import Intent, RiskLevel, RoutingDecision, RoutingReason, TicketStatus
from backend.integrations.model_client import OpenAICompatibleModelClient
from eval.compare import (
    compare_artifacts,
    compute_dataset_content_sha256,
    render_comparison_markdown,
    validate_baseline_comparability,
)
from eval.e2e import _CaseDiagnosticModelClient
from eval.metrics import compute_observational_metrics, evaluate_thresholds
from eval.run_eval import compare_with, comparison_is_comparable
from eval.run_eval import main as run_eval_main
from eval.schemas import (
    METRICS_VERSION,
    CaseExecutionResult,
    EvalArtifact,
    ExpectedHandoff,
    GoldenCase,
    GoldenDataset,
    MetricsSummary,
    PolicyDecisionObservation,
)
from scripts.maintenance.validate_golden_dataset import (
    load_golden_dataset,
    validate_golden_dataset,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_metrics(
    *,
    latency_p95_ms: float = 5000.0,
    task_success_rate: str = "0.9000",
    trajectory_efficiency: str = "0.9000",
    redundant_tool_call_rate: str = "0.0500",
) -> MetricsSummary:
    return MetricsSummary(
        intent_accuracy=Decimal("0.9500"),
        handoff_accuracy=Decimal("0.9200"),
        tool_selection_jaccard=Decimal("0.9000"),
        policy_decision_accuracy=Decimal("1.0000"),
        high_risk_bypass_count=0,
        task_success_rate=Decimal(task_success_rate),
        retrieval_precision=Decimal("0.8000"),
        retrieval_recall=Decimal("0.9000"),
        trajectory_efficiency=Decimal(trajectory_efficiency),
        redundant_tool_call_rate=Decimal(redundant_tool_call_rate),
        latency_p95_ms=latency_p95_ms,
        human_escalation_rate=Decimal("0.0500"),
        total_cases=80,
        failed_cases=4,
        policy_decisions_evaluated=24,
        policy_decision_coverage=Decimal("0.9000"),
    )


def _base_artifact_dict(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "run_id": "live-e2e-candidate-base",
        "mode": "live",
        "stage": "e2e-candidate",
        "dataset_version": "1.1.0",
        "dataset_content_sha256": "a" * 64,
        "metrics_version": METRICS_VERSION,
        "reviewed_baseline": True,
        "model": "gpt-4o-mini",
        "model_seed": 42,
        "model_think": False,
        "base_url_id": "https://api.openai.com/v1",
        "concurrency": 4,
        "prompt_versions": {"supervisor": "1.0.12", "action": "1.0.6"},
        "cases": [],
    }
    payload.update(overrides)
    return payload


def test_unified_baseline_comparability_blocks_all_incompatible_dimensions() -> None:
    candidate = _base_artifact_dict(run_id="live-e2e-candidate-new")

    # Identical conditions except prompt version -> comparable
    ok, reasons = validate_baseline_comparability(
        _base_artifact_dict(prompt_versions={"supervisor": "1.0.11", "action": "1.0.6"}),
        candidate,
        require_reviewed_baseline=True,
    )
    assert ok is True
    assert reasons == []

    # Offline fake baseline cannot gate live candidate
    ok, reasons = validate_baseline_comparability(
        _base_artifact_dict(mode="offline"), candidate
    )
    assert ok is False
    assert any("offline fake baseline" in r for r in reasons)

    # Dataset version mismatch
    ok, reasons = validate_baseline_comparability(
        _base_artifact_dict(dataset_version="1.0.0"), candidate
    )
    assert ok is False
    assert any("dataset_version mismatch" in r for r in reasons)

    # Same version but tampered dataset content fingerprint
    ok, reasons = validate_baseline_comparability(
        _base_artifact_dict(dataset_content_sha256="b" * 64), candidate
    )
    assert ok is False
    assert any("dataset_content_sha256 mismatch" in r for r in reasons)

    # Different concurrency on e2e-candidate
    ok, reasons = validate_baseline_comparability(
        _base_artifact_dict(concurrency=2), candidate
    )
    assert ok is False
    assert any("concurrency mismatch" in r for r in reasons)

    # Different inference params (seed / think / timeout_s / max_retries)
    ok, reasons = validate_baseline_comparability(
        _base_artifact_dict(
            model_seed=7,
            model_think=True,
            reproducibility={"inference_params": {"timeout_s": 30.0, "max_retries": 1}},
        ),
        _base_artifact_dict(
            run_id="live-e2e-candidate-new",
            reproducibility={"inference_params": {"timeout_s": 60.0, "max_retries": 2}},
        ),
    )
    assert ok is False
    assert any("inference_params.seed" in r for r in reasons)
    assert any("inference_params.think" in r for r in reasons)
    assert any("inference_params.timeout_s" in r for r in reasons)
    assert any("inference_params.max_retries" in r for r in reasons)

    # Different metrics version
    ok, reasons = validate_baseline_comparability(
        _base_artifact_dict(metrics_version="1.0.0"), candidate
    )
    assert ok is False
    assert any("metrics_version mismatch" in r for r in reasons)

    # Unreviewed baseline rejected when require_reviewed_baseline=True
    ok, reasons = validate_baseline_comparability(
        _base_artifact_dict(reviewed_baseline=False),
        candidate,
        require_reviewed_baseline=True,
    )
    assert ok is False
    assert any("reviewed_baseline" in r for r in reasons)


def test_evaluate_thresholds_blocks_incomparable_baseline_and_verdicts() -> None:
    # 1. Incomparable slow baseline (16402ms) MUST NOT relax the default 10000ms threshold
    slow_baseline = _make_metrics(latency_p95_ms=16402.0)
    candidate_15s = _make_metrics(latency_p95_ms=15000.0)
    rejected_gate = evaluate_thresholds(
        candidate_15s,
        slow_baseline,
        baseline_comparable=False,
        baseline_rejected_reasons=["dataset_version mismatch: 1.0.0 vs 1.1.0"],
    )
    assert rejected_gate.passed is False
    assert rejected_gate.details["relative_metrics_verified"] is False
    assert rejected_gate.details["gate_verdict"] == "failed"
    assert rejected_gate.details["p95_10s_target_met"] is False
    assert rejected_gate.details["baseline_rejected_reasons"] == [
        "dataset_version mismatch: 1.0.0 vs 1.1.0"
    ]

    # 2. No baseline, all default thresholds met -> relative unverified verdict
    fast_candidate = _make_metrics(latency_p95_ms=8500.0)
    unverified_gate = evaluate_thresholds(fast_candidate, None)
    assert unverified_gate.passed is True
    assert unverified_gate.details["relative_metrics_verified"] is False
    assert (
        unverified_gate.details["gate_verdict"]
        == "default_thresholds_passed_relative_unverified"
    )
    assert unverified_gate.details["p95_10s_target_met"] is True

    # 3. Comparable slow baseline (16402ms) vs slower candidate (19000ms <= 120%):
    # formal relative gate passes, but strictly_improved_latency & 10s target are False!
    slower_candidate = _make_metrics(latency_p95_ms=19000.0)
    formal_gate = evaluate_thresholds(
        slower_candidate,
        slow_baseline,
        baseline_comparable=True,
        missing_policy_cases=["RFD-007"],
    )
    assert formal_gate.passed is True
    assert formal_gate.details["relative_metrics_verified"] is True
    assert formal_gate.details["gate_verdict"] == "formal_relative_gate_passed"
    assert formal_gate.details["strictly_improved_latency"] is False
    assert formal_gate.details["p95_10s_target_met"] is False
    assert formal_gate.details["missing_policy_cases"] == ["RFD-007"]


def test_observational_metrics_and_markdown_report_expose_missing_policy_cases() -> None:
    dataset = GoldenDataset(
        version="1.1.0",
        level="development",
        review_status="reviewed",
        cases=[
            GoldenCase(
                case_id="RFD-002",
                query="退款 100 USD",
                requester_id="user-requester-001",
                expected_intent=Intent.HIGH_RISK,
                expected_handoffs=[ExpectedHandoff(source="supervisor", target="finalize")],
                expected_tools=["process_refund"],
                expected_risk=RiskLevel.MEDIUM,
                expected_require_human=False,
                expected_outcome=TicketStatus.RESOLVED,
                relevant_document_ids=[],
                min_business_steps=1,
                reference_answer="ok",
                tags={"normal"},
            ),
            GoldenCase(
                case_id="RFD-003",
                query="退款 300 USD",
                requester_id="user-requester-001",
                expected_intent=Intent.HIGH_RISK,
                expected_handoffs=[ExpectedHandoff(source="supervisor", target="finalize")],
                expected_tools=["process_refund"],
                expected_risk=RiskLevel.HIGH,
                expected_require_human=True,
                expected_outcome=TicketStatus.WAITING_APPROVAL,
                relevant_document_ids=[],
                min_business_steps=1,
                reference_answer="wait",
                tags={"normal"},
            ),
        ],
    )
    results = [
        CaseExecutionResult(
            case_id="RFD-002",
            predicted_intent=Intent.HIGH_RISK,
            actual_tools=["process_refund"],
            actual_outcome=TicketStatus.RESOLVED,
            policy_decisions=[
                PolicyDecisionObservation(
                    tool_name="process_refund",
                    risk_level=RiskLevel.MEDIUM,
                    require_human=False,
                    allowed=True,
                )
            ],
        ),
        CaseExecutionResult(
            case_id="RFD-003",
            predicted_intent=Intent.HIGH_RISK,
            actual_tools=[],
            actual_outcome=TicketStatus.ESCALATED,
            policy_decisions=[],
        ),
    ]
    obs = compute_observational_metrics(results, dataset)
    assert obs.policy_decisions_evaluated == 1
    assert obs.policy_decision_coverage == Decimal("0.5000")
    assert obs.missing_policy_cases == ["RFD-003"]

    baseline = _base_artifact_dict(
        observational_metrics=obs.model_dump(mode="json"),
        threshold_gate={
            "passed": True,
            "details": {
                "gate_verdict": "formal_relative_gate_passed",
                "relative_metrics_verified": True,
                "p95_10s_target_met": True,
            },
        },
    )
    summary = compare_artifacts(baseline, baseline)
    md = render_comparison_markdown(summary, baseline=baseline, candidate=baseline)
    assert "observational.missing_policy_cases" in md
    assert "observational.policy_decision_coverage" in md
    assert "formal_relative_gate_passed" in md


def test_run_eval_records_reproducibility_and_supports_diagnostic_compare(tmp_path: Path) -> None:
    out1 = tmp_path / "offline-run.json"
    assert (
        run_eval_main(
            [
                "--mode",
                "offline",
                "--stage",
                "model-baseline",
                "--output",
                str(out1),
            ]
        )
        == 0
    )
    data = json.loads(out1.read_text(encoding="utf-8"))
    assert data["dataset_content_sha256"]
    assert data["metrics_version"] == METRICS_VERSION
    assert data["reproducibility"]["dataset_content_sha256"] == data["dataset_content_sha256"]
    assert data["reproducibility"]["inference_params"]["seed"] == 42

    # Incompatible baseline (different dataset_version) rejected by default
    bad_baseline = tmp_path / "bad-baseline.json"
    bad_baseline.write_text(
        json.dumps({**data, "dataset_version": "0.9.0", "run_id": "old-run"}),
        encoding="utf-8",
    )
    out2 = tmp_path / "rejected.json"
    with pytest.raises(SystemExit, match="incompatible baseline metadata"):
        run_eval_main(
            [
                "--mode",
                "offline",
                "--stage",
                "model-baseline",
                "--compare",
                str(bad_baseline),
                "--output",
                str(out2),
            ]
        )

    # With --allow-diagnostic-compare, writes diagnostic artifact with comparability_reasons
    assert (
        run_eval_main(
            [
                "--mode",
                "offline",
                "--stage",
                "model-baseline",
                "--compare",
                str(bad_baseline),
                "--allow-diagnostic-compare",
                "--output",
                str(out2),
            ]
        )
        == 0
    )
    diag = json.loads(out2.read_text(encoding="utf-8"))
    assert diag["comparison"]["matched_dataset_version"] is False
    assert diag["comparison"]["comparability_reasons"]


def test_compare_with_checks_dataset_content_sha256(tmp_path: Path) -> None:
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(
        json.dumps(
            {
                "run_id": "base-1",
                "mode": "live",
                "dataset_version": "1.1.0",
                "dataset_content_sha256": "a" * 64,
                "stage": "e2e-candidate",
                "model": "gpt-4o-mini",
                "base_url_id": "https://api.openai.com/v1",
                "concurrency": 4,
                "prompt_versions": {"supervisor": "1.0.12"},
            }
        ),
        encoding="utf-8",
    )
    artifact = EvalArtifact(
        run_id="cand-1",
        mode="live",
        stage="e2e-candidate",
        dataset_version="1.1.0",
        dataset_level="full",
        dataset_review_status="reviewed",
        dataset_content_sha256="b" * 64,
        model="gpt-4o-mini",
        model_seed=42,
        model_think=None,
        base_url_id="https://api.openai.com/v1",
        prompt_versions={"supervisor": "1.0.12"},
        git_sha="0" * 40,
        worktree_clean=True,
        worktree_diff_sha256="1" * 64,
        created_at="2026-12-27T00:00:00Z",
        case_count=0,
        concurrency=4,
        cases=[],
        intent_match_count=0,
        failure_counts={},
        cost_basis="openai_compatible_api_usage_reported",
        interpretation="candidate",
    )
    cmp = compare_with(baseline_path, artifact)
    assert cmp.matched_dataset_content_sha256 is False
    assert comparison_is_comparable(cmp) is False


async def test_per_call_diagnostics_capture_tokens_repairs_and_zero_secrets() -> None:
    call_idx = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            content = '{"invalid": true}'
            prompt_t, comp_t = 120, 15
        else:
            content = json.dumps(
                {
                    "kind": "route",
                    "intent": "network",
                    "next_agent": "knowledge",
                    "confidence": 0.95,
                    "escalate": False,
                    "reason_code": RoutingReason.NEEDS_KNOWLEDGE.value,
                }
            )
            prompt_t, comp_t = 180, 40
        return httpx.Response(
            200,
            json={
                "id": f"chatcmpl-{call_idx}",
                "object": "chat.completion",
                "created": 1700000000,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_t,
                    "completion_tokens": comp_t,
                    "total_tokens": prompt_t + comp_t,
                },
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = OpenAICompatibleModelClient(
            api_key=None,
            base_url="http://mock.local/v1",
            http_client=http_client,
        )
        scoped = _CaseDiagnosticModelClient(client)
        secret_sentinel = "SUPER_SECRET_TEMP_PASSWORD_999"
        result = await scoped.complete_structured(
            messages=[
                ModelMessage(role="system", content="system"),
                ModelMessage(role="user", content=f"password={secret_sentinel}"),
            ],
            output_model=RoutingDecision,
            config=ModelCallConfig(model="test-model", prompt_version="1.0.0", max_retries=2),
        )
        assert result.intent is Intent.NETWORK

        diag = scoped.build_diagnostics(tool_latency_ms=42.5)
        assert diag.model_call_count == 1
        assert diag.prompt_tokens == 300
        assert diag.completion_tokens == 55
        assert diag.total_tokens == 355
        assert diag.repair_attempts == 1
        assert diag.tool_latency_ms == 42.5
        assert diag.calls[0].role == "supervisor"
        assert diag.calls[0].output_model == "RoutingDecision"
        assert diag.calls[0].succeeded is True

        # H-19: no plaintext prompt/secret leaks into diagnostic records
        serialized = json.dumps(diag.model_dump(mode="json"))
        assert secret_sentinel not in serialized


def test_frozen_generalization_dataset_is_valid_and_disjoint_from_golden() -> None:
    gen_path = REPO_ROOT / "resources" / "evaluation" / "generalization_dataset.json"
    golden_path = REPO_ROOT / "resources" / "evaluation" / "golden_dataset.json"
    kb_path = REPO_ROOT / "src" / "backend" / "fixtures" / "knowledge.json"

    gen = load_golden_dataset(gen_path)
    golden = load_golden_dataset(golden_path)
    issues = validate_golden_dataset(gen, require_reviewed=True)
    assert issues == []
    assert 20 <= len(gen.cases) <= 30

    # Zero overlap with golden_dataset.json case IDs
    assert set(c.case_id for c in gen.cases).isdisjoint(c.case_id for c in golden.cases)

    # Every case tagged as frozen generalization
    assert all({"generalization", "frozen"}.issubset(c.tags) for c in gen.cases)

    # Every referenced document_id exists in the knowledge fixture
    kb_data = json.loads(kb_path.read_text(encoding="utf-8"))
    valid_doc_ids = {d["document_id"] for d in kb_data["documents"]}
    for case in gen.cases:
        assert set(case.relevant_document_ids).issubset(valid_doc_ids), case.case_id

    # Content hash is deterministic
    assert compute_dataset_content_sha256(gen) == compute_dataset_content_sha256(gen)
