"""Cooperative cancellation for streaming QA (client disconnect / stop button)."""


class QueryCancelled(Exception):
    """Raised at safe checkpoints when the caller closed the SSE connection."""


def check_cancel(query) -> None:
    event = getattr(query, "cancel_event", None)
    if event is not None and callable(getattr(event, "is_set", None)) and event.is_set():
        raise QueryCancelled("client disconnected")
