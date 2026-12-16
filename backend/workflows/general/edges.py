"""Conditional edge routing for the general workflow."""

from typing import Literal

from langchain_core.messages import AIMessage

from workflows.general.state import DEFAULT_MAX_TOOL_STEPS, GeneralState


def route_general_step(state: GeneralState) -> Literal["tools", "finalize"]:
    """Route to tool execution when tool calls are pending within step limits."""
    messages = state.get("messages", [])
    if not messages:
        return "finalize"

    last_message = messages[-1]
    if not isinstance(last_message, AIMessage):
        return "finalize"

    step_count = state.get("tool_step_count", 0)
    max_steps = state.get("max_tool_steps", DEFAULT_MAX_TOOL_STEPS)
    if last_message.tool_calls and step_count <= max_steps:
        return "tools"

    return "finalize"
