import asyncio
import json

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from schemas.chat import MarkdownBlock, OpenUIBlock
from tests.conftest import ChunkedFakeChatModel, FakeChatModel
from workflows.general import build_general_graph
from workflows.general.nodes import (
    DEFAULT_NEXT_PROMPTS,
    SYSTEM_PROMPT,
    TOOL_LIMIT_GUIDANCE,
)
from workflows.general.parser import FALLBACK_REPLY
from workflows.router import run_chat_turn


def test_direct_markdown_response_without_tools_uses_single_call() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        assert tools_bound is True
        assert any(isinstance(msg, HumanMessage) for msg in messages)
        return AIMessage(content="Hello! **No job database** is connected yet.")

    llm = FakeChatModel(responder=responder)
    graph = build_general_graph(llm)

    response = asyncio.run(run_chat_turn(graph, message="Hi there"))

    assert len(llm.calls) == 1
    assert response.workflow == "general"
    assert response.status == "completed"
    assert response.message == "Hello! **No job database** is connected yet."
    assert response.tools_used == []
    assert response.blocks == [
        MarkdownBlock(content="Hello! **No job database** is connected yet.")
    ]
    assert response.next_prompts == DEFAULT_NEXT_PROMPTS


def test_tool_turn_parses_mixed_markdown_openui_and_next_prompts_in_single_pass() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = tools_bound
        tool_messages = [msg for msg in messages if isinstance(msg, ToolMessage)]
        if not tool_messages:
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
        return AIMessage(
            content=(
                "Here is the compensation breakdown:\n\n"
                "```openui\n"
                "root = Stack([cards])\n"
                "cards = SnippetCardBlock([c1, c2])\n"
                'c1 = SnippetCardItem("hr", IconText(Icon("clock", "time"), "neutral", "m", "Hourly", null, false, "horizontal"), BoldText("number", "$65.00"))\n'
                'c2 = SnippetCardItem("yr", IconText(Icon("circle-dollar-sign", "finance"), "neutral", "m", "Annual", null, false, "horizontal"), BoldText("number", "$135,200"))\n'
                "```\n\n"
                "*Assumes 40 hrs/week x 52 weeks/year.*\n\n"
                "```next_prompts\n"
                "- Convert $135,200/year to monthly salary\n"
                "- How do I compare two salary offers?\n"
                "```"
            )
        )

    llm = FakeChatModel(responder=responder)
    graph = build_general_graph(llm)

    response = asyncio.run(run_chat_turn(graph, message="Convert $65/hour"))

    assert len(llm.calls) == 2
    assert response.tools_used == ["convert_salary_period"]
    assert response.message == (
        "Here is the compensation breakdown:\n\n*Assumes 40 hrs/week x 52 weeks/year.*"
    )
    assert [block.type for block in response.blocks] == ["markdown", "openui", "markdown"]
    assert isinstance(response.blocks[1], OpenUIBlock)
    assert response.next_prompts[:2] == [
        "Convert $135,200/year to monthly salary",
        "How do I compare two salary offers?",
    ]


def test_openui_only_reply_produces_single_openui_block() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(
            content=(
                "```openui\n"
                "root = Stack([tbl])\n"
                'tbl = Table([Col("Tool", ["convert_salary_period"], "string")])\n'
                "```"
            )
        )

    llm = FakeChatModel(responder=responder)
    graph = build_general_graph(llm)

    response = asyncio.run(run_chat_turn(graph, message="Show tools table"))

    assert len(response.blocks) == 1
    assert isinstance(response.blocks[0], OpenUIBlock)
    assert response.message == ""
    assert response.next_prompts == DEFAULT_NEXT_PROMPTS


def test_bare_card_openui_response_populates_block_message_and_prompts() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(
            content=(
                "root = Card([hdr, body])\n"
                'hdr = CardHeader("Agent Status", "ready")\n'
                'body = TextContent("Salary tools are active.")\n\n'
                "```next_prompts\n"
                "- What salary tools do you have?\n"
                "- Convert $65/hour to annual salary\n"
                "```"
            )
        )

    llm = FakeChatModel(responder=responder)
    graph = build_general_graph(llm)

    response = asyncio.run(run_chat_turn(graph, message="Status?"))

    assert len(response.blocks) == 1
    assert isinstance(response.blocks[0], OpenUIBlock)
    assert response.blocks[0].content.startswith("root = Card([hdr, body])")
    assert response.message == "**Agent Status** — ready\n\nSalary tools are active."
    assert response.next_prompts[:2] == [
        "What salary tools do you have?",
        "Convert $65/hour to annual salary",
    ]


