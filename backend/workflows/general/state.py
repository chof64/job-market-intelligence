"""Typed graph state definition for the general workflow."""

from typing import Annotated, Any, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages

DEFAULT_MAX_TOOL_STEPS = 3


class GeneralState(TypedDict, total=False):
    """State passed through nodes in the general conversational StateGraph."""

    messages: Annotated[list[AnyMessage], add_messages]
    thread_id: str
    tool_step_count: int
    max_tool_steps: int
    summary: str
    assistant_reply: str
    blocks: list[dict[str, Any]]
    next_prompts: list[str]
    tools_used: list[str]
