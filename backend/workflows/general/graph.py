"""Compiled LangGraph StateGraph for the general conversational workflow."""

from collections.abc import Sequence
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from providers.llm import DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS, DEFAULT_TTFT_TIMEOUT_SECONDS
from tools import GENERAL_TOOLS
from workflows.general.edges import route_general_step
from workflows.general.nodes import (
    create_agent_node,
    create_finalize_node,
    create_tool_node,
)
from workflows.general.state import GeneralState


def build_general_graph(
    llm: BaseChatModel,
    *,
    tools: Sequence[BaseTool] | None = None,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    ttft_timeout_seconds: float | None = DEFAULT_TTFT_TIMEOUT_SECONDS,
    stream_idle_timeout_seconds: float | None = DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS,
) -> Any:
    """Compile the general ReAct-style StateGraph with a checkpointer."""
    active_tools = list(GENERAL_TOOLS if tools is None else tools)
    active_checkpointer = checkpointer or InMemorySaver()

    workflow = StateGraph(GeneralState)
    workflow.add_node(
        "agent",
        create_agent_node(
            llm,
            active_tools,
            ttft_timeout_seconds=ttft_timeout_seconds,
            stream_idle_timeout_seconds=stream_idle_timeout_seconds,
        ),
    )
    workflow.add_node("tools", create_tool_node(active_tools))
    workflow.add_node("finalize", create_finalize_node())

    workflow.add_edge(START, "agent")
    workflow.add_conditional_edges(
        "agent",
        route_general_step,
        {"tools": "tools", "finalize": "finalize"},
    )
    workflow.add_edge("tools", "agent")
    workflow.add_edge("finalize", END)

    return workflow.compile(checkpointer=active_checkpointer)
