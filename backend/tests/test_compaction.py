"""Tests for conversation compaction: token estimates and the summary node."""

import asyncio
import logging

import pytest
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)

from workflows.general.tokens import estimate_tokens, prompt_breakdown


def test_estimate_tokens_grows_with_content() -> None:
    short = estimate_tokens([HumanMessage(content="hi")])
    long = estimate_tokens([HumanMessage(content="hi " * 500)])
    assert short > 0
    assert long > short * 10


def test_prompt_breakdown_splits_system_history_and_current() -> None:
    prompt = [
        SystemMessage(content="system rules " * 50),
        HumanMessage(content="first question"),
        AIMessage(content="first answer"),
        HumanMessage(content="follow-up"),
    ]
    parts = prompt_breakdown(prompt)
    assert set(parts) == {"system", "history", "current", "tools", "total"}
    assert parts["system"] > 0
    assert parts["history"] > 0
    assert parts["current"] > 0
    assert parts["tools"] == 0
    assert parts["total"] == parts["system"] + parts["history"] + parts["current"]


def test_prompt_breakdown_counts_tool_schemas_and_tool_messages() -> None:
    from tools.compensation import convert_salary_period

    prompt = [
        SystemMessage(content="system"),
        HumanMessage(content="convert $65/hour"),
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "convert_salary_period",
                    "args": {"amount": 65},
                    "id": "call_1",
                    "type": "tool_call",
                }
            ],
        ),
        ToolMessage(content="result payload", tool_call_id="call_1"),
    ]
    without_tools = prompt_breakdown(prompt)
    with_tools = prompt_breakdown(prompt, tools=[convert_salary_period])
    assert with_tools["tools"] > 0
    assert with_tools["total"] == without_tools["total"] + with_tools["tools"]


def test_log_llm_call_emits_token_breakdown(caplog: pytest.LogCaptureFixture) -> None:
    from workflows.general.tokens import log_llm_call

    prompt = [SystemMessage(content="system"), HumanMessage(content="hello")]
    with caplog.at_level(logging.DEBUG, logger="workflows.general.tokens"):
        log_llm_call("agent", prompt, response_text="hi there")
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "agent" in message
    assert "total=" in message
    assert "output=" in message


def _tool_turn(prefix: str, *, question: str = "convert $65/hour") -> list:
    """Build one human + AI tool-call + tool-result turn with stable ids."""
    return [
        HumanMessage(content=question, id=f"{prefix}-human"),
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "convert_salary_period",
                    "args": {"amount": 65},
                    "id": f"{prefix}-call",
                    "type": "tool_call",
                }
            ],
            id=f"{prefix}-ai",
        ),
        ToolMessage(content="annual 135200", tool_call_id=f"{prefix}-call", id=f"{prefix}-tool"),
    ]


def test_split_overflow_keeps_last_turns_at_human_boundaries() -> None:
    from workflows.general.compact import split_overflow

    messages = [
        HumanMessage(content="q1", id="h1"),
        AIMessage(content="a1", id="a1"),
        HumanMessage(content="q2", id="h2"),
        AIMessage(content="a2", id="a2"),
        HumanMessage(content="q3", id="h3"),
        AIMessage(content="a3", id="a3"),
    ]
    overflow, kept = split_overflow(messages, keep_last_turns=2)
    assert [m.id for m in overflow] == ["h1", "a1"]
    assert [m.id for m in kept] == ["h2", "a2", "h3", "a3"]


def test_split_overflow_keeps_tool_pairs_together() -> None:
    from workflows.general.compact import split_overflow

    messages = [
        *_tool_turn("t1"),
        HumanMessage(content="thanks", id="h2"),
        AIMessage(content="done", id="a2"),
    ]
    overflow, kept = split_overflow(messages, keep_last_turns=1)
    assert [m.id for m in kept] == ["h2", "a2"]
    # The whole tool pair leaves together: no orphaned tool_calls remain.
    kept_tool_calls = [
        call["id"] for m in kept if isinstance(m, AIMessage) for call in (m.tool_calls or [])
    ]
    kept_tool_results = {m.tool_call_id for m in kept if isinstance(m, ToolMessage)}
    assert not kept_tool_calls
    assert [m.id for m in overflow] == ["t1-human", "t1-ai", "t1-tool"]
    assert not kept_tool_results


