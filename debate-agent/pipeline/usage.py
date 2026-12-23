"""One place that hears about every LLM API response, whatever becomes of it.

The usage that provider methods return covers successful calls only. Cost has to
include the replies we threw away as well.
"""

from typing import Callable

_listener: "Callable[[str, dict], None] | None" = None


def set_usage_listener(listener: "Callable[[str, dict], None] | None") -> None:
    """listener(model, usage) is called synchronously and must not raise."""
    global _listener
    _listener = listener


def record_usage(model: str, usage: dict) -> dict:
    if _listener is not None:
        _listener(model, usage)
    return usage
