"""OpenAI-compatible chat model factory configured via environment variables."""

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, AnyMessage
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from api.config import Settings

logger = logging.getLogger(__name__)

# Fallback budgets when the graph is built without explicit settings. Mirrors
# Settings.llm_ttft_timeout_seconds / Settings.llm_stream_idle_timeout_seconds.
DEFAULT_TTFT_TIMEOUT_SECONDS = 30.0
DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS = 15.0


class LLMConfigurationError(RuntimeError):
    """Raised when required LLM provider configuration is missing."""


class LLMStreamTimeoutError(TimeoutError):
    """Raised when a streamed provider call is too slow to start or stalls."""


def get_chat_model(settings: Settings | None = None) -> ChatOpenAI:
    """Create a configured OpenAI-compatible ChatOpenAI client."""
    resolved_settings = settings or Settings()
    if not resolved_settings.llm_configured:
        raise LLMConfigurationError(
            "LLM_API_KEY is not configured. Set LLM_API_KEY in backend/.env."
        )

    return ChatOpenAI(
        model=resolved_settings.llm_model,
        api_key=SecretStr(resolved_settings.llm_api_key.strip()),
        base_url=resolved_settings.resolved_llm_base_url,
        temperature=resolved_settings.llm_temperature,
        # Last-resort client backstop only: the streaming wrapper below
        # enforces tighter per-call TTFT/idle budgets first, so this only
        # fires when a single client-level read outlasts both windows.
        timeout=(
            resolved_settings.llm_ttft_timeout_seconds
            + resolved_settings.llm_stream_idle_timeout_seconds
        ),
        max_retries=resolved_settings.llm_max_retries,
    )


async def _next_chunk(
    stream: AsyncIterator[Any],
    timeout_seconds: float | None,
    *,
    phase: str,
) -> Any:
    """Await the next streamed chunk within its budget.

    Raises LLMStreamTimeoutError when the budget expires. Outer cancellation
    (client disconnect, turn cap) and stream exhaustion pass through untouched.
    """
    try:
        if timeout_seconds is None:
            return await stream.__anext__()
        async with asyncio.timeout(timeout_seconds):
            return await stream.__anext__()
    except TimeoutError as exc:
        if timeout_seconds is None:
            raise
        raise LLMStreamTimeoutError(
            f"LLM provider timed out waiting for the {phase} after "
            f"{timeout_seconds:g}s. The model may be warming up or overloaded. "
            "Please retry."
        ) from exc


async def astream_assistant_message(
    llm: BaseChatModel,
    messages: Sequence[AnyMessage],
    *,
    ttft_timeout_seconds: float | None,
    idle_timeout_seconds: float | None,
) -> AIMessage:
    """Stream one model call and accumulate the chunks into a single AIMessage.

    Chunks flow to LangGraph messages-mode subscribers as they arrive, so
    callers streaming the graph observe tokens before the provider finishes.
    The time-to-first-token budget covers connection plus the first chunk;
    the idle budget covers every gap after that. A slow or stuck provider
    fails fast with LLMStreamTimeoutError instead of hanging the turn. A None
    budget disables that guard.
    """
    stream = llm.astream(list(messages))
    accumulated: AIMessageChunk | None = None
    try:
        chunk = await _next_chunk(stream, ttft_timeout_seconds, phase="first token")
        while True:
            if isinstance(chunk, AIMessageChunk):
                accumulated = chunk if accumulated is None else accumulated + chunk
            elif isinstance(chunk, AIMessage):
                # Non-streaming models yield the full message at once.
                return chunk
            chunk = await _next_chunk(stream, idle_timeout_seconds, phase="next token")
    except StopAsyncIteration:
        pass
    finally:
        aclose = getattr(stream, "aclose", None)
        if callable(aclose):
            try:
                await aclose()
            except Exception:
                logger.debug("Stream cleanup failed", exc_info=True)
    if accumulated is None:
        return AIMessage(content="")
    return AIMessage(
        content=accumulated.content,
        tool_calls=list(accumulated.tool_calls or []),
        invalid_tool_calls=list(accumulated.invalid_tool_calls or []),
    )
