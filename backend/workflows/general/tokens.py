"""Token estimation and per-call logging for the general workflow.

Estimates are approximate (character-based, via langchain_core) and exist to
guard spend, not to measure exact provider usage.
"""

import logging
from collections.abc import Sequence
from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, SystemMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.tools import BaseTool

logger = logging.getLogger(__name__)


def estimate_tokens(
    messages: Sequence[AnyMessage],
    *,
    tools: Sequence[BaseTool] | None = None,
) -> int:
    """Approximate the token count of messages, including tool schemas when given."""
    return count_tokens_approximately(list(messages), tools=list(tools) if tools else None)


def prompt_breakdown(
    prompt_messages: Sequence[AnyMessage],
    *,
    tools: Sequence[BaseTool] | None = None,
) -> dict[str, int]:
    """Split a prompt estimate into system / history / current / tools parts.

    Leading SystemMessages (the static prompt plus any injected summary) count
    as system, the last message as current, and everything between as history.
    """
    messages = list(prompt_messages)
    system_count = 0
    while system_count < len(messages) and isinstance(messages[system_count], SystemMessage):
        system_count += 1
    system = messages[:system_count]
    rest = messages[system_count:]
    current = rest[-1:] if rest else []
    history = rest[:-1] if rest else []

    parts = {
        "system": estimate_tokens(system),
        "history": estimate_tokens(history),
        "current": estimate_tokens(current),
    }
    parts_total = parts["system"] + parts["history"] + parts["current"]
    total = estimate_tokens(messages, tools=tools)
    parts["tools"] = total - parts_total
    parts["total"] = total
    return parts


def log_llm_call(
    location: str,
    prompt_messages: Sequence[AnyMessage],
    *,
    tools: Sequence[BaseTool] | None = None,
    response_text: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Log one LLM call's prompt breakdown and output size at debug level."""
    parts = prompt_breakdown(prompt_messages, tools=tools)
    output_tokens = estimate_tokens([AIMessage(content=response_text)]) if response_text else 0
    detail = " ".join(f"{key}={value}" for key, value in (extra or {}).items())
    logger.debug(
        "llm_call location=%s system=%d history=%d current=%d tools=%d total=%d output=%d%s",
        location,
        parts["system"],
        parts["history"],
        parts["current"],
        parts["tools"],
        parts["total"],
        output_tokens,
        f" {detail}" if detail else "",
    )
