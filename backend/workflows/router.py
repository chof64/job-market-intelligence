"""Entry intent router and workflow execution helper."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any, Literal
from uuid import uuid4

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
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


def _chunk_text(content: str | list[Any]) -> str:
    """Extract plain text from a streamed chunk payload (string or content blocks)."""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "".join(parts)


def _tool_names_from_update(update: Any) -> list[str]:
    """Return unique tool names executed in a tools-node update, in order."""
    messages = update.get("messages", []) if isinstance(update, dict) else []
    names: list[str] = []
    for message in messages:
        if isinstance(message, ToolMessage) and message.name and message.name not in names:
            names.append(message.name)
    return names


async def _final_state_fallback(graph: Any, thread_id: str) -> dict[str, Any]:
    """Read the turn result from checkpointed state when no finalize update arrived."""
    try:
        snapshot = graph.get_state({"configurable": {"thread_id": thread_id}})
    except Exception:  # noqa: BLE001 - state fallback must never fail the stream
        return {}
    values = snapshot.values if snapshot is not None else None
    return dict(values) if isinstance(values, dict) else {}


async def _stream_turn_events(
    graph: Any,
    *,
    message: str,
    thread_id: str,
    max_tool_steps: int,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """Yield token/status/complete events for one turn from a live graph stream.

    Consumes the graph's combined messages+updates stream: agent text chunks
    become "token" events (tagged with a per-turn message index so a new
    assistant message replaces preamble text shown earlier), tool execution
    becomes "status" events, and the finalize update becomes the terminal
    "complete" payload. Whole assistant messages flush as a single token when
    their chunks never streamed, so non-streaming models still show progress.
    """
    workflow = route_intent(message)
    msg_index = 0
    saw_chunks_for_message = False
    finalize_result: dict[str, Any] | None = None

    stream = graph.astream(
        _initial_state(message, thread_id, max_tool_steps),
        config={"configurable": {"thread_id": thread_id}},
        stream_mode=["messages", "updates"],
    )
    async for mode, payload in stream:
        if mode == "messages":
            chunk, metadata = payload
            if metadata.get("langgraph_node") != "agent":
                continue
            if isinstance(chunk, AIMessageChunk):
                text = _chunk_text(chunk.content)
                if text:
                    saw_chunks_for_message = True
                    yield ("token", {"text": text, "msg": msg_index})
            elif isinstance(chunk, AIMessage):
                # Whole-message boundary (and the only signal from
                # non-streaming models). Tool-call messages never flush:
                # their preamble must not pose as answer text.
                if not chunk.tool_calls and not saw_chunks_for_message:
                    text = _chunk_text(chunk.content)
                    if text:
                        yield ("token", {"text": text, "msg": msg_index})
                msg_index += 1
                saw_chunks_for_message = False
        elif mode == "updates" and isinstance(payload, dict):
            if "tools" in payload:
                names = _tool_names_from_update(payload["tools"])
                if names:
                    yield (
                        "status",
                        {
                            "message": f"Using {', '.join(names)}…",
                            "tools": names,
                        },
                    )
            if "finalize" in payload and isinstance(payload["finalize"], dict):
                finalize_result = payload["finalize"]

    if finalize_result is None:
        finalize_result = await _final_state_fallback(graph, thread_id)
    yield ("complete", _build_chat_response(workflow, thread_id, finalize_result).model_dump())


async def _pump_turn_events(
    graph: Any,
    event_queue: asyncio.Queue[tuple[str, dict[str, Any]] | None],
    *,
    message: str,
    thread_id: str,
    max_tool_steps: int,
) -> None:
    """Forward live turn events into the queue, then a None end marker."""
    try:
        async for event in _stream_turn_events(
            graph,
            message=message,
            thread_id=thread_id,
            max_tool_steps=max_tool_steps,
        ):
            await event_queue.put(event)
    finally:
        await event_queue.put(None)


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

    Yields "started" first, then "token" deltas and "status" updates as the
    workflow runs, "ping" whenever the turn runs quiet for heartbeat_seconds,
    and finally "complete" with the ChatResponse payload. Heartbeats let
    clients tell slow-but-alive turns apart from stuck ones; the generous
    stream timeout only bounds total worker time for truly stuck work. A None
    timeout disables that safety cap.
    """
    workflow = route_intent(message)
    resolved_thread_id = thread_id or str(uuid4())
    event_queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
    worker = asyncio.create_task(
        _pump_turn_events(
            graph,
            event_queue,
            message=message,
            thread_id=resolved_thread_id,
            max_tool_steps=max_tool_steps,
        )
    )
    try:
        async with asyncio.timeout(stream_timeout_seconds):
            yield ("started", {"thread_id": resolved_thread_id, "workflow": workflow})
            while True:
                # wait_for only cancels the queue getter on timeout, so the
                # worker keeps running and quiet stretches just emit a ping.
                # (Outer-timeout cancellation arrives as CancelledError, which
                # this TimeoutError handler does not swallow.)
                try:
                    item = await asyncio.wait_for(event_queue.get(), timeout=heartbeat_seconds)
                except TimeoutError:
                    yield ("ping", {})
                    continue
                if item is None:
                    break
                yield item
            # Raises the worker's exception as-is when the turn failed.
            await worker
    finally:
        if not worker.done():
            worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
