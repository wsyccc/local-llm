# -*- coding: utf-8 -*-
"""The **single** criterion for "did the SSE stream finish / is the last event an error" (pure, zero IO). Shared by the proxy (`serve.proxy`) and the Pi relay
(`agent.pi.relay`) -- there may be only one copy of a criterion (REVIEW_GUIDE rule 5).

⛔ No substring matching: generated text may itself contain "[DONE]", "message_stop" or "error" (inside the JSON strings of `data: {...}`);
with substring matching a cut stream counts as finished, no retryable error event is appended -- and a client that decides retries by message text (Pi) has its session die.
Pitfall `docs/pitfalls/internal/sse-eof-before-end-marker-is-a-transport-failure.md`.
"""
from __future__ import annotations

import json

#: The line that ends a stream normally (whole-line comparison). OpenAI shape / Anthropic shape / Responses shape.
STREAM_END_LINES = (b"data: [DONE]", b"data:[DONE]", b"event: message_stop", b"event: response.completed")


def stream_finished(tail: bytes) -> bool:
    """Did the stream end normally on its own: is there a line in the last 2KB that **wholly** equals an end marker (`STREAM_END_LINES`)."""
    lines = (tail or b"")[-2048:].replace(b"\r\n", b"\n").split(b"\n")
    return any(ln.strip() in STREAM_END_LINES for ln in lines)


def stream_errored(tail: bytes) -> bool:
    """Is the stream's **last event** already an error (`data: {"error": …}` / Anthropic-shaped `event: error`).
    A last event that is only half written (not terminated by a blank line) does not count."""
    events = [e for e in (tail or b"")[-4096:].replace(b"\r\n", b"\n").split(b"\n\n") if e.strip()]
    if not events or not (tail or b"").replace(b"\r\n", b"\n").endswith(b"\n\n"):
        return False
    for ln in events[-1].split(b"\n"):
        ln = ln.strip()
        if ln == b"event: error":
            return True
        if ln.startswith(b"data:"):
            try:
                obj = json.loads(ln[5:].strip().decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(obj, dict) and (obj.get("error") is not None or obj.get("type") == "error"):
                return True
    return False
