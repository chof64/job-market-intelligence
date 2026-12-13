from collections.abc import Callable
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field


class FakeChatModel(BaseChatModel):
    """Deterministic in-memory chat model for testing LangGraph tool loops."""

    responder: Callable[[list[BaseMessage], bool], AIMessage]
    tools_bound: bool = False
    calls: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "fake-chat-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "FakeChatModel":
        _ = (tools, kwargs)
        return self.model_copy(update={"tools_bound": True})

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        _ = (stop, run_manager, kwargs)
        self.calls.append({"tools_bound": self.tools_bound, "message_count": len(messages)})
        reply = self.responder(messages, self.tools_bound)
        return ChatResult(generations=[ChatGeneration(message=reply)])
