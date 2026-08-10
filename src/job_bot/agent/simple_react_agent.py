from threading import RLock
from typing import Any

from cachetools import LRUCache, cached
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware
from langchain.chat_models import BaseChatModel

DEFAULT_MAX_TURNS = 30
SIMPLE_REACT_AGENT_CACHE_SIZE = 32

_SIMPLE_REACT_AGENT_CACHE: LRUCache[tuple[Any, ...], Any] = LRUCache(
    maxsize=SIMPLE_REACT_AGENT_CACHE_SIZE
)
_SIMPLE_REACT_AGENT_CACHE_LOCK = RLock()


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
    )
    return agent
