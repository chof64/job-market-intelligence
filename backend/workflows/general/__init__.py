"""General conversational fallback LangGraph workflow."""

from workflows.general.graph import build_general_graph
from workflows.general.state import GeneralState

__all__ = ["GeneralState", "build_general_graph"]
