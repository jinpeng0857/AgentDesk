"""Supervisor role: classify the ticket, choose the next role, or finalize.

The Supervisor never calls, names or executes a tool, and never assigns risk,
authorization or operation identifiers. Tool schemas are therefore never placed
in its prompts.
"""

from __future__ import annotations

import json

from agents.context import ModelCallConfig, ModelClient, ModelMessage
from agents.schemas import (
    FinalResponse,
    RoutingDecision,
    SupervisorOutput,
    TicketState,
)

MAX_REF_EXCERPT_CHARS = 350
MAX_TOOL_RESULT_CHARS = 800
MAX_RENDERED_CONTEXT_CHARS = 4500


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def render_verified_context(state: TicketState) -> str:
    """Render only executed results within a deterministic character budget."""

    def safe_mapping(value: object) -> object:
        if isinstance(value, dict):
            return {
                key: safe_mapping(item)
                for key, item in value.items()
                if not any(
                    marker in key.lower()
                    for marker in ("password", "secret", "token", "api_key", "card")
                )
            }
        if isinstance(value, list):
            return [safe_mapping(item) for item in value]
        return value

    lines = [f"User request: {state['user_query']}"]
    if state["intent"] is not None:
        lines.append(f"Classified intent: {state['intent']}")
    if state["knowledge_refs"]:
        lines.append("Retrieved references:")
        lines.extend(
            f"- {ref.document_id}#{ref.chunk_id} ({ref.title}): "
            f"{_truncate(ref.content_excerpt, MAX_REF_EXCERPT_CHARS)}"
            for ref in state["knowledge_refs"]
        )
    else:
        lines.append("Retrieved references: none")
    if state["tool_results"]:
        lines.append("Executed tool outcomes:")
        for result in state["tool_results"]:
            payload = ""
            if result.data is not None:
                serialized = json.dumps(
                    safe_mapping(result.data.model_dump(mode="json")),
                    ensure_ascii=False,
                    sort_keys=True,
                )
                payload = " | verified result: " + _truncate(
                    serialized, MAX_TOOL_RESULT_CHARS
                )
            lines.append(
                f"- {result.tool_name}: {result.outcome}"
                + (f" ({result.error_code})" if result.error_code else "")
                + payload
            )
    else:
        lines.append("Executed tool outcomes: none")
    risk_decision = state.get("risk_decision")
    if risk_decision is not None:
        lines.append(
            f"Policy decision: allowed={risk_decision.allowed}; "
            f"risk={risk_decision.risk_level}; "
            f"require_human={risk_decision.require_human}; "
            f"reason={risk_decision.reason_code}"
        )
    rendered = "\n".join(lines)
    if len(rendered) <= MAX_RENDERED_CONTEXT_CHARS:
        return rendered
    # Preserve the header and tail (most recent tool outcomes & policy decision)
    # when trimming long multi-turn contexts.
    head_budget = MAX_RENDERED_CONTEXT_CHARS // 2
    marker = "\n...[truncated]...\n"
    tail_budget = MAX_RENDERED_CONTEXT_CHARS - head_budget - len(marker)
    return rendered[:head_budget].rstrip() + marker + rendered[-tail_budget:].lstrip()


async def run_supervisor(
    *,
    state: TicketState,
    system_prompt: str,
    model_client: ModelClient,
    config: ModelCallConfig,
) -> SupervisorOutput:
    """Classify the ticket and choose the next permitted role."""
    messages = [
        ModelMessage(role="system", content=system_prompt),
        ModelMessage(role="user", content=render_verified_context(state)),
    ]
    return await model_client.complete_structured(
        messages=messages,
        output_model=RoutingDecision,
        config=config,
    )


async def finalize_ticket(
    *,
    state: TicketState,
    system_prompt: str,
    model_client: ModelClient,
    config: ModelCallConfig,
) -> SupervisorOutput:
    """Summarize verified results into the user-facing response."""
    messages = [
        ModelMessage(role="system", content=system_prompt),
        ModelMessage(role="user", content=render_verified_context(state)),
    ]
    return await model_client.complete_structured(
        messages=messages,
        output_model=FinalResponse,
        config=config,
    )
