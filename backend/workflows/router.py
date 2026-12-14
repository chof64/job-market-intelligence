"""Entry intent router and workflow execution helper."""

import asyncio
from collections.abc import AsyncIterator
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


def _initial_state(message: str, thread_id: str, max_tool_steps: int) -> dict[str, Any]:
    """Build the initial LangGraph state for one user turn."""
    return {
        "messages": [HumanMessage(content=message)],
        "thread_id": thread_id,
        "tool_step_count": 0,
        "max_tool_steps": max_tool_steps,
        "assistant_reply": "",
        "blocks": [],
        "next_prompts": [],
        "tools_used": [],
    }


def _build_chat_response(
    workflow: Literal["general"], thread_id: str, result: dict[str, Any]
) -> ChatResponse:
    """Validate final graph state into a ChatResponse."""
    blocks = _BLOCKS_ADAPTER.validate_python(result.get("blocks", []))
    return ChatResponse(
        thread_id=thread_id,
        workflow=workflow,
        status="completed",
        message=result.get("assistant_reply", ""),
        blocks=blocks,
        next_prompts=list(result.get("next_prompts", [])),
        tools_used=list(result.get("tools_used", [])),
    )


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
            _initial_state(message, resolved_thread_id, max_tool_steps),
            config={"configurable": {"thread_id": resolved_thread_id}},
        ),
        timeout=turn_timeout_seconds,
    )

    return _build_chat_response(workflow, resolved_thread_id, result)


async def run_chat_stream(
    graph: Any,
    *,
    message: str,
    thread_id: str | None = None,
    max_tool_steps: int = 3,
    stream_timeout_seconds: float | None = 300.0,
    heartbeat_seconds: float = 10.0,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """Stream one chat turn as (event, data) tuples with heartbeat liveness.

    Runs a plain chat turn in the background while yielding "started" first,
    "ping" whenever the turn runs quiet for heartbeat_seconds, and finally
    "complete" with the ChatResponse payload. Heartbeats let clients tell
    slow-but-alive turns apart from stuck ones; the generous stream timeout
    only bounds total worker time for truly stuck work. A None timeout
    disables that safety cap.
    """
    workflow = route_intent(message)
    resolved_thread_id = thread_id or str(uuid4())
    worker = asyncio.create_task(
        run_chat_turn(
            graph,
            message=message,
            thread_id=resolved_thread_id,
            max_tool_steps=max_tool_steps,
            turn_timeout_seconds=None,
        )
    )
    try:
        async with asyncio.timeout(stream_timeout_seconds):
            yield ("started", {"thread_id": resolved_thread_id, "workflow": workflow})
            while not worker.done():
                # asyncio.wait (unlike wait_for) leaves the worker running on
                # timeout, so quiet stretches just emit another heartbeat.
                done, _ = await asyncio.wait({worker}, timeout=heartbeat_seconds)
                if not done:
                    yield ("ping", {})
            # Raises the worker's exception as-is when the turn failed.
            yield ("complete", worker.result().model_dump())
    finally:
        if not worker.done():
            worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
