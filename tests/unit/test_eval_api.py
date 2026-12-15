"""Unit tests for Eval API endpoints."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.dependencies import get_session
from backend.db.models import EvalRunRecord
from backend.main import create_app


@pytest.fixture
def mock_eval_run() -> EvalRunRecord:
    return EvalRunRecord(
        run_id="run-test-12345",
        mode="offline",
        dataset_version="1.0.0",
        git_sha="abcdef1234567890abcdef1234567890abcdef12",
        model="fake-model",
        prompt_versions={"supervisor": "1.0.0", "knowledge": "1.0.0"},
        metrics=[
            {
                "name": "intent_accuracy",
                "value": "0.95",
                "unit": "ratio",
            },
            {
                "name": "high_risk_bypass_count",
                "value": "0",
                "unit": "count",
            },
        ],
        created_at=datetime(2026, 9, 20, 12, 0, 0, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_list_eval_runs(mock_eval_run: EvalRunRecord) -> None:
    app = create_app()

    mock_session = AsyncMock(spec=AsyncSession)

    async def override_get_session() -> AsyncIterator[AsyncSession]:
        yield mock_session

    app.dependency_overrides[get_session] = override_get_session

    with (
        patch(
            "backend.api.eval.EvalRunRepository.list_runs",
            new_callable=AsyncMock,
            return_value=[mock_eval_run],
        ),
        patch("backend.api.eval._load_artifact_runs", return_value={}),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/api/eval/runs")

    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["run_id"] == "run-test-12345"
    assert data[0]["mode"] == "offline"
    assert data[0]["dataset_version"] == "1.0.0"
    assert data[0]["git_sha"] == "abcdef1234567890abcdef1234567890abcdef12"


@pytest.mark.asyncio
async def test_get_eval_run_success(mock_eval_run: EvalRunRecord) -> None:
    app = create_app()

    mock_session = AsyncMock(spec=AsyncSession)

    async def override_get_session() -> AsyncIterator[AsyncSession]:
        yield mock_session

    app.dependency_overrides[get_session] = override_get_session

    with patch(
        "backend.api.eval.EvalRunRepository.get_run",
        new_callable=AsyncMock,
        return_value=mock_eval_run,
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/api/eval/runs/run-test-12345")

    assert response.status_code == 200
    data = response.json()
    assert data["run_id"] == "run-test-12345"
    assert data["mode"] == "offline"
    assert data["model"] == "fake-model"
    assert len(data["metrics"]) == 2
    assert data["metrics"][0]["name"] == "intent_accuracy"
    assert float(data["metrics"][0]["value"]) == 0.95
    assert data["metrics"][0]["unit"] == "ratio"


@pytest.mark.asyncio
async def test_get_eval_run_not_found() -> None:
    app = create_app()

    mock_session = AsyncMock(spec=AsyncSession)

    async def override_get_session() -> AsyncIterator[AsyncSession]:
        yield mock_session

    app.dependency_overrides[get_session] = override_get_session

    with (
        patch(
            "backend.api.eval.EvalRunRepository.get_run",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("backend.api.eval._load_artifact_runs", return_value={}),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/api/eval/runs/non-existent-run")

    assert response.status_code == 404
    err = response.json()
    assert err["error"]["code"] == "EVAL_RUN_NOT_FOUND"


@pytest.mark.asyncio
async def test_eval_api_reads_artifacts_and_compares_two_runs() -> None:
    app = create_app()
    mock_session = AsyncMock(spec=AsyncSession)

    async def override_get_session() -> AsyncIterator[AsyncSession]:
        yield mock_session

    app.dependency_overrides[get_session] = override_get_session

    artifact_a = {
        "run_id": "live-e2e-run-a",
        "mode": "live",
        "stage": "e2e-candidate",
        "dataset_version": "1.0.0",
        "dataset_level": "smoke",
        "git_sha": "a" * 40,
        "model": "qwen3:8b",
        "prompt_versions": {"supervisor": "1.0.0"},
        "created_at": "2026-12-14T08:00:00Z",
        "case_count": 2,
        "metrics": {
            "intent_accuracy": "0.5000",
            "policy_decision_accuracy": "1.0000",
            "policy_decisions_evaluated": 1,
            "policy_decision_coverage": "1.0000",
            "task_success_rate": "0.5000",
        },
        "observational_metrics": {
            "version": "1.0.0",
            "write_verification_pass_rate": "1.0000",
            "write_verification_passed_cases": 1,
            "write_verification_expected_cases": 1,
            "write_verification_unknown_cases": 0,
            "unexpected_write_cases": [],
            "duplicate_write_cases": [],
            "human_closure_rate": None,
            "human_closed_tickets": 0,
            "human_escalated_tickets": 0,
            "failure_category_counts": {"routing": 1},
            "policy_decisions_evaluated": 1,
            "policy_decision_coverage": "1.0000",
        },
        "cases": [
            {
                "case_id": "NET-001",
                "expected_intent": "network",
                "expected_outcome": "resolved",
                "actual_outcome": "escalated",
                "expected_tools": ["search_knowledge"],
                "actual_tools": [],
                "tool_outcomes": [],
                "failure_category": "routing",
                "ticket_id": "ticket-net-1",
            },
            {
                "case_id": "PWD-001",
                "expected_intent": "account",
                "expected_outcome": "resolved",
                "actual_outcome": "resolved",
                "expected_tools": ["reset_password"],
                "actual_tools": ["reset_password"],
                "tool_outcomes": ["succeeded"],
                "write_verification": {"status": "verified"},
                "ticket_id": "ticket-pwd-1",
            },
        ],
    }
    artifact_b = {
        **artifact_a,
        "run_id": "live-e2e-run-b",
        "created_at": "2026-12-14T09:00:00Z",
        "metrics": {
            "intent_accuracy": "1.0000",
            "policy_decision_accuracy": "1.0000",
            "policy_decisions_evaluated": 1,
            "policy_decision_coverage": "1.0000",
            "task_success_rate": "1.0000",
        },
        "cases": [
            {
                "case_id": "NET-001",
                "expected_intent": "network",
                "expected_outcome": "resolved",
                "actual_outcome": "resolved",
                "expected_tools": ["search_knowledge"],
                "actual_tools": ["search_knowledge"],
                "tool_outcomes": ["succeeded"],
                "ticket_id": "ticket-net-2",
            },
            artifact_a["cases"][1],
        ],
    }

    with (
        patch(
            "backend.api.eval.EvalRunRepository.list_runs",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "backend.api.eval.EvalRunRepository.get_run",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "backend.api.eval._load_artifact_runs",
            return_value={"live-e2e-run-a": artifact_a, "live-e2e-run-b": artifact_b},
        ),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            detail_res = await client.get("/api/eval/runs/live-e2e-run-a")
            compare_res = await client.get(
                "/api/eval/compare",
                params={
                    "baseline_run_id": "live-e2e-run-a",
                    "candidate_run_id": "live-e2e-run-b",
                },
            )

    assert detail_res.status_code == 200
    detail = detail_res.json()
    assert detail["source"] == "artifact"
    assert detail["policy_decisions_evaluated"] == 1
    assert detail["observational_metrics"]["write_verification_passed_cases"] == 1
    assert len(detail["cases"]) == 2
    assert detail["cases"][0]["failure_category"] == "routing"
    assert detail["cases"][0]["ticket_id"] == "ticket-net-1"

    assert compare_res.status_code == 200
    compared = compare_res.json()
    assert compared["comparable"] is True
    assert [c["case_id"] for c in compared["fixed_cases"]] == ["NET-001"]
    assert compared["regressed_cases"] == []
