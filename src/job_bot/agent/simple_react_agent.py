from threading import RLock
from typing import Annotated, Any, NotRequired, TypedDict

from cachetools import LRUCache, cached
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware
from langchain.chat_models import BaseChatModel
from langchain.messages import AIMessage, AnyMessage, SystemMessage, ToolMessage
from langchain_community.tools import BaseTool
from langgraph.graph import END, START, StateGraph, add_messages
from langgraph.graph.state import CompiledStateGraph
from structlog import get_logger

DEFAULT_MAX_TURNS = 30
SIMPLE_REACT_AGENT_CACHE_SIZE = 32

_SIMPLE_REACT_AGENT_CACHE: LRUCache[tuple[Any, ...], Any] = LRUCache(
    maxsize=SIMPLE_REACT_AGENT_CACHE_SIZE
)
_SIMPLE_REACT_AGENT_CACHE_LOCK = RLock()
_STATE_GRAPH_REACT_AGENT_CACHE: LRUCache[tuple[Any, ...], Any] = LRUCache(
    maxsize=SIMPLE_REACT_AGENT_CACHE_SIZE
)
_STATE_GRAPH_REACT_AGENT_CACHE_LOCK = RLock()


class StateGraphReactAgentState(TypedDict):
    """State shared by the explicit ReAct model and tool nodes."""

    messages: Annotated[list[AnyMessage], add_messages]
    turn_count: NotRequired[int]


def _freeze_cache_argument(value: Any) -> Any:
    """Convert mutable containers to hashable, value-sensitive cache-key parts."""
    if value is None or isinstance(value, (bool, int, float, str, bytes)):
        return (type(value).__qualname__, value)
    if isinstance(value, (list, tuple)):
        return (type(value).__qualname__, tuple(_freeze_cache_argument(item) for item in value))
    if isinstance(value, dict):
        return (
            "dict",
            frozenset(
                (_freeze_cache_argument(key), _freeze_cache_argument(item))
                for key, item in value.items()
            ),
        )
    if isinstance(value, (set, frozenset)):
        return (
            type(value).__qualname__,
            frozenset(_freeze_cache_argument(item) for item in value),
        )

    # Models, tools, and callables are runtime objects. Identity prevents two
    # different instances with superficially equal configuration from sharing
    # an agent that was compiled with the other instance.
    return (
        "identity",
        type(value).__module__,
        type(value).__qualname__,
        id(value),
    )


def _simple_react_agent_cache_key(
    model: BaseChatModel,
    tools: list[Any] | None = None,
    system_prompt: str | None = None,
    max_turns: int = DEFAULT_MAX_TURNS,
) -> tuple[Any, ...]:
    """Build one canonical cache key from every agent-factory argument."""
    return (
        ("model", _freeze_cache_argument(model)),
        ("tools", _freeze_cache_argument(tools)),
        ("system_prompt", _freeze_cache_argument(system_prompt)),
        ("max_turns", _freeze_cache_argument(max_turns)),
    )


def max_turn_middleware(max_turns: int = DEFAULT_MAX_TURNS) -> AgentMiddleware:
    """Terminate an agent run before it can exceed ``max_turns`` model calls."""
    if max_turns <= 0:
        raise ValueError("max_turns must be greater than zero")

    return ModelCallLimitMiddleware(
        run_limit=max_turns,
        exit_behavior="end",
    )


@cached(
    cache=_SIMPLE_REACT_AGENT_CACHE,
    key=_simple_react_agent_cache_key,
    lock=_SIMPLE_REACT_AGENT_CACHE_LOCK,
)
def get_simple_react_agent(
    model: BaseChatModel,
    tools: list[Any] | None = None,
    system_prompt: str | None = None,
    max_turns: int = DEFAULT_MAX_TURNS,
) -> BaseChatModel:  # noqa: FBT001
    if tools is None:
        tools = []
    agent = create_agent(
        tools=tools,
        model=model,
        system_prompt=system_prompt,
        middleware=[max_turn_middleware(max_turns)],
    )
    return agent


