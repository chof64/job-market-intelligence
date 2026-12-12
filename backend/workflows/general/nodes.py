"""Node implementations for the general LangGraph workflow."""

import asyncio
import logging
from collections.abc import Callable, Coroutine, Sequence
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.prebuilt import ToolNode

from schemas.chat import GeneralTurnMetadata
from workflows.general.state import GeneralState

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You are the Job Market Intelligence assistant running in an initial test release (v0.1). "
    "No job-posting database or external job feed is connected yet, so never invent or fabricate "
    "job counts, live job postings, or market statistics. "
    "Use your available tools whenever they help answer a question accurately, and respond clearly "
    "and concisely in Markdown."
)

METADATA_SYSTEM_PROMPT = (
    "Keep the chat text as the primary response. Decide whether an optional visual stat_grid "
    "UI block genuinely improves scannability alongside the reply, and extract follow-up prompt "
    "suggestions.\n"
    "Rules:\n"
    "1. Only emit a stat_grid in ui_blocks when structured visual cards clearly help scannability "
    "(such as salary conversions, key numbers, timestamps, or status summaries) explicitly present "
    "in the assistant reply or tool outputs—never invent numbers.\n"
    "2. Return ui_blocks=[] whenever plain chat text is already sufficient.\n"
    "3. Provide 2 to 3 concise, natural next_prompts relevant to the conversation and available "
    "capabilities."
)

DEFAULT_NEXT_PROMPTS = [
    "What tools do you have available?",
    "Convert $65/hour to annual and monthly salary",
    "What is the current UTC time?",
]


def _extract_text_content(content: str | list[Any]) -> str:
    """Normalize string or content-block list message bodies into plain text."""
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


def _extract_current_turn_tools(messages: Sequence[AnyMessage]) -> list[str]:
    """Return unique tool names executed during the latest user turn in order."""
    turn_messages: list[AnyMessage] = []
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            break
        turn_messages.append(message)

    seen: set[str] = set()
    tools_used: list[str] = []
    for message in reversed(turn_messages):
        if isinstance(message, ToolMessage) and message.name and message.name not in seen:
            seen.add(message.name)
            tools_used.append(message.name)
    return tools_used


def _should_generate_ui(tools_used: Sequence[str], assistant_reply: str) -> bool:
    """Decide whether a turn warrants an extra structured-UI/OpenUI pass."""
    if tools_used:
        return True
    return "\n|" in assistant_reply or assistant_reply.lstrip().startswith("|")


def _normalize_next_prompts(candidates: Sequence[str]) -> list[str]:
    """Return 2 to 3 clean, deduplicated next-prompt suggestions."""
    normalized: list[str] = []
    seen: set[str] = set()

    for raw in [*candidates, *DEFAULT_NEXT_PROMPTS]:
        cleaned = " ".join(raw.split()).strip()
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(cleaned)
        if len(normalized) == 3:
            break

    return normalized


def create_agent_node(
    llm: BaseChatModel,
    tools: Sequence[BaseTool],
) -> Callable[[GeneralState], Coroutine[Any, Any, dict[str, Any]]]:
    """Build the agent node that invokes the model with bounded tool access."""
    tool_list = list(tools)
    llm_with_tools = llm.bind_tools(tool_list) if tool_list else llm

    async def agent_node(state: GeneralState) -> dict[str, Any]:
        step_count = state.get("tool_step_count", 0)
        max_steps = state.get("max_tool_steps", 5)
        history = list(state.get("messages", []))
        prompt_messages: list[AnyMessage] = [SystemMessage(content=SYSTEM_PROMPT), *history]

        if tool_list and step_count < max_steps:
            response = await llm_with_tools.ainvoke(prompt_messages)
            if isinstance(response, AIMessage) and response.tool_calls:
                return {
                    "messages": [response],
                    "tool_step_count": step_count + 1,
                }
            return {"messages": [response]}

        # Once max_tool_steps is reached, invoke the unbound model so no unexecuted
        # tool_calls remain in checkpointed message history.
        if tool_list and step_count >= max_steps:
            prompt_messages.append(
                SystemMessage(
                    content=(
                        "Tool step limit reached. Provide a concise final answer using only the "
                        "information gathered so far without calling any more tools."
                    )
                )
            )

        response = await llm.ainvoke(prompt_messages)
        if isinstance(response, AIMessage) and response.tool_calls:
            fallback_text = (
                _extract_text_content(response.content).strip()
                or "I reached the tool step limit while gathering details. Please try refining your question."
            )
            response = AIMessage(content=fallback_text)

        return {"messages": [response]}

    return agent_node


def create_tool_node(tools: Sequence[BaseTool]) -> ToolNode:
    """Create the LangGraph ToolNode with error handling enabled."""
    return ToolNode(list(tools), handle_tool_errors=True)


def create_finalize_node(
    llm: BaseChatModel,
    *,
    metadata_timeout_seconds: float = 10.0,
) -> Callable[[GeneralState], Coroutine[Any, Any, dict[str, Any]]]:
    """Build the response finalizer extracting reply, UI blocks, and next prompts."""

    async def finalize_response(state: GeneralState) -> dict[str, Any]:
        messages = list(state.get("messages", []))
        assistant_reply = ""
        for message in reversed(messages):
            if isinstance(message, HumanMessage):
                break
            if isinstance(message, AIMessage):
                assistant_reply = _extract_text_content(message.content).strip()
                if assistant_reply:
                    break

        if not assistant_reply:
            assistant_reply = "I could not generate a response for that request. Please try again."

        latest_user_message = ""
        for message in reversed(messages):
            if isinstance(message, HumanMessage):
                latest_user_message = _extract_text_content(message.content).strip()
                break

        tools_used = _extract_current_turn_tools(messages)

        metadata = GeneralTurnMetadata()
        if _should_generate_ui(tools_used, assistant_reply):
            try:
                structured_llm = llm.with_structured_output(GeneralTurnMetadata)
                metadata_prompt = [
                    SystemMessage(content=METADATA_SYSTEM_PROMPT),
                    HumanMessage(
                        content=(
                            f"User message: {latest_user_message}\n"
                            f"Tools used this turn: {', '.join(tools_used) if tools_used else 'none'}\n"
                            f"Assistant reply:\n{assistant_reply}"
                        )
                    ),
                ]
                parsed = await asyncio.wait_for(
                    structured_llm.ainvoke(metadata_prompt),
                    timeout=metadata_timeout_seconds,
                )
                if isinstance(parsed, GeneralTurnMetadata):
                    metadata = parsed
                elif isinstance(parsed, dict):
                    metadata = GeneralTurnMetadata.model_validate(parsed)
            except Exception as exc:  # noqa: BLE001 - intentional fallback on timeout or unsupported schema output
                logger.warning("Structured metadata fallback triggered: %s", type(exc).__name__)

        valid_blocks = [block.model_dump() for block in metadata.ui_blocks if block.items]
        next_prompts = _normalize_next_prompts(metadata.next_prompts)

        return {
            "assistant_reply": assistant_reply,
            "ui_blocks": valid_blocks,
            "next_prompts": next_prompts,
            "tools_used": tools_used,
        }

    return finalize_response
