import asyncio
import time
from collections.abc import Iterator
from typing import Any

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGenerationChunk
from pytest import MonkeyPatch

from api.config import Settings
from providers.llm import (
    DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS,
    DEFAULT_TTFT_TIMEOUT_SECONDS,
    LLMStreamTimeoutError,
    astream_assistant_message,
)
from tests.conftest import ChunkedFakeChatModel, FakeChatModel


def test_provider_default_budgets_mirror_settings(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_TTFT_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("LLM_STREAM_IDLE_TIMEOUT_SECONDS", raising=False)
    settings = Settings()
    assert DEFAULT_TTFT_TIMEOUT_SECONDS == settings.llm_ttft_timeout_seconds == 30.0
    assert DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS == settings.llm_stream_idle_timeout_seconds == 15.0


def test_slow_but_steady_stream_accumulates() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(content="one two three")

    llm = ChunkedFakeChatModel(responder=responder, stream_delay_seconds=0.02)
    message = asyncio.run(
        astream_assistant_message(
            llm,
            [HumanMessage(content="Hi")],
            ttft_timeout_seconds=1.0,
            idle_timeout_seconds=0.5,
        )
    )

    assert message.content == "one two three"
    assert message.tool_calls == []


def test_first_token_timeout_fails_fast() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(content="Too slow to matter.")

    llm = ChunkedFakeChatModel(responder=responder, stream_delay_seconds=0.2)
    started = time.monotonic()
    with pytest.raises(LLMStreamTimeoutError, match="first token"):
        asyncio.run(
            astream_assistant_message(
                llm,
                [HumanMessage(content="Hi")],
                ttft_timeout_seconds=0.05,
                idle_timeout_seconds=5.0,
            )
        )
    assert time.monotonic() - started < 1.0


def test_idle_stall_after_first_token_fails_fast() -> None:
    class StallAfterFirstChunk(ChunkedFakeChatModel):
        """Fake model that yields one chunk fast, then stalls mid-stream."""

        @property
        def _llm_type(self) -> str:
            return "stall-after-first"

        def _stream(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> Iterator[ChatGenerationChunk]:
            chunks = super()._stream(messages, stop, run_manager, **kwargs)
            yield next(chunks)
            time.sleep(0.3)
            yield from chunks

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(content="first second third")

    llm = StallAfterFirstChunk(responder=responder)
    started = time.monotonic()
    with pytest.raises(LLMStreamTimeoutError, match="next token"):
        asyncio.run(
            astream_assistant_message(
                llm,
                [HumanMessage(content="Hi")],
                ttft_timeout_seconds=5.0,
                idle_timeout_seconds=0.05,
            )
        )
    assert time.monotonic() - started < 1.0


def test_none_budgets_disable_guards() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(content="slow one slow two")

    llm = ChunkedFakeChatModel(responder=responder, stream_delay_seconds=0.1)
    message = asyncio.run(
        astream_assistant_message(
            llm,
            [HumanMessage(content="Hi")],
            ttft_timeout_seconds=None,
            idle_timeout_seconds=None,
        )
    )

    assert message.content == "slow one slow two"


def test_non_streaming_model_returns_whole_message_with_tool_calls() -> None:
    tool_call = {
        "name": "convert_salary_period",
        "args": {"amount": 65, "from_period": "hourly", "to_period": "annual"},
        "id": "call_1",
        "type": "tool_call",
    }

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(content="Let me check.", tool_calls=[tool_call])

    message = asyncio.run(
        astream_assistant_message(
            FakeChatModel(responder=responder),
            [HumanMessage(content="Hi")],
            ttft_timeout_seconds=5.0,
            idle_timeout_seconds=5.0,
        )
    )

    assert message.content == "Let me check."
    assert message.tool_calls == [tool_call]


def test_tool_calls_preserved_from_chunks() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "convert_salary_period",
                    "args": {"amount": 65, "from_period": "hourly", "to_period": "annual"},
                    "id": "call_salary",
                    "type": "tool_call",
                }
            ],
        )

    message = asyncio.run(
        astream_assistant_message(
            ChunkedFakeChatModel(responder=responder),
            [HumanMessage(content="Hi")],
            ttft_timeout_seconds=5.0,
            idle_timeout_seconds=5.0,
        )
    )

    assert message.tool_calls == [
        {
            "name": "convert_salary_period",
            "args": {"amount": 65, "from_period": "hourly", "to_period": "annual"},
            "id": "call_salary",
            "type": "tool_call",
        }
    ]


def test_empty_stream_returns_empty_message() -> None:
    async def _empty_stream(*args: Any, **kwargs: Any) -> Any:
        _ = (args, kwargs)
        return
        yield

    class EmptyStreamModel:
        """Stub whose stream ends immediately without yielding any chunk."""

        def astream(self, *args: Any, **kwargs: Any) -> Any:
            return _empty_stream(*args, **kwargs)

    message = asyncio.run(
        astream_assistant_message(
            EmptyStreamModel(),  # type: ignore[arg-type]
            [HumanMessage(content="Hi")],
            ttft_timeout_seconds=5.0,
            idle_timeout_seconds=5.0,
        )
    )

    assert message.content == ""
    assert message.tool_calls == []
