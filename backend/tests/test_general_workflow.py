import asyncio
import inspect
import json
from collections.abc import Callable
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from pydantic import Field

from schemas.chat import GeneralTurnMetadata, UIBlock, UIStatItem
from workflows.general import build_general_graph
from workflows.general.nodes import DEFAULT_NEXT_PROMPTS
from workflows.router import run_chat_turn


class FakeChatModel(BaseChatModel):
    """Deterministic in-memory chat model for testing LangGraph tool loops."""

    responder: Callable[[list[BaseMessage], bool], AIMessage]
    structured_responder: Callable[[list[BaseMessage]], Any] | None = None
    tools_bound: bool = False
    calls: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "fake-chat-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "FakeChatModel":
        _ = (tools, kwargs)
        return self.model_copy(update={"tools_bound": True})

    def with_structured_output(self, schema: Any, **kwargs: Any) -> Any:
        _ = (schema, kwargs)
        if self.structured_responder is None:
            raise RuntimeError("Structured output is not configured for this fake model.")
        if inspect.iscoroutinefunction(self.structured_responder):
            return RunnableLambda(lambda _msgs: None, afunc=self.structured_responder)
        return RunnableLambda(self.structured_responder)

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


def test_direct_response_without_tools_skips_ui_pass() -> None:
    structured_calls = 0

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        assert tools_bound is True
        assert any(isinstance(msg, HumanMessage) for msg in messages)
        return AIMessage(content="Hello! No job database is connected yet.")

    def structured(messages: list[BaseMessage]) -> GeneralTurnMetadata:
        _ = messages
        nonlocal structured_calls
        structured_calls += 1
        return GeneralTurnMetadata(
            ui_blocks=[
                UIBlock(
                    type="stat_grid",
                    title="Agent Status",
                    items=[UIStatItem(label="Database", value="Not connected")],
                )
            ],
            next_prompts=["Custom prompt"],
        )

    llm = FakeChatModel(responder=responder, structured_responder=structured)
    graph = build_general_graph(llm)

    response = asyncio.run(run_chat_turn(graph, message="Hi there"))

    assert response.workflow == "general"
    assert response.status == "completed"
    assert response.message == "Hello! No job database is connected yet."
    assert response.tools_used == []
    assert response.ui_blocks == []
    assert response.next_prompts == DEFAULT_NEXT_PROMPTS
    assert structured_calls == 0


def test_tool_turn_triggers_smart_ui_generation() -> None:
    structured_calls = 0

    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = tools_bound
        tool_messages = [msg for msg in messages if isinstance(msg, ToolMessage)]
        if not tool_messages:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "get_agent_info",
                        "args": {},
                        "id": "call_info",
                        "type": "tool_call",
                    }
                ],
            )
        return AIMessage(content="The agent is in v0.1 test mode with no database connected.")

    def structured(messages: list[BaseMessage]) -> GeneralTurnMetadata:
        _ = messages
        nonlocal structured_calls
        structured_calls += 1
        return GeneralTurnMetadata(
            ui_blocks=[
                UIBlock(
                    type="stat_grid",
                    title="Agent Status",
                    items=[UIStatItem(label="Database", value="Not connected")],
                )
            ],
            next_prompts=["What is the current UTC time?", "Convert $65/hour to annual salary"],
        )

    llm = FakeChatModel(responder=responder, structured_responder=structured)
    graph = build_general_graph(llm)

    response = asyncio.run(run_chat_turn(graph, message="Check agent status"))

    assert structured_calls == 1
    assert response.tools_used == ["get_agent_info"]
    assert response.message == "The agent is in v0.1 test mode with no database connected."
    assert len(response.ui_blocks) == 1
    assert response.ui_blocks[0].items[0].label == "Database"
    assert response.next_prompts[:2] == [
        "What is the current UTC time?",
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
    assert "could not generate a response" in turn2.message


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
                        "name": "get_current_utc_time",
                        "args": {},
                        "id": "call_utc",
                        "type": "tool_call",
                    },
                    {
                        "name": "convert_salary_period",
                        "args": {
                            "amount": 50,
                            "from_period": "hourly",
                            "to_period": "annual",
                        },
                        "id": "call_salary",
                        "type": "tool_call",
                    },
                ],
            )

        if len(human_messages) == 1 and turn_tool_messages:
            salary_payload = json.loads(str(turn_tool_messages[1].content))
            assert salary_payload["converted_amount"] == 104000.0
            return AIMessage(content="Checked UTC time and converted $50/hr to $104,000/yr.")

        # Second turn should still have turn 1 history in state.
        assert len(human_messages) == 2
        assert human_messages[0].content == "Time and salary?"
        return AIMessage(content="Earlier we checked the UTC time and $50/hr ($104,000/yr).")

    llm = FakeChatModel(responder=responder)
    graph = build_general_graph(llm)

    turn1 = asyncio.run(run_chat_turn(graph, message="Time and salary?"))
    assert turn1.tools_used == ["get_current_utc_time", "convert_salary_period"]
    assert "$104,000/yr" in turn1.message

    turn2 = asyncio.run(
        run_chat_turn(graph, message="What did I ask earlier?", thread_id=turn1.thread_id)
    )
    assert turn2.thread_id == turn1.thread_id
    assert turn2.tools_used == []
    assert "Earlier we checked" in turn2.message


def test_max_tool_steps_cap_leaves_clean_history() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        human_count = sum(1 for msg in messages if isinstance(msg, HumanMessage))
        if human_count == 1 and tools_bound:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "get_agent_info",
                        "args": {},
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
    assert turn1.tools_used == ["get_agent_info"]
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


def test_structured_output_failure_falls_back_gracefully() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = tools_bound
        tool_messages = [msg for msg in messages if isinstance(msg, ToolMessage)]
        if not tool_messages:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "get_agent_info",
                        "args": {},
                        "id": "call_fail_meta",
                        "type": "tool_call",
                    }
                ],
            )
        return AIMessage(content="Tool reply preserved verbatim.")

    def failing_structured(messages: list[BaseMessage]) -> GeneralTurnMetadata:
        _ = messages
        raise ValueError("JSON schema mode not supported")

    llm = FakeChatModel(responder=responder, structured_responder=failing_structured)
    graph = build_general_graph(llm)

    turn = asyncio.run(run_chat_turn(graph, message="Status?"))
    assert turn.tools_used == ["get_agent_info"]
    assert turn.message == "Tool reply preserved verbatim."
    assert turn.ui_blocks == []
    assert turn.next_prompts == DEFAULT_NEXT_PROMPTS


def test_structured_output_timeout_falls_back_gracefully() -> None:
    def responder(messages: list[BaseMessage], tools_bound: bool) -> AIMessage:
        _ = (messages, tools_bound)
        return AIMessage(content="| Role | Salary |\n| --- | --- |\n| Engineer | $120k |")

    async def slow_structured(messages: list[BaseMessage]) -> GeneralTurnMetadata:
        _ = messages
        await asyncio.sleep(0.2)
        return GeneralTurnMetadata(ui_blocks=[], next_prompts=["Never reached"])

    llm = FakeChatModel(responder=responder, structured_responder=slow_structured)
    graph = build_general_graph(llm, metadata_timeout_seconds=0.05)

    turn = asyncio.run(run_chat_turn(graph, message="Show table"))
    assert "| Role | Salary |" in turn.message
    assert turn.ui_blocks == []
    assert turn.next_prompts == DEFAULT_NEXT_PROMPTS