def test_empty_reply_on_second_turn_uses_fallback_not_turn_one() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = tools_bound
        human_count = sum(1 for msg in messages if isinstance(msg, HumanMessage))
        if human_count == 1:
            return AIMessage(content="Turn 1 unique reply.")
        return AIMessage(content="")

    llm = FakeChatModel(responder=responder)
    graph = build_general_graph(llm)

    turn1 = asyncio.run(run_chat_turn(graph, message="First message"))
    assert turn1.message == "Turn 1 unique reply."

    turn2 = asyncio.run(run_chat_turn(graph, message="Second message", thread_id=turn1.thread_id))
    assert "Turn 1 unique reply." not in turn2.message
    assert turn2.message == FALLBACK_REPLY
    assert turn2.blocks == [MarkdownBlock(content=FALLBACK_REPLY)]


def test_empty_final_after_tools_uses_fallback_not_preamble() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = tools_bound
        tool_messages = [msg for msg in messages if isinstance(msg, ToolMessage)]
        if not tool_messages:
            return AIMessage(
                content="Let me convert that.",
                tool_calls=[
                    {
                        "name": "convert_salary_period",
                        "args": {"amount": 65, "from_period": "hourly", "to_period": "annual"},
                        "id": "call_salary",
                        "type": "tool_call",
                    }
                ],
            )
        return AIMessage(content="")

    llm = FakeChatModel(responder=responder)
    graph = build_general_graph(llm)

    response = asyncio.run(run_chat_turn(graph, message="Convert $65/hour"))

    assert response.tools_used == ["convert_salary_period"]
    assert response.message == FALLBACK_REPLY
    assert response.blocks == [MarkdownBlock(content=FALLBACK_REPLY)]


def test_react_tool_loop_and_multiturn_isolation() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = tools_bound
        turn_messages: list[BaseMessage] = []
        for msg in reversed(messages):
            if isinstance(msg, HumanMessage):
                break
            turn_messages.append(msg)
        turn_tool_messages = [
            msg for msg in reversed(turn_messages) if isinstance(msg, ToolMessage)
        ]

        human_messages = [msg for msg in messages if isinstance(msg, HumanMessage)]
        if len(human_messages) == 1 and not turn_tool_messages:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "convert_salary_period",
                        "args": {
                            "amount": 50,
                            "from_period": "hourly",
                            "to_period": "annual",
                        },
                        "id": "call_salary_hourly",
                        "type": "tool_call",
                    },
                    {
                        "name": "convert_salary_period",
                        "args": {
                            "amount": 8000,
                            "from_period": "monthly",
                            "to_period": "annual",
                        },
                        "id": "call_salary_monthly",
                        "type": "tool_call",
                    },
                ],
            )

        if len(human_messages) == 1 and turn_tool_messages:
            hourly_payload = json.loads(str(turn_tool_messages[0].content))
            monthly_payload = json.loads(str(turn_tool_messages[1].content))
            assert hourly_payload["converted_amount"] == 104000.0
            assert monthly_payload["converted_amount"] == 96000.0
            return AIMessage(content="Converted $50/hr to $104,000/yr and $8,000/mo to $96,000/yr.")

        # Second turn should still have turn 1 history in state.
        assert len(human_messages) == 2
        assert human_messages[0].content == "Convert two salaries?"
        return AIMessage(content="Earlier we converted $50/hr ($104,000/yr) and $8,000/mo.")

    llm = FakeChatModel(responder=responder)
    graph = build_general_graph(llm)

    turn1 = asyncio.run(run_chat_turn(graph, message="Convert two salaries?"))
    assert turn1.tools_used == ["convert_salary_period"]
    assert "$104,000/yr" in turn1.message

    turn2 = asyncio.run(
        run_chat_turn(graph, message="What did I ask earlier?", thread_id=turn1.thread_id)
    )
    assert turn2.thread_id == turn1.thread_id
    assert turn2.tools_used == []
    assert "Earlier we converted" in turn2.message


def test_max_tool_steps_cap_leaves_clean_history() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        human_count = sum(1 for msg in messages if isinstance(msg, HumanMessage))
        if human_count == 1 and tools_bound:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "convert_salary_period",
                        "args": {"amount": 65, "from_period": "hourly", "to_period": "annual"},
                        "id": f"call_{len(messages)}",
                        "type": "tool_call",
                    }
                ],
            )
        if human_count == 1:
            return AIMessage(content="Synthesized answer after reaching step limit.")
        return AIMessage(content="Follow-up works cleanly on the same thread.")

    llm = FakeChatModel(responder=responder)
    graph = build_general_graph(llm)

    turn1 = asyncio.run(run_chat_turn(graph, message="Loop forever", max_tool_steps=1))
    assert turn1.tools_used == ["convert_salary_period"]
    assert turn1.message == "Synthesized answer after reaching step limit."
    assert [call["tools_bound"] for call in llm.calls] == [True, False]

    snapshot = graph.get_state({"configurable": {"thread_id": turn1.thread_id}})
    last_ai = [msg for msg in snapshot.values["messages"] if isinstance(msg, AIMessage)][-1]
    assert not last_ai.tool_calls

    turn2 = asyncio.run(
        run_chat_turn(graph, message="Second turn", thread_id=turn1.thread_id, max_tool_steps=5)
    )
    assert turn2.message == "Follow-up works cleanly on the same thread."


