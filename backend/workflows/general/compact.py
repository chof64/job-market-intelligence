"""Conversation compaction: rolling summary plus pair-safe history trimming.

When stored history outgrows the trigger, the compact node folds the oldest
turns into a rolling summary kept in state and drops them from checkpointed
messages, so later turns resend the summary instead of raw history. Cuts land
on human-message boundaries, which keeps AI tool-call / tool-result pairs
intact. Oversized tool payloads in the kept tail are truncated in place.
Summarizer failures degrade to a deterministic hard trim: compaction never
fails a turn.
"""

import logging
from collections.abc import Callable, Coroutine, Sequence
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)

from providers.llm import (
    DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS,
    DEFAULT_TTFT_TIMEOUT_SECONDS,
    astream_assistant_message,
)
from workflows.general.nodes import extract_text_content
from workflows.general.state import GeneralState
from workflows.general.tokens import estimate_tokens, log_llm_call

logger = logging.getLogger(__name__)

DEFAULT_COMPACTION_ENABLED = True
DEFAULT_COMPACTION_TRIGGER_TOKENS = 8000
DEFAULT_COMPACTION_KEEP_LAST_TURNS = 2
DEFAULT_COMPACTION_SUMMARY_MAX_TOKENS = 1000
DEFAULT_COMPACTION_MAX_MESSAGES = 24

# Retained tool payloads are cut to this many characters (in summary input and
# in checkpointed history) so one fetch cannot dominate the budget.
TOOL_CONTENT_MAX_CHARS = 2000

SUMMARY_INSTRUCTIONS = (
    "You compress chat history for a job-market assistant. Fold the new "
    "messages into the previous summary (or start one when there is none). "
    "Keep: the user's stated constraints (role, location, seniority, work "
    "mode, currency), key numbers with their sample sizes and confidence "
    "tags, decisions made, open questions, and the current topic. Drop: "
    "greetings, prose style, and superseded tool output. Reply with plain "
    "prose only, no OpenUI components."
)


def split_overflow(
    messages: Sequence[AnyMessage], keep_last_turns: int
) -> tuple[list[AnyMessage], list[AnyMessage]]:
    """Split history into (overflow, kept) at a human-message boundary.

    The kept tail starts at the k-th most recent user turn; everything before
    it is overflow. Short histories keep everything (empty overflow).
    """
    ordered = list(messages)
    keep = max(1, keep_last_turns)
    human_indices = [
        index for index, message in enumerate(ordered) if isinstance(message, HumanMessage)
    ]
    if len(human_indices) <= keep:
        return [], ordered
    cut = human_indices[-keep]
    return ordered[:cut], ordered[cut:]


def truncate_tool_contents(
    messages: Sequence[AnyMessage], max_chars: int = TOOL_CONTENT_MAX_CHARS
) -> list[ToolMessage]:
    """Return same-id replacements for tool messages over max_chars.

    LangGraph replaces checkpointed messages by id, so returning these in a
    node's messages update shrinks history without orphaning tool calls.
    """
    replacements: list[ToolMessage] = []
    for message in messages:
        if (
            isinstance(message, ToolMessage)
            and isinstance(message.content, str)
            and len(message.content) > max_chars
        ):
            replacements.append(
                message.model_copy(
                    update={
                        "content": (
                            message.content[:max_chars]
                            + f"\n[truncated: showing first {max_chars} of "
                            f"{len(message.content)} chars]"
                        )
                    }
                )
            )
    return replacements


def _render_transcript(messages: Sequence[AnyMessage]) -> str:
    """Render messages as compact speaker lines for the summarizer."""
    lines: list[str] = []
    for message in messages:
        text = extract_text_content(message.content)
        if isinstance(message, HumanMessage):
            lines.append(f"User: {text}")
        elif isinstance(message, AIMessage):
            if text:
                lines.append(f"Assistant: {text}")
            for call in message.tool_calls or []:
                lines.append(f"Assistant called {call.get('name')} with {call.get('args')}")
            for call in message.invalid_tool_calls or []:
                lines.append(f"Assistant made a malformed tool call ({call.get('name')}).")
        elif isinstance(message, ToolMessage):
            snippet = text[:TOOL_CONTENT_MAX_CHARS]
            lines.append(f"Tool {message.name or 'result'}: {snippet}")
    return "\n".join(lines)