def test_split_overflow_short_history_keeps_everything() -> None:
    from workflows.general.compact import split_overflow

    messages = [HumanMessage(content="q1", id="h1"), AIMessage(content="a1", id="a1")]
    overflow, kept = split_overflow(messages, keep_last_turns=2)
    assert overflow == []
    assert kept == messages


def test_truncate_tool_contents_replaces_only_long_payloads() -> None:
    from workflows.general.compact import truncate_tool_contents

    long_tool = ToolMessage(content="x" * 5000, tool_call_id="c1", id="tool-long")
    short_tool = ToolMessage(content="ok", tool_call_id="c2", id="tool-short")
    replacements = truncate_tool_contents([long_tool, short_tool], max_chars=2000)
    assert len(replacements) == 1
    replacement = replacements[0]
    assert isinstance(replacement, ToolMessage)
    assert replacement.id == "tool-long"
    assert replacement.tool_call_id == "c1"
    assert isinstance(replacement.content, str)
    assert len(replacement.content) <= 2000 + 80
    assert "truncated" in replacement.content


def test_compact_node_noop_under_trigger() -> None:
    from tests.conftest import FakeChatModel
    from workflows.general.compact import create_compact_node

    def responder(messages: list, tools_bound: bool) -> AIMessage:
        raise AssertionError("summarizer must not run under the trigger")

    node = create_compact_node(FakeChatModel(responder=responder), trigger_tokens=8000)
    state = {"messages": [HumanMessage(content="hi", id="h1")], "summary": ""}
    assert asyncio.run(node(state)) == {}


def test_compact_node_summarizes_overflow_and_removes_it() -> None:
    from tests.conftest import FakeChatModel
    from workflows.general.compact import create_compact_node

    seen: dict = {}

    def responder(messages: list, tools_bound: bool) -> AIMessage:
        seen["prompt"] = messages
        return AIMessage(content="User asked about Berlin backend pay.", id="s1")

    node = create_compact_node(
        FakeChatModel(responder=responder),
        trigger_tokens=40,
        keep_last_turns=1,
        summary_max_tokens=1000,
    )
    messages = [
        HumanMessage(content="backend pay Berlin? " + "x" * 300, id="h1"),
        AIMessage(content="brief " + "y" * 300, id="a1"),
        HumanMessage(content="and senior?", id="h2"),
    ]
    result = asyncio.run(node({"messages": messages, "summary": ""}))
    assert result["summary"] == "User asked about Berlin backend pay."
    removals = result["messages"]
    assert [m.id for m in removals if isinstance(m, RemoveMessage)] == ["h1", "a1"]
    # The summarizer saw the overflow content plus the previous summary slot.
    prompt_text = " ".join(m.content for m in seen["prompt"] if isinstance(m.content, str))
    assert "Berlin" in prompt_text


def test_compact_node_extends_existing_summary() -> None:
    from tests.conftest import FakeChatModel
    from workflows.general.compact import create_compact_node

    seen: dict = {}

    def responder(messages: list, tools_bound: bool) -> AIMessage:
        seen["prompt"] = messages
        return AIMessage(content="extended summary", id="s2")

    node = create_compact_node(
        FakeChatModel(responder=responder), trigger_tokens=40, keep_last_turns=1
    )
    messages = [
        HumanMessage(content="q1 " + "x" * 300, id="h1"),
        AIMessage(content="a1 " + "y" * 300, id="a1"),
        HumanMessage(content="q2", id="h2"),
    ]
    result = asyncio.run(node({"messages": messages, "summary": "prior summary here"}))
    assert result["summary"] == "extended summary"
    prompt_text = " ".join(m.content for m in seen["prompt"] if isinstance(m.content, str))
    assert "prior summary here" in prompt_text


def test_compact_node_truncates_oversized_summary_deterministically() -> None:
    from tests.conftest import FakeChatModel
    from workflows.general.compact import create_compact_node

    def responder(messages: list, tools_bound: bool) -> AIMessage:
        return AIMessage(content="s" * 5000, id="s3")

    node = create_compact_node(
        FakeChatModel(responder=responder),
        trigger_tokens=40,
        keep_last_turns=1,
        summary_max_tokens=10,
    )
    messages = [
        HumanMessage(content="q1 " + "x" * 300, id="h1"),
        AIMessage(content="a1 " + "y" * 300, id="a1"),
        HumanMessage(content="q2", id="h2"),
    ]
    result = asyncio.run(node({"messages": messages, "summary": ""}))
    assert len(result["summary"]) <= 10 * 4