def test_tool_error_is_handled_gracefully() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = tools_bound
        tool_errors = [msg for msg in messages if isinstance(msg, ToolMessage)]
        if not tool_errors:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "convert_salary_period",
                        "args": {"amount": -10, "from_period": "hourly"},
                        "id": "call_bad",
                        "type": "tool_call",
                    }
                ],
            )
        assert "non-negative" in str(tool_errors[-1].content)
        return AIMessage(content="Salary amount must be non-negative.")

    llm = FakeChatModel(responder=responder)
    graph = build_general_graph(llm)

    turn = asyncio.run(run_chat_turn(graph, message="Convert -$10/hr"))
    assert turn.message == "Salary amount must be non-negative."
    assert turn.tools_used == ["convert_salary_period"]
    assert turn.blocks == [MarkdownBlock(content="Salary amount must be non-negative.")]


def test_system_prompt_is_jobs_scoped_with_guardrails() -> None:
    assert "jobs and the job market only" in SYSTEM_PROMPT
    assert "OUT OF SCOPE" in SYSTEM_PROMPT
    assert "politely decline" in SYSTEM_PROMPT
    assert "never invent or fabricate" in SYSTEM_PROMPT
    assert "root = Card(" in SYSTEM_PROMPT
    assert "```next_prompts" in SYSTEM_PROMPT
    assert "When in doubt, omit it" in SYSTEM_PROMPT
    assert "ONLY when a section needs a label" in SYSTEM_PROMPT


def test_default_next_prompts_are_jobs_scoped() -> None:
    assert len(DEFAULT_NEXT_PROMPTS) == 3
    assert all(prompt.strip() for prompt in DEFAULT_NEXT_PROMPTS)
    assert not any("UTC time" in prompt for prompt in DEFAULT_NEXT_PROMPTS)


def test_tool_limit_guidance_reaches_model_when_cap_is_zero() -> None:
    seen: dict[str, bool] = {}

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        assert tools_bound is False
        seen["limit_guidance"] = any(
            isinstance(msg, SystemMessage) and msg.content == TOOL_LIMIT_GUIDANCE
            for msg in messages
        )
        return AIMessage(content="Answered without tools.")

    llm = FakeChatModel(responder=responder)
    graph = build_general_graph(llm)

    response = asyncio.run(run_chat_turn(graph, message="Hi", max_tool_steps=0))

    assert seen["limit_guidance"] is True
    assert response.message == "Answered without tools."
    assert response.tools_used == []


def test_chunked_streaming_model_preserves_tool_routing() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = tools_bound
        if not any(isinstance(msg, ToolMessage) for msg in messages):
            return AIMessage(
                content="Let me convert that.",
                tool_calls=[
                    {
                        "name": "convert_salary_period",
                        "args": {"amount": 65, "from_period": "hourly", "to_period": "annual"},
                        "id": "call_salary",
                        "type": "tool_call",
                    }
                ],
            )
        return AIMessage(content="Converted $65/hr to $135,200/yr.")

    llm = ChunkedFakeChatModel(responder=responder)
    graph = build_general_graph(llm)

    response = asyncio.run(run_chat_turn(graph, message="Convert $65/hour"))

    assert len(llm.calls) == 2
    assert response.tools_used == ["convert_salary_period"]
    assert response.message == "Converted $65/hr to $135,200/yr."


def test_malformed_openui_fence_falls_back_to_markdown_block() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(content=("Summary\n\n```openui\nbroken openui without root\n```"))

    llm = FakeChatModel(responder=responder)
    graph = build_general_graph(llm)

    turn = asyncio.run(run_chat_turn(graph, message="Test malformed"))
    assert turn.blocks == [MarkdownBlock(content="Summary\n\nbroken openui without root")]
    assert turn.next_prompts == DEFAULT_NEXT_PROMPTS


def test_route_general_step_matches_default_max_tool_steps() -> None:
    from workflows.general.edges import route_general_step
    from workflows.general.state import DEFAULT_MAX_TOOL_STEPS

    ai_with_call = AIMessage(
        content="",
        tool_calls=[{"name": "convert_salary_period", "args": {}, "id": "c1"}],
    )
    assert (
        route_general_step({"messages": [ai_with_call], "tool_step_count": DEFAULT_MAX_TOOL_STEPS})
        == "tools"
    )
    assert (
        route_general_step(
            {"messages": [ai_with_call], "tool_step_count": DEFAULT_MAX_TOOL_STEPS + 1}
        )
        == "finalize"
    )
