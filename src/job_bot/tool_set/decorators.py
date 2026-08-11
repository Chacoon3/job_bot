import inspect
from functools import wraps
from typing import Callable, ParamSpec, TypeVar

T = TypeVar("T")
P = ParamSpec("P")


def wrap_tool_error(func: Callable[P, T]) -> Callable[P, T]:
    """
    Decorator to wrap a function and catch ToolError exceptions.
    If a ToolError is raised, it will print the error message and exit the program.
    """
    # check for async
    if inspect.iscoroutinefunction(func):

        @wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs):
            try:
                return await func(*args, **kwargs)
            except Exception as e:
                msg = "Tool execution failed with error: " + str(e)
                return msg

    else:

        @wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs):
            try:
                return func(*args, **kwargs)
            except Exception as e:
                msg = "Tool execution failed with error: " + str(e)
                return msg

    return wrapper
