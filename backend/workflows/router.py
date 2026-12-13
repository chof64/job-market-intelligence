"""Entry intent router and workflow execution helper."""

import asyncio
from typing import Any, Literal
from uuid import uuid4

from langchain_core.messages import HumanMessage
from pydantic import TypeAdapter

from schemas.chat import ChatResponse, ResponseBlock

_BLOCKS_ADAPTER = TypeAdapter(list[ResponseBlock])


def route_intent(message: str) -> Literal["general"]:
    """Route incoming messages to the jobs-scoped general catch-all workflow.

    New dedicated workflows plug in here as peers; unmapped messages always
    fall through to "general".
    """
    _ = message
    return "general"


async def run_chat_turn(
    graph: Any,
    *,
    message: str,
    thread_id: str | None = None,
    max_tool_steps: int = 3,
    turn_timeout_seconds: float | None = 55.0,
) -> ChatResponse:
    """Invoke the routed workflow for one user turn and return a validated response."""
    workflow = route_intent(message)
    resolved_thread_id = thread_id or str(uuid4())

    # Worst case is (max_tool_steps + 1) LLM calls; the turn timeout hard-caps
    # the total so the server never keeps spending past the client's deadline.
    # A None timeout disables the cap (for tests and offline tooling).
    result = await asyncio.wait_for(
        graph.ainvoke(
            {
                "messages": [HumanMessage(content=message)],
                "thread_id": resolved_thread_id,
                "tool_step_count": 0,
                "max_tool_steps": max_tool_steps,
                "assistant_reply": "",
                "blocks": [],
                "next_prompts": [],
                "tools_used": [],
            },
            config={"configurable": {"thread_id": resolved_thread_id}},
        ),
        timeout=turn_timeout_seconds,
    )

    blocks = _BLOCKS_ADAPTER.validate_python(result.get("blocks", []))
    return ChatResponse(
        thread_id=resolved_thread_id,
        workflow=workflow,
        status="completed",
        message=result.get("assistant_reply", ""),
        blocks=blocks,
        next_prompts=list(result.get("next_prompts", [])),
        tools_used=list(result.get("tools_used", [])),
    )
