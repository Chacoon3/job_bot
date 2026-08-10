from unittest.mock import Mock

import pytest
from langchain.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import tool

from job_bot.agent import simple_react_agent


def test_max_turn_middleware_defaults_to_thirty_calls() -> None:
    middleware = simple_react_agent.max_turn_middleware()

    assert middleware.run_limit == 30
    assert middleware.exit_behavior == "end"
    assert middleware.before_model({"run_model_call_count": 29}, Mock()) is None
    termination = middleware.before_model({"run_model_call_count": 30}, Mock())
    assert termination is not None
    assert termination["jump_to"] == "end"


def test_max_turn_middleware_rejects_non_positive_limits() -> None:
    with pytest.raises(ValueError, match="greater than zero"):
        simple_react_agent.max_turn_middleware(0)


def test_get_agent_provides_max_turn_middleware(monkeypatch) -> None:
    created_agent = object()
    create_agent = Mock(return_value=created_agent)
    monkeypatch.setattr(simple_react_agent, "create_agent", create_agent)
    simple_react_agent.get_simple_react_agent.cache_clear()

    result = simple_react_agent.get_simple_react_agent(Mock(), max_turns=12)

    assert result is created_agent
    middleware = create_agent.call_args.kwargs["middleware"]
    assert len(middleware) == 1
    assert middleware[0].run_limit == 12


def test_get_simple_react_agent_reuses_identical_arguments(monkeypatch) -> None:
    create_agent = Mock(side_effect=[object(), object()])
    monkeypatch.setattr(simple_react_agent, "create_agent", create_agent)
    simple_react_agent.get_simple_react_agent.cache_clear()
    model = Mock()
    tool = Mock()

    first = simple_react_agent.get_simple_react_agent(
        model,
        tools=[tool],
        system_prompt="Apply carefully",
        max_turns=12,
    )
    second = simple_react_agent.get_simple_react_agent(
        model=model,
        tools=[tool],
        system_prompt="Apply carefully",
        max_turns=12,
    )

    assert second is first
    create_agent.assert_called_once()


@pytest.mark.parametrize(
    "changed_argument",
    ["model", "tools", "system_prompt", "max_turns"],
)
def test_get_simple_react_agent_key_changes_with_each_argument(
    monkeypatch, changed_argument: str
) -> None:
    create_agent = Mock(side_effect=[object(), object()])
    monkeypatch.setattr(simple_react_agent, "create_agent", create_agent)
    simple_react_agent.get_simple_react_agent.cache_clear()
    model = Mock()
    tool = Mock()
    arguments = {
        "model": model,
        "tools": [tool],
        "system_prompt": "Apply carefully",
        "max_turns": 30,
    }

    first = simple_react_agent.get_simple_react_agent(**arguments)
    changed = dict(arguments)
    changed[changed_argument] = {
        "model": Mock(),
        "tools": [Mock()],
        "system_prompt": "Different prompt",
        "max_turns": 12,
    }[changed_argument]
    second = simple_react_agent.get_simple_react_agent(**changed)

    assert second is not first
    assert create_agent.call_count == 2


def test_cache_key_tracks_mutations_to_tools_list(monkeypatch) -> None:
    create_agent = Mock(side_effect=[object(), object()])
    monkeypatch.setattr(simple_react_agent, "create_agent", create_agent)
    simple_react_agent.get_simple_react_agent.cache_clear()
    tools = [Mock()]
    model = Mock()

    first = simple_react_agent.get_simple_react_agent(model, tools=tools)
    tools.append(Mock())
    second = simple_react_agent.get_simple_react_agent(model, tools=tools)

    assert second is not first
    assert create_agent.call_count == 2


def test_state_graph_agent_calls_model_with_system_prompt() -> None:
    model = Mock()

    def invoke(messages):
        assert isinstance(messages[0], SystemMessage)
        assert messages[0].content == "Use tools carefully"
        assert isinstance(messages[1], HumanMessage)
        return AIMessage(content="Finished")

    model.invoke.side_effect = invoke
    agent = simple_react_agent.get_state_graph_react_agent(
        model,
        system_prompt="Use tools carefully",
    )

    result = agent.invoke({"messages": [HumanMessage(content="Apply")]})

    assert result["messages"][-1].content == "Finished"
    assert result["turn_count"] == 1
    model.bind_tools.assert_not_called()


def test_state_graph_agent_routes_model_tool_and_model() -> None:
    model = Mock()
    model_calls = 0
    tool_calls = 0

    def invoke(_messages):
        nonlocal model_calls
        model_calls += 1
        if model_calls == 1:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "inspect_page",
                        "args": {},
                        "id": "inspection-1",
                        "type": "tool_call",
                    }
                ],
            )
        return AIMessage(content="Application inspected")

    @tool
    def inspect_page() -> str:
        """Inspect the current application page."""
        nonlocal tool_calls
        tool_calls += 1
        return "Page contents"

    model.bind_tools.return_value = RunnableLambda(invoke)
    agent = simple_react_agent.get_state_graph_react_agent(model, tools=[inspect_page])

    result = agent.invoke({"messages": [HumanMessage(content="Apply")]})

    assert model_calls == 2
    assert tool_calls == 1
    assert result["turn_count"] == 2
    assert any(isinstance(message, ToolMessage) for message in result["messages"])
    assert result["messages"][-1].content == "Application inspected"


def test_state_graph_agent_terminates_at_max_turns_after_pending_tools() -> None:
    model = Mock()
    model_calls = 0
    tool_calls = 0

    def invoke(_messages):
        nonlocal model_calls
        model_calls += 1
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "inspect_page",
                    "args": {},
                    "id": f"inspection-{model_calls}",
                    "type": "tool_call",
                }
            ],
        )

    @tool
    def inspect_page() -> str:
        """Inspect the current application page."""
        nonlocal tool_calls
        tool_calls += 1
        return "Page contents"

    model.bind_tools.return_value = RunnableLambda(invoke)
    agent = simple_react_agent.get_state_graph_react_agent(
        model,
        tools=[inspect_page],
        max_turns=2,
    )

    result = agent.invoke({"messages": [HumanMessage(content="Apply")]})

    assert model_calls == 2
    assert tool_calls == 2
    assert result["turn_count"] == 2
    assert result["messages"][-1].content == "Agent stopped after reaching the 2-turn limit."
