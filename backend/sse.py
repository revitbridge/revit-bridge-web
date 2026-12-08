import json

from revit_harness.embed import clean_surrogates


def format_sse(data: str) -> str:
    """One SSE frame carrying a JSON-encoded string token."""
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def format_sse_event(event: str, data) -> str:
    # Structured events can also include a package tool's raw result.
    return f"event: {event}\ndata: {clean_surrogates(json.dumps(data, ensure_ascii=False))}\n\n"


SSE_DONE = "event: done\ndata: [DONE]\n\n"