@cached(
    cache=_STATE_GRAPH_REACT_AGENT_CACHE,
    key=_simple_react_agent_cache_key,
    lock=_STATE_GRAPH_REACT_AGENT_CACHE_LOCK,
)
def get_state_graph_react_agent(
    model: BaseChatModel,
    tools: list[BaseTool] | None = None,
    system_prompt: str | None = None,
    max_turns: int = DEFAULT_MAX_TURNS,
) -> CompiledStateGraph[StateGraphReactAgentState, None]:
    """Build a ReAct agent using explicit LangGraph nodes and routes.

    One turn is one model call. Tool calls requested by the final allowed
    model turn are executed, but the graph terminates instead of calling the
    model again.
    """
    if max_turns <= 0:
        raise ValueError("max_turns must be greater than zero")

    tool_list: list[BaseTool] = list(tools or [])
    model_with_tools = model.bind_tools(tool_list) if tool_list else model
    system_message = SystemMessage(content=system_prompt) if system_prompt else None

    def call_model(state: StateGraphReactAgentState) -> dict[str, Any]:
        messages: list[AnyMessage] = list(state.get("messages", []))
        model_messages = [system_message, *messages] if system_message else messages
        response = model_with_tools.invoke(model_messages)
        if not isinstance(response, AIMessage):
            raise TypeError("The ReAct model node must return an AIMessage")
        return {
            "messages": [response],
            "turn_count": state.get("turn_count", 0) + 1,
        }

    def route_before_model(state: StateGraphReactAgentState) -> str:
        if state.get("turn_count", 0) >= max_turns:
            return "max_turns"
        return "model"

    def route_after_model(state: StateGraphReactAgentState) -> str:
        if not state.get("messages"):
            raise RuntimeError("The ReAct agent state contains no messages")
        last_message = state["messages"][-1]
        if tool_list and isinstance(last_message, AIMessage) and last_message.tool_calls:
            return "tools"
        return END

    def route_after_tools(state: StateGraphReactAgentState) -> str:
        if state.get("turn_count", 0) >= max_turns:
            return "max_turns"
        return "model"

    def terminate_at_max_turns(_state: StateGraphReactAgentState) -> dict[str, Any]:
        return {
            "messages": [
                AIMessage(content=f"Agent stopped after reaching the {max_turns}-turn limit.")
            ]
        }

    graph = StateGraph(StateGraphReactAgentState)
    graph.add_node("model", call_model)
    graph.add_node("max_turns", terminate_at_max_turns)
    graph.add_conditional_edges(START, route_before_model)
    graph.add_conditional_edges("model", route_after_model)
    graph.add_edge("max_turns", END)

    if tool_list:
        tool_registry = {t.name: t for t in tool_list}

        def tool_node_operation(state: StateGraphReactAgentState) -> dict[str, Any]:
            if not state.get("messages"):
                raise RuntimeError("The ReAct agent state contains no messages")
            last_message = state["messages"][-1]
            if not isinstance(last_message, AIMessage):
                raise TypeError("The ReAct agent state must contain an AIMessage")
            if not last_message.tool_calls:
                raise RuntimeError("The ReAct agent state contains no tool calls")

            tool_messages: list[ToolMessage] = []
            for tool_call in last_message.tool_calls:
                tool = tool_registry.get(tool_call["name"])
                if not tool:
                    raise RuntimeError(f"Tool '{tool_call['name']}' is not registered")
                get_logger().debug(
                    "tool invocation", name=tool_call["name"], args=tool_call["args"]
                )
                result = tool.invoke(tool_call["args"])
                tool_messages.append(
                    ToolMessage(
                        content=str(result),
                        tool_call_id=tool_call["id"],
                        name=tool_call["name"],
                    )
                )

            return {
                "messages": tool_messages,
                "turn_count": state.get("turn_count", 0),
            }

        graph.add_node("tools", tool_node_operation)
        graph.add_conditional_edges("tools", route_after_tools)

    return graph.compile()