def test_compact_node_falls_back_to_hard_trim_when_summarizer_fails() -> None:
    from tests.conftest import FakeChatModel
    from workflows.general.compact import create_compact_node

    def responder(messages: list, tools_bound: bool) -> AIMessage:
        raise RuntimeError("provider down")

    node = create_compact_node(
        FakeChatModel(responder=responder), trigger_tokens=40, keep_last_turns=1
    )
    messages = [
        HumanMessage(content="q1 " + "x" * 300, id="h1"),
        AIMessage(content="a1 " + "y" * 300, id="a1"),
        HumanMessage(content="q2", id="h2"),
    ]
    result = asyncio.run(node({"messages": messages, "summary": "keep me"}))
    # Old summary is preserved and the overflow is still dropped: the turn survives.
    assert result["summary"] == "keep me"
    assert [m.id for m in result["messages"] if isinstance(m, RemoveMessage)] == [
        "h1",
        "a1",
    ]


def test_compact_node_keeps_prior_summary_when_summarizer_returns_empty() -> None:
    from tests.conftest import FakeChatModel
    from workflows.general.compact import create_compact_node

    def responder(messages: list, tools_bound: bool) -> AIMessage:
        return AIMessage(content="   ", id="s0")

    node = create_compact_node(
        FakeChatModel(responder=responder), trigger_tokens=40, keep_last_turns=1
    )
    messages = [
        HumanMessage(content="q1 " + "x" * 300, id="h1"),
        AIMessage(content="a1 " + "y" * 300, id="a1"),
        HumanMessage(content="q2", id="h2"),
    ]
    result = asyncio.run(node({"messages": messages, "summary": "keep me"}))
    # Blank summary must not wipe memory: old summary stays, overflow still trimmed.
    assert result["summary"] == "keep me"
    assert [m.id for m in result["messages"] if isinstance(m, RemoveMessage)] == [
        "h1",
        "a1",
    ]


def test_compact_node_truncates_single_huge_turn_without_overflow() -> None:
    from tests.conftest import FakeChatModel
    from workflows.general.compact import create_compact_node

    def responder(messages: list, tools_bound: bool) -> AIMessage:
        raise AssertionError("no overflow means no summarizer call")

    node = create_compact_node(
        FakeChatModel(responder=responder), trigger_tokens=100, keep_last_turns=2
    )
    tool_msg = ToolMessage(content="p" * 6000, tool_call_id="c1", id="tool-big")
    messages = [
        HumanMessage(content="fetch this", id="h1"),
        AIMessage(
            content="",
            tool_calls=[{"name": "fetch_pages", "args": {}, "id": "c1", "type": "tool_call"}],
            id="a1",
        ),
        tool_msg,
    ]
    result = asyncio.run(node({"messages": messages, "summary": ""}))
    assert result["summary"] == ""
    replacements = result["messages"]
    assert len(replacements) == 1
    assert isinstance(replacements[0], ToolMessage)
    assert replacements[0].id == "tool-big"
    assert isinstance(replacements[0].content, str)
    assert len(replacements[0].content) < 6000


def test_compact_node_disabled_is_noop() -> None:
    from tests.conftest import FakeChatModel
    from workflows.general.compact import create_compact_node

    def responder(messages: list, tools_bound: bool) -> AIMessage:
        raise AssertionError("disabled compaction must not call the model")

    node = create_compact_node(FakeChatModel(responder=responder), enabled=False, trigger_tokens=1)
    messages = [HumanMessage(content="q1 " + "x" * 500, id="h1")]
    assert asyncio.run(node({"messages": messages, "summary": ""})) == {}


def _is_summary_prompt(messages: list) -> bool:
    from workflows.general.compact import SUMMARY_INSTRUCTIONS

    return bool(
        messages
        and isinstance(messages[0], SystemMessage)
        and messages[0].content == SUMMARY_INSTRUCTIONS
    )


