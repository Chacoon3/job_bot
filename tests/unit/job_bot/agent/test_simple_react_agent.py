from unittest.mock import Mock

import pytest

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
