import json
import time
from collections.abc import Callable, Iterator
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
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


class ChunkedFakeChatModel(FakeChatModel):
    """Fake model that streams text-only replies word by word like a real provider."""

    stream_delay_seconds: float = 0.0

    @property
    def _llm_type(self) -> str:
        return "chunked-fake-chat-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ChunkedFakeChatModel":
        _ = (tools, kwargs)
        return self.model_copy(update={"tools_bound": True})

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        _ = (stop, kwargs)
        self.calls.append({"tools_bound": self.tools_bound, "message_count": len(messages)})
        reply = self.responder(messages, self.tools_bound)
        content = reply.content if isinstance(reply.content, str) else ""
        words = content.split(" ") if content else []
        for index, word in enumerate(words):
            if self.stream_delay_seconds > 0:
                time.sleep(self.stream_delay_seconds)
            piece = word if index == len(words) - 1 else f"{word} "
            if run_manager is not None:
                run_manager.on_llm_new_token(piece)
            yield ChatGenerationChunk(message=AIMessageChunk(content=piece))
        for call_index, tool_call in enumerate(reply.tool_calls or []):
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {
                            "name": tool_call.get("name"),
                            "args": json.dumps(tool_call.get("args", {})),
                            "id": tool_call.get("id"),
                            "index": call_index,
                            "type": "tool_call_chunk",
                        }
                    ],
                )
            )