def test_short_thread_never_compacts() -> None:
    from tests.conftest import FakeChatModel
    from workflows.general import build_general_graph
    from workflows.router import run_chat_turn

    def responder(messages: list, tools_bound: bool) -> AIMessage:
        assert not _is_summary_prompt(messages), "short thread must not summarize"
        return AIMessage(content="short reply")

    graph = build_general_graph(FakeChatModel(responder=responder), tools=[])
    turn1 = asyncio.run(run_chat_turn(graph, message="hello"))
    turn2 = asyncio.run(run_chat_turn(graph, message="thanks", thread_id=turn1.thread_id))
    assert turn2.message == "short reply"
    snapshot = graph.get_state({"configurable": {"thread_id": turn1.thread_id}})
    assert snapshot.values.get("summary", "") == ""
    # Nothing removed: 2 user + 2 assistant messages retained verbatim.
    assert len(snapshot.values["messages"]) == 4


def test_long_thread_compacts_and_stays_bounded() -> None:
    from tests.conftest import FakeChatModel
    from workflows.general import build_general_graph
    from workflows.general.tokens import estimate_tokens
    from workflows.router import run_chat_turn

    agent_prompts: list = []

    def responder(messages: list, tools_bound: bool) -> AIMessage:
        if _is_summary_prompt(messages):
            return AIMessage(content="User discussed Berlin backend salaries.")
        agent_prompts.append(messages)
        last_human = next(m for m in reversed(messages) if isinstance(m, HumanMessage))
        content = last_human.content if isinstance(last_human.content, str) else ""
        return AIMessage(content=f"Reply to: {content[:40]}")

    graph = build_general_graph(
        FakeChatModel(responder=responder),
        tools=[],
        compaction_trigger_tokens=200,
        compaction_keep_last_turns=1,
        compaction_max_messages=100,
    )
    thread_id: str | None = None
    for turn in range(8):
        # ~150 tokens per user turn; uncompacted history would reach ~2.4k.
        response = asyncio.run(
            run_chat_turn(
                graph,
                message=f"question {turn} " + "about pay " * 60,
                thread_id=thread_id,
            )
        )
        thread_id = response.thread_id
        assert response.message.startswith("Reply to: question")

    assert thread_id is not None
    snapshot = graph.get_state({"configurable": {"thread_id": thread_id}})
    values = snapshot.values
    assert values.get("summary") == "User discussed Berlin backend salaries."
    # Bounded: kept tail only, far below the ~2.4k uncompacted size.
    assert estimate_tokens(values["messages"]) < 1000
    # Late turns still see the summary plus the verbatim tail.
    summary_seen = [
        m
        for prompt in agent_prompts[-2:]
        for m in prompt
        if isinstance(m, SystemMessage) and "Berlin backend" in m.content
    ]
    assert summary_seen


def test_compaction_keeps_tool_pairs_intact_end_to_end() -> None:
    from tests.conftest import FakeChatModel
    from tools.compensation import convert_salary_period
    from workflows.general import build_general_graph
    from workflows.router import run_chat_turn

    counter = 0

    def responder(messages: list, tools_bound: bool) -> AIMessage:
        nonlocal counter
        if _is_summary_prompt(messages):
            return AIMessage(content="User ran salary conversions.")
        latest_human = max(index for index, m in enumerate(messages) if isinstance(m, HumanMessage))
        tail = messages[latest_human:]
        if any(isinstance(m, ToolMessage) for m in tail):
            return AIMessage(content="Converted. " + "z" * 300)
        counter += 1
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "convert_salary_period",
                    "args": {"amount": 65, "from_period": "hourly", "to_period": "annual"},
                    "id": f"call-{counter}",
                    "type": "tool_call",
                }
            ],
        )

    graph = build_general_graph(
        FakeChatModel(responder=responder),
        tools=[convert_salary_period],
        compaction_trigger_tokens=150,
        compaction_keep_last_turns=1,
        compaction_max_messages=100,
    )
    thread_id: str | None = None
    for _ in range(3):
        response = asyncio.run(
            run_chat_turn(graph, message="convert it " + "w" * 200, thread_id=thread_id)
        )
        thread_id = response.thread_id
        assert response.tools_used == ["convert_salary_period"]

    assert thread_id is not None
    snapshot = graph.get_state({"configurable": {"thread_id": thread_id}})
    kept = snapshot.values["messages"]
    assert snapshot.values.get("summary") == "User ran salary conversions."
    # Highest-risk invariant: no orphaned tool calls or results survive.
    call_ids = {
        call["id"] for m in kept if isinstance(m, AIMessage) for call in (m.tool_calls or [])
    }
    result_ids = {m.tool_call_id for m in kept if isinstance(m, ToolMessage)}
    assert call_ids == result_ids
    assert call_ids, "expected at least one retained tool pair"