def create_compact_node(
    llm: BaseChatModel,
    *,
    enabled: bool = DEFAULT_COMPACTION_ENABLED,
    trigger_tokens: int = DEFAULT_COMPACTION_TRIGGER_TOKENS,
    keep_last_turns: int = DEFAULT_COMPACTION_KEEP_LAST_TURNS,
    summary_max_tokens: int = DEFAULT_COMPACTION_SUMMARY_MAX_TOKENS,
    max_messages: int = DEFAULT_COMPACTION_MAX_MESSAGES,
    ttft_timeout_seconds: float | None = DEFAULT_TTFT_TIMEOUT_SECONDS,
    stream_idle_timeout_seconds: float | None = DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS,
) -> Callable[[GeneralState], Coroutine[Any, Any, dict[str, Any]]]:
    """Build the compaction node that summarizes overflow ahead of the agent."""
    max_summary_chars = max(1, summary_max_tokens) * 4

    async def compact_node(state: GeneralState) -> dict[str, Any]:
        if not enabled:
            return {}
        messages = list(state.get("messages", []))
        if not messages:
            return {}
        summary = state.get("summary", "") or ""
        history_tokens = estimate_tokens(messages)
        if history_tokens <= trigger_tokens and len(messages) <= max_messages:
            return {}

        overflow, kept = split_overflow(messages, keep_last_turns)
        updates: list[AnyMessage] = []
        new_summary = summary
        removable = [message for message in overflow if message.id is not None]
        if overflow and len(removable) == len(overflow):
            try:
                fresh = await _summarize_overflow(
                    llm,
                    summary,
                    overflow,
                    summary_max_tokens,
                    ttft_timeout_seconds=ttft_timeout_seconds,
                    stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                )
                if fresh:
                    new_summary = fresh[:max_summary_chars]
                else:
                    logger.warning(
                        "Compaction summarizer returned empty text; keeping prior summary"
                    )
            except Exception:
                logger.warning(
                    "Compaction summarizer failed; hard-trimming %d messages",
                    len(overflow),
                    exc_info=True,
                )
            updates.extend(RemoveMessage(id=message.id) for message in removable)  # type: ignore[arg-type]
        elif overflow:
            logger.warning(
                "Compaction skipped: %d of %d overflow messages lack ids",
                len(overflow) - len(removable),
                len(overflow),
            )

        if estimate_tokens(kept) > trigger_tokens:
            updates.extend(truncate_tool_contents(kept))

        if not updates and new_summary == summary:
            return {}
        logger.info(
            "Compacted thread %s: removed=%d summary_chars=%d tokens_before=%d",
            state.get("thread_id", "?"),
            sum(isinstance(update, RemoveMessage) for update in updates),
            len(new_summary),
            history_tokens,
        )
        return {"summary": new_summary, "messages": updates}

    return compact_node


async def _summarize_overflow(
    llm: BaseChatModel,
    previous_summary: str,
    overflow: Sequence[AnyMessage],
    summary_max_tokens: int,
    *,
    ttft_timeout_seconds: float | None,
    stream_idle_timeout_seconds: float | None,
) -> str:
    """Fold overflow messages into the rolling summary via one model call."""
    word_budget = max(1, summary_max_tokens) * 3 // 4
    prompt_messages: list[AnyMessage] = [
        SystemMessage(content=SUMMARY_INSTRUCTIONS),
        HumanMessage(
            content=(
                f"Previous summary:\n{previous_summary or '(none)'}\n\n"
                f"New messages to fold in (reply in at most ~{word_budget} words):\n"
                f"{_render_transcript(overflow)}"
            )
        ),
    ]
    response = await astream_assistant_message(
        llm,
        prompt_messages,
        ttft_timeout_seconds=ttft_timeout_seconds,
        idle_timeout_seconds=stream_idle_timeout_seconds,
    )
    summary_text = extract_text_content(response.content).strip()
    log_llm_call("compact", prompt_messages, response_text=summary_text)
    return summary_text
