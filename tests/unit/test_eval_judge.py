import pytest
from pydantic import ValidationError

from agents.context import ModelCallConfig
from backend.integrations.model_client import ModelClientError
from eval.judge import VERSION, review_answers
from eval.metrics import quality_summary
from eval.run_eval import DEFAULT_DATASET, load_dataset, main
from eval.schemas import EvalCaseResult, GoldenCase, RetrievedReference, Verdict
from tests.support.fakes.model_client import FakeModelClient


def result(c: GoldenCase) -> EvalCaseResult:
    return EvalCaseResult(
        case_id=c.case_id,
        query=c.query,
        expected_intent=c.expected_intent,
        expected_handoffs=c.expected_handoffs,
        expected_tools=c.expected_tools,
        expected_risk=c.expected_risk,
        expected_require_human=c.expected_require_human,
        expected_outcome=c.expected_outcome,
        expected_relevant_document_ids=c.relevant_document_ids,
        actual_outcome=c.expected_outcome,
        actual_tools=list(c.expected_tools),
        actual_business_steps=c.min_business_steps * 2,
        answer_for_review="密码：dummy-value",
    )


@pytest.mark.asyncio
async def test_review_separates_errors_missing_and_evidence() -> None:
    data = load_dataset(DEFAULT_DATASET)
    rows = [result(c) for c in data.cases[:4]]
    rows[0].answer_for_review = None
    rows[0].error_code = "failed"
    rows[0].actual_business_steps = 1
    rows[3].retrieved_references = [
        RetrievedReference(
            document_id="doc", chunk_id="c", title="title", content_excerpt="evidence", score=1
        )
    ]
    client = FakeModelClient(
        responses=[
            ModelClientError("private"),
            Verdict(correctness=2, completeness=4, faithfulness=None, issue="wrong_fact"),
            Verdict(correctness=4, completeness=4, faithfulness=3, issue="none"),
        ]
    )
    q = quality_summary(rows, data)
    await review_answers(
        rows, data, client, ModelCallConfig(model="judge", prompt_version=VERSION), q
    )
    assert q.successful_efficiency == 0.5 and q.successful_steps_cases == 3
    assert [r.review_status for r in rows] == ["missing", "error", "scored", "scored"]
    assert (q.reviewed, q.errors, q.missing, q.grounded_cases) == (2, 1, 1, 1)
    assert (q.correctness, q.completeness, q.faithfulness) == (3, 4, 3)
    assert "dummy-value" not in rows[2].model_dump_json()
    assert "dummy-value" not in client.calls[1].messages[1].content
    assert "private" not in rows[1].model_dump_json()


def test_judge_bounds_and_offline_guard() -> None:
    with pytest.raises(ValidationError):
        Verdict(correctness=5, completeness=4, faithfulness=None, issue="none")
    with pytest.raises(SystemExit, match="requires live"):
        main(["--judge-model", "judge"])


@pytest.mark.asyncio
async def test_real_adapter_review_roundtrip() -> None:
    import json

    import httpx

    from backend.integrations.model_client import OpenAICompatibleModelClient

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["model"] == "judge"
        assert body["response_format"]["type"] == "json_schema"
        assert "dummy-value" not in body["messages"][1]["content"]
        return httpx.Response(
            200,
            json={
                "id": "test",
                "created": 1,
                "object": "chat.completion",
                "model": "judge",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                dict(
                                    correctness=3,
                                    completeness=2,
                                    faithfulness=None,
                                    issue="omission",
                                )
                            ),
                        },
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
            },
        )

    data = load_dataset(DEFAULT_DATASET)
    row = result(data.cases[0])
    row.actual_tools = ["extra"]
    q = quality_summary([row], data)
    assert q.outcome_match_tool_mismatch == [row.case_id]
    assert q.successful_efficiency is None
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = OpenAICompatibleModelClient(
            api_key=None, base_url="http://localhost/v1", http_client=http
        )
        await review_answers(
            [row], data, client, ModelCallConfig(model="judge", prompt_version=VERSION), q
        )
        assert client.usage_snapshot().total_tokens == 110
    saved = EvalCaseResult.model_validate_json(row.model_dump_json())
    assert saved.verdict and saved.verdict.issue == "omission"
    assert saved.answer_for_review is None
    assert q.correctness == 3 and q.faithfulness is None
