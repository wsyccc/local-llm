# -*- coding: utf-8 -*-
"""local_llm.client.core -- the **only client** for the local model service (the `local_llm.serve` proxy). Design doc: `docs/design/client.md`.

## Usage
    from local_llm.client import Client, KeyFile
    c = Client(base_url="http://10.0.0.9:18080/v1", key=KeyFile("~/.config/me/llm.key"), caller="me")
    r = c.chat([{"role": "user", "content": "…"}], purpose="demo.ask", max_tokens=800, budget_s=120,
               priority="interactive")
    if r.ok: r.text            else: r.failure / r.advice / r.stop_reason / r.retry_after_s

## Contract: "degrade immediately" (callers rely on this; ⛔ never build your own retry loop in the caller)
`chat` / `run` / `embed` **never raise** (bad arguments = `ValueError`, a programming error; Ctrl-C propagates = stop, no swallowing) and return a structured result:
- `ok=True` -> `text` / `tool_calls` / `reasoning` are usable; `stop_reason` = `complete` or `truncated` (hit `max_tokens`).
- `ok=False` -> **cannot be done this time**, `failure` in `FAILURES`; within the caller's `budget_s` the client has already done all the backoff it can (429 / 503 per
  `Retry-After`, connection failures per `BACKOFF_S`, 401 refetches the key once) and **will not stall further**. `advice`: `fallback` = switch to another model / give up now;
  `defer_or_fallback` = the service is **temporarily** busy (`TRANSIENT`) -- non-urgent work can come back after `retry_after_s`. `stop_reason` is a one-word
  classification for humans / logs (`STOP_REASONS`: complete / truncated / timeout / preempted / queue full / unavailable / rejected / error).

## Design decisions agreed with the main caller (Gideon) (⛔ do not regress)
- **The caller supplies the key** (`key=` callback `fn(force)` or a mode-600 `KeyFile`); the library ⛔ never reads any secret store itself.
- **Priority is required on every call** (`priority` only accepts the server's `/v1/capabilities` `priorities`; no default): old clients that send no tier are treated by the proxy as
  "the caller's declared tier" -- that is how a batch job once jumped everyone else's background queue at interactive priority (measured 2026-10-25).
- **Thinking efforts come from the server** (`thinking=None` = off; otherwise only `capabilities.model.thinking.efforts`); with thinking off the request **omits** the effort field
  (sending only the effort field turns thinking on, measured 2026-10-25); with it on, write the **top-level** fields the engine actually reads (the engine ignores `chat_template_kwargs`, so it is not sent).
- **Retries change the seed**: identical requests without a seed produce identical output (measured 2026-10-25) => when the caller has not pinned `seed`, every attempt draws a fresh random seed
  (`Result.seed` records what was sent; the `run` correction round changes it too). A caller-pinned `seed` = wants reproducibility, so it is used every time.
- Runtime uses the standard library only; Python 3.12+.

## Tiers and streaming
Background tiers are **always streamed** (regardless of the caller's `stream`): only streaming requests can be preempted by the proxy; a non-streaming one makes the engine finish the whole generation and cannot yield. Preempted / queue full /
queue timeout all carry `Retry-After`, and are retried within the budget following it; ⛔ an attempt that already delivered content through `on_delta` is not retried (it would deliver the text twice).

## Usage accounting (no content)
`on_record(row)`: one row per `chat` / `run` (shape `ledger_row`: who, purpose, outcome, failure class, tokens, duration, status of each attempt --
⛔ never any prompt / answer / image / error body / key). Not given = not recorded (the proxy still records usage per caller on its side).
"""
from __future__ import annotations

import base64
import dataclasses
import email.utils
import http.client
import json
import math
import os
import re
import secrets
import socket
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import urlsplit

from local_llm.client import capabilities as CAPS
from local_llm.client import context as X
from local_llm.client import keysource as KS
from local_llm.client import reach as R

# ── Failure classes (public classification keys; `advice` is derived from them) ─────────────────────────────
FAIL_DISABLED = "disabled"              # the local kill switch (the env named by `Client(off_env=…)`) is on (no request sent)
FAIL_VISION = "vision_unsupported"      # has images, but the server says the current engine profile cannot see images (no request sent)
FAIL_CONTEXT = "context_overflow"       # estimated input > budget (no request sent; caller must chunk / shrink images first)
FAIL_NO_KEY = "no_key"                  # key callback / key file yielded no key
FAIL_UNREACHABLE = "unreachable"        # cannot reach the proxy (refused / timeout / no route / stream cut before its end marker)
FAIL_FORBIDDEN = "forbidden"            # 403: source host not allowlisted / path not allowed (configuration problem)
FAIL_NOT_ALLOWLISTED = "not_allowlisted"  # this host neither connects directly nor has a registered forward (no request sent; `reach.plan`)
FAIL_AUTH = "auth"                      # 401: still rejected after refetching the key once
FAIL_BUSY = "busy"                      # 429: still busy after backing off to the budget (or the per-attempt floor)
FAIL_UNAVAILABLE = "unavailable"        # 502 / 503 / 504: engine restarting / loading / preempted / queue timeout, backoff ran out of budget (or per-attempt floor)
FAIL_BAD_REQUEST = "bad_request"        # 400 / 404 / 411 / 413 / 422: the request itself is wrong (a caller bug)
FAIL_SERVER = "server_error"            # any other 5xx
FAIL_TIMEOUT = "timeout"                # first-byte / mid-stream / total budget timeout
FAIL_BAD_RESPONSE = "bad_response"      # 200 but the body is unrecognizable
FAIL_INVALID_OUTPUT = "invalid_output"  # validation failed: still failing after one correction / empty answer cut at the cap on round one / no budget left to correct (`run`)
FAIL_INCOMPATIBLE = "incompatible_server"  # server capabilities endpoint missing / unknown version (server too old or too new)
FAIL_SEARCH = "search_failed"           # web search: backend broken (ssh / SearXNG unreachable, timeout, non-2xx, not JSON, wrong shape; not retried)
FAIL_SEARCH_INCONCLUSIVE = "search_inconclusive"  # web search: no results and some engines failed = cannot tell whether there is truly nothing (⛔ not "no results")
FAILURES = (FAIL_DISABLED, FAIL_VISION, FAIL_CONTEXT, FAIL_NO_KEY, FAIL_UNREACHABLE, FAIL_FORBIDDEN,
            FAIL_NOT_ALLOWLISTED, FAIL_AUTH, FAIL_BUSY, FAIL_UNAVAILABLE, FAIL_BAD_REQUEST, FAIL_SERVER, FAIL_TIMEOUT,
            FAIL_BAD_RESPONSE, FAIL_INVALID_OUTPUT, FAIL_INCOMPATIBLE, FAIL_SEARCH, FAIL_SEARCH_INCONCLUSIVE)
#: The service is **temporarily** unable (very likely fine again shortly).
TRANSIENT = (FAIL_BUSY, FAIL_UNAVAILABLE, FAIL_UNREACHABLE)
#: **Service-level** failures that will not heal no matter how long you wait: a batch caller should stop this round on seeing one instead of hitting it item by item.
CONFIG_FAILURES = (FAIL_DISABLED, FAIL_NO_KEY, FAIL_FORBIDDEN, FAIL_NOT_ALLOWLISTED, FAIL_AUTH, FAIL_INCOMPATIBLE)
ADVICE_FALLBACK = "fallback"
ADVICE_DEFER = "defer_or_fallback"

# ── Stop reasons (one-word classification for humans / logs) ──────────────────────────────────
STOP_COMPLETE = "complete"        # finished normally (incl. tool_calls)
STOP_TRUNCATED = "truncated"      # cut at max_tokens
STOP_TIMEOUT = "timeout"          # first-byte / mid-stream / total budget timeout
STOP_PREEMPTED = "preempted"      # background request preempted by the interactive tier (as reported by the proxy)
STOP_QUEUE_FULL = "queue_full"    # this caller's in-flight requests hit their quota (429)
STOP_UNAVAILABLE = "unavailable"  # queue timeout / engine restart / proxy restart / unreachable
STOP_REJECTED = "rejected"        # not sent / rejected: config, key, allowlist, budget, arguments, no vision support
STOP_ERROR = "error"              # everything else (server error, unrecognizable answer, validation failure)
STOP_REASONS = (STOP_COMPLETE, STOP_TRUNCATED, STOP_TIMEOUT, STOP_PREEMPTED, STOP_QUEUE_FULL, STOP_UNAVAILABLE,
                STOP_REJECTED, STOP_ERROR)
#: Machine-readable reason the proxy puts in the error body (`local_llm.serve.config.REASONS`) -> stop reason.
_REASON_STOP = {"preempted": STOP_PREEMPTED, "queue_full": STOP_QUEUE_FULL, "queue_timeout": STOP_UNAVAILABLE,
                "restarting": STOP_UNAVAILABLE, "engine_down": STOP_UNAVAILABLE, "engine_cut": STOP_UNAVAILABLE,
                "rate_limited": STOP_QUEUE_FULL, "search_failed": STOP_ERROR, "search_inconclusive": STOP_ERROR}
_FAIL_STOP = {FAIL_TIMEOUT: STOP_TIMEOUT, FAIL_BUSY: STOP_QUEUE_FULL, FAIL_UNAVAILABLE: STOP_UNAVAILABLE,
              FAIL_UNREACHABLE: STOP_UNAVAILABLE}


def stop_reason_of(*, ok: bool, finish_reason: str, failure: str, reason: str) -> str:
    """Result -> stop reason (pure). A machine-readable reason from the proxy wins (preempted and queue timeout are both 503; only it tells them apart)."""
    if ok:
        return STOP_TRUNCATED if finish_reason == "length" else STOP_COMPLETE
    if reason in _REASON_STOP:
        return _REASON_STOP[reason]
    if failure in _FAIL_STOP:
        return _FAIL_STOP[failure]
    if failure in CONFIG_FAILURES or failure in (FAIL_VISION, FAIL_CONTEXT, FAIL_BAD_REQUEST):
        return STOP_REJECTED
    return STOP_ERROR


# ── Timing / retries (exact values; rationale in the design doc §Retries) ──────────────────────────────
#: Connect timeout to the LAN proxy (s). If it cannot connect, it cannot connect; do not wait.
CONNECT_TIMEOUT_S = 3.0
#: First-byte timeout = `FIRST_BYTE_BASE_S` + estimated input tokens / `PREFILL_TPS_FLOOR`. Measured prefill on the host is 400-490 tok/s (idle, short input),
#: slowing with length (14.6K 391 tok/s -> 42.7K 307 tok/s) and ~10% slower under load; 200 is the floor => 42.7K measured 139s, allowed 234s here.
FIRST_BYTE_BASE_S = 20.0
PREFILL_TPS_FLOOR = 200.0
#: Decode-speed floor (tok/s): when **not streaming** the engine only sends response headers after the full generation, so the header wait must include generation. Measured 15-18 (speculative decoding profile),
#: 9.4-9.8 without speculative decoding -- use 8.
DECODE_TPS_FLOOR = 8.0
#: Longest wait between two streamed chunks (s). Decoding one chunk takes tens of ms; no new chunk for 60s = stuck.
IDLE_TIMEOUT_S = 60.0
#: Backoff sequence (s) when there is no `Retry-After`; the Nth retry uses the Nth value (the last one once exhausted).
BACKOFF_S = (2.0, 5.0, 15.0)
#: Max HTTP requests per `chat` (including the one after a 401 key refetch).
MAX_ATTEMPTS = 4
#: Below this remaining budget no further attempt / correction round is started (it could not finish). This is the **library floor**: callers whose attempts take longer (background batch with thinking,
#: hundreds of seconds per round) pass their own via `min_attempt_s` on `chat` / `run` (`attempt_floor`) -- with only this floor, a preempted request with tens of seconds left starts again,
#: gets cut at the total budget, the whole round is wasted and the engine was occupied for nothing (pitfall docs/pitfalls/client/retry-without-a-rounds-time-left-wastes-the-engine.md).
MIN_ATTEMPT_S = 5.0
#: How long server capabilities are cached in-process (s).
CAPS_TTL_S = 600.0
#: Timeout for the capabilities endpoint (s; LAN round trip is a few ms).
CAPS_TIMEOUT_S = 5.0
#: Shape of `purpose`: goes into the ledger / the `model` field of the proxy usage log; short machine-readable names only.
_PURPOSE_RE = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,47}")
#: Error bodies are clipped to this many chars (only into `Result.detail`, ⛔ never into the ledger).
DETAIL_MAX = 300
#: Range of the random seed drawn when the caller has not pinned one (the engine takes 32-bit ints).
SEED_MAX = 2 ** 31 - 1


@dataclasses.dataclass
class Result:
    ok: bool = False
    text: str = ""
    tool_calls: list = dataclasses.field(default_factory=list)
    reasoning: str = ""
    finish_reason: str = ""
    failure: str = ""
    detail: str = ""
    retry_after_s: Optional[float] = None
    status: Optional[int] = None
    #: Machine-readable reason the proxy put in the error body (`local_llm.serve.config.REASONS`; none given = "").
    reason: str = ""
    usage: dict = dataclasses.field(default_factory=dict)
    est_prompt_tokens: Optional[int] = None
    ttft_s: Optional[float] = None
    duration_s: float = 0.0
    attempts: list = dataclasses.field(default_factory=list)
    corrected: int = 0
    problems: list = dataclasses.field(default_factory=list)
    #: When a correction round happened: why the first round failed (for debugging; kept even if the correction succeeded).
    fixed_problems: list = dataclasses.field(default_factory=list)
    #: Tier / thinking effort actually sent / seed of the last attempt.
    priority: str = ""
    thinking: str = ""
    seed: Optional[int] = None

    @property
    def truncated(self) -> bool:
        return self.ok and self.finish_reason == "length"

    @property
    def advice(self) -> str:
        """What the caller should do when `ok=False`; `ok=True` -> ""."""
        if self.ok:
            return ""
        return ADVICE_DEFER if self.failure in TRANSIENT else ADVICE_FALLBACK

    @property
    def stop_reason(self) -> str:
        return stop_reason_of(ok=self.ok, finish_reason=self.finish_reason, failure=self.failure, reason=self.reason)


def advice_for(failure: str) -> str:
    return ADVICE_DEFER if failure in TRANSIENT else ADVICE_FALLBACK


# ── Message construction ─────────────────────────────────────────────────────────────────
_MIME = {b"\x89PNG": "image/png", b"\xff\xd8": "image/jpeg", b"GIF8": "image/gif", b"RIFF": "image/webp"}


def image_part(data: bytes, mime: str = "") -> dict:
    """Image bytes -> OpenAI `image_url` part (base64 data URL; ⛔ never pass an external link for the engine to download)."""
    if not data:
        raise ValueError("empty image")
    if not mime:
        mime = next((v for k, v in _MIME.items() if data.startswith(k)), "")
    if not mime:
        raise ValueError("unrecognized image format (only PNG / JPEG / GIF / WebP)")
    return {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (mime, base64.b64encode(data).decode("ascii"))}}


def text_part(text: str) -> dict:
    return {"type": "text", "text": text}


def count_images(messages: Sequence[Mapping]) -> int:
    n = 0
    for m in messages or ():
        c = m.get("content")
        if isinstance(c, list):
            n += sum(1 for p in c if isinstance(p, Mapping) and p.get("type") == "image_url")
    return n


# ── Pure functions: status code -> failure class / Retry-After / budget ─────────────────────────────────
def classify_status(status: int) -> str:
    """Non-200 HTTP status -> failure class (pure)."""
    if status == 401:
        return FAIL_AUTH
    if status == 403:
        return FAIL_FORBIDDEN
    if status == 429:
        return FAIL_BUSY
    if status in (502, 503, 504):
        return FAIL_UNAVAILABLE
    if status in (400, 404, 405, 409, 411, 413, 415, 422):
        return FAIL_BAD_REQUEST
    if 500 <= status < 600:
        return FAIL_SERVER
    return FAIL_BAD_RESPONSE


#: Failure classes worth another try within the budget (all others go straight back to the caller).
RETRYABLE = (FAIL_BUSY, FAIL_UNAVAILABLE, FAIL_UNREACHABLE, FAIL_SERVER)


def parse_retry_after(value: Optional[str], *, now: Optional[float] = None) -> Optional[float]:
    """`Retry-After` header -> seconds (pure; integer seconds or HTTP date; unrecognized / missing -> None; negatives clamp to 0)."""
    v = (value or "").strip()
    if not v:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", v):
        return float(v)
    try:
        dt = email.utils.parsedate_to_datetime(v)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    return max(0.0, dt.timestamp() - (time.time() if now is None else now))


def backoff_s(retry_index: int, retry_after: Optional[float]) -> float:
    """How long to wait before retry number `retry_index` (0-based) (pure): honor the server's `Retry-After` if given, else `BACKOFF_S`."""
    if retry_after is not None:
        return max(0.0, float(retry_after))
    return BACKOFF_S[min(retry_index, len(BACKOFF_S) - 1)]


def first_byte_timeout(est_prompt_tokens: int) -> float:
    """Once admitted to the engine, max wait for the first token (prefill) (pure)."""
    return FIRST_BYTE_BASE_S + max(0, int(est_prompt_tokens)) / PREFILL_TPS_FLOOR


def after_admit_s(est_prompt_tokens: int, *, stream: bool, max_tokens: int) -> float:
    """Once the proxy admits the request to the engine, max time until the **response headers** arrive (pure): streaming = the first-byte part; non-streaming = first byte + the whole generation
    (`max_tokens / DECODE_TPS_FLOOR`: the engine only replies once generation is done)."""
    t = first_byte_timeout(est_prompt_tokens)
    if not stream:
        t += max(0, int(max_tokens)) / DECODE_TPS_FLOOR
    return t


def header_timeout(est_prompt_tokens: int, *, stream: bool, queue_wait_max_s: float, max_tokens: int) -> float:
    """Max wait for response headers (pure; further clamped to the total budget) = proxy queue cap (for that tier, server capability `queue_wait_max_s`) + `after_admit_s`.
    The queue part and the post-admission part are **computed separately and added**: with only the first-byte part, (1) long non-streaming outputs always time out falsely; (2) a request admitted at the last moment has no time for prefill."""
    return float(queue_wait_max_s) + after_admit_s(est_prompt_tokens, stream=stream, max_tokens=max_tokens)


#: Which phase a timeout hit (`stage` of `timeout_detail`).
WAIT_HEADER = "header"            # waiting for response headers (queue + post-admission, `header_timeout`)
WAIT_FIRST_BYTE = "first_byte"    # streaming: no content yet (prefill, `first_byte_timeout`)
WAIT_IDLE = "idle"                # streaming: between two chunks after content started (`IDLE_TIMEOUT_S`)
WAIT_BODY = "body"                # non-streaming: reading the whole answer (no cap of its own, only the total budget)
#: Prefix of the timeout message when that wait was capped by the **remaining total budget** (not by the phase's own cap).
BUDGET_SPENT = "total budget spent"
_WAIT_STILL = {WAIT_HEADER: "still waiting for response headers", WAIT_FIRST_BYTE: "still waiting for the first byte",
               WAIT_IDLE: "stream was still producing", WAIT_BODY: "still waiting for the full answer"}
_WAIT_OWN = {WAIT_HEADER: "timed out waiting for response headers (%ds)", WAIT_FIRST_BYTE: "timed out waiting for the first byte (%ds)",
             WAIT_IDLE: "no new stream data for %ds mid-stream"}


def capped_by_budget(stage_cap_s: Optional[float], left_s: float) -> bool:
    """Was this wait capped by the **remaining total budget** (pure)? Each wait = min(phase's own cap, remaining budget): if the remainder is smaller, what cut it off was
    the total budget, not a stall in this phase. `stage_cap_s=None` = this phase has no cap of its own (non-streaming body read). A tie counts as the phase's own cap."""
    return stage_cap_s is None or left_s < stage_cap_s


def timeout_detail(stage: str, *, stage_cap_s: Optional[float], left_s: float, spent_s: float,
                   since_data_s: Optional[float] = None) -> str:
    """`detail` of one `timeout` (pure; failure class, stop reason and retry decisions never look at it). `left_s` = total budget left when this wait was set,
    `spent_s` = how long this request has run so far, `since_data_s` = how long ago the previous chunk arrived (streaming).
    Capped by the remaining total budget -> starts with `BUDGET_SPENT` and says what was still pending (⛔ never reported as the phase's own timeout: on 2026-11-01 a two-round drafting job was cut by the
    total budget at t=600s, the old message said "no new stream data for 60s", a probe measured at most 0.73s between chunks, and the caller spent a long time chasing proxy buffering;
    pitfall docs/pitfalls/client/budget-cut-is-not-a-stall.md). Capped by the phase's own limit -> the original message."""
    if capped_by_budget(stage_cap_s, left_s):
        still = _WAIT_STILL[stage]
        if stage == WAIT_IDLE and since_data_s is not None:
            still += " (previous chunk %.1fs ago)" % since_data_s
        return "%s: %s, request has run %ds" % (BUDGET_SPENT, still, int(spent_s))
    return _WAIT_OWN[stage] % int(stage_cap_s)


def queue_budget_s(remaining_s: float, est_prompt_tokens: int, *, stream: bool, max_tokens: int) -> int:
    """Tell the proxy "how long I will queue with you at most" (request header `queue_budget_header`; pure) = remaining budget - `after_admit_s`, floored, >= 0.
    If the proxy has not admitted the request by then it answers 503 immediately => the client gets a TRANSIENT failure instead of burning its budget in the queue and recording `timeout`."""
    return max(0, int(float(remaining_s) - after_admit_s(est_prompt_tokens, stream=stream, max_tokens=max_tokens)))


def thinking_fields(thinking: Optional[str], caps: CAPS.Caps) -> Dict[str, Any]:
    """Thinking effort -> top-level request fields (pure). `None` = off: switch field False, effort field **omitted** (sending only the effort field turns thinking on);
    on: effort field = the effort (only the server's `efforts`; anything else makes the engine 500) + switch field True. Unrecognized -> ValueError."""
    if thinking is None:
        return {caps.thinking_switch_field: False}
    if thinking not in caps.thinking_efforts:
        raise ValueError("thinking accepts only None (off) or %s (offered by the server for %s), got %r"
                         % (" / ".join(caps.thinking_efforts), caps.model_id, thinking))
    return {caps.thinking_switch_field: True, caps.thinking_effort_field: thinking}


def build_body(messages: Sequence[Mapping], *, purpose: str, max_tokens: int, temperature: float, stream: bool,
               thinking_body: Mapping[str, Any], seed: Optional[int], tools: Optional[list], tool_choice: Any,
               response_format: Optional[dict], extra: Optional[Mapping[str, Any]],
               forbidden_fields: Sequence[str] = (), reserved_fields: Sequence[str] = ()) -> dict:
    """Request body (pure). `model` is `local_llm/<purpose>`: the proxy pins the served model (callers cannot choose), but the usage log records this value.
    Thinking fields, temperature and seed are written **explicitly** (⛔ never rely on engine defaults). `forbidden_fields` = fields the server says the engine ignores (sending them does nothing, ⛔ not sent).
    `reserved_fields` = fields that may only come through parameters (thinking switch / effort, seed): putting them in `extra` -> ValueError -- otherwise `extra` could
    sneak in an effort field while thinking is off (which turns thinking on), or pin a seed so retries cannot change it."""
    body: Dict[str, Any] = {"model": "local_llm/%s" % purpose, "messages": list(messages), "max_tokens": int(max_tokens),
                            "temperature": float(temperature), "stream": bool(stream)}
    body.update(thinking_body)
    if seed is not None:
        body["seed"] = int(seed)
    if stream:
        body["stream_options"] = {"include_usage": True}
    if tools is not None:
        body["tools"] = tools
    if tool_choice is not None:
        body["tool_choice"] = tool_choice
    if response_format is not None:
        body["response_format"] = response_format
    for k, v in (extra or {}).items():
        if k in body or k in reserved_fields:
            raise ValueError("extra may not override %r (use the corresponding parameter)" % k)
        body[k] = v
    for k in forbidden_fields:
        if k in body:
            raise ValueError("%r is ignored by the engine (server capability thinking.ignored_fields), ⛔ do not send it; use the thinking= parameter" % k)
    return body


def _usage_of(us: Any) -> dict:
    if not isinstance(us, Mapping):
        return {}
    det = us.get("prompt_tokens_details")
    return {"prompt_tokens": us.get("prompt_tokens", us.get("input_tokens")),
            "completion_tokens": us.get("completion_tokens", us.get("output_tokens")),
            "cached_tokens": det.get("cached_tokens") if isinstance(det, Mapping) else None}


def merge_tool_call_deltas(acc: List[dict], deltas: Sequence[Mapping]) -> None:
    """Merge streamed `delta.tool_calls` by `index` (OpenAI convention: id / name appear once, arguments arrive in pieces)."""
    for d in deltas or ():
        if not isinstance(d, Mapping):
            continue
        i = d.get("index")
        if not isinstance(i, int):
            i = len(acc)
        while len(acc) <= i:
            acc.append({"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
        slot = acc[i]
        if d.get("id"):
            slot["id"] = d["id"]
        if d.get("type"):
            slot["type"] = d["type"]
        fn = d.get("function") or {}
        if fn.get("name"):
            slot["function"]["name"] += fn["name"]
        if fn.get("arguments"):
            slot["function"]["arguments"] += fn["arguments"]


def parse_completion(obj: Mapping) -> Tuple[str, list, str, str, dict]:
    """Non-streaming answer -> `(text, tool_calls, reasoning, finish_reason, usage)`; unrecognized -> ValueError."""
    ch = (obj.get("choices") or [None])[0]
    if not isinstance(ch, Mapping) or not isinstance(ch.get("message"), Mapping):
        raise ValueError("no choices[0].message")
    msg = ch["message"]
    text = msg.get("content") or ""
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False)
    return (text, list(msg.get("tool_calls") or []), str(msg.get("reasoning_content") or msg.get("reasoning") or ""),
            str(ch.get("finish_reason") or ""), _usage_of(obj.get("usage")))


def sse_data(buf: bytes) -> Tuple[List[str], bytes]:
    """SSE byte buffer -> `(data lines of complete events, unfinished remainder)` (pure; accepts both `\\n\\n` and `\\r\\n\\r\\n`)."""
    buf = buf.replace(b"\r\n", b"\n")
    out: List[str] = []
    while b"\n\n" in buf:
        ev, buf = buf.split(b"\n\n", 1)
        lines = [ln[5:].lstrip() for ln in ev.split(b"\n") if ln.startswith(b"data:")]
        if lines:
            out.append(b"\n".join(lines).decode("utf-8", "replace"))
    return out, buf


def error_fields(err: Any) -> Tuple[str, Optional[float], str, str]:
    """An `error` object (in a response body / in the stream) -> `(failure class, retry_after seconds, machine reason, detail)` (pure). Proxy preemption / queue errors carry
    `code` / `retry_after` / `reason`; an engine's own `{"error": "<text>"}` -> `server_error`."""
    if isinstance(err, Mapping):
        code = err.get("code")
        fail = classify_status(code) if isinstance(code, int) and not isinstance(code, bool) else FAIL_SERVER
        if err.get("type") == "overloaded_error" and not isinstance(code, int):
            fail = FAIL_UNAVAILABLE                      # Anthropic-shaped envelope has no code
        ra = err.get("retry_after")
        reason = str(err.get("reason") or "")
        msg = str(err.get("message") or err.get("type") or "")
    else:
        fail, ra, reason, msg = FAIL_SERVER, None, "", str(err)
    ra_s = float(ra) if isinstance(ra, (int, float)) and not isinstance(ra, bool) and ra >= 0 else None
    return fail, ra_s, reason, msg


def ask_priority(est_prompt_tokens: int, max_tokens: int, *, interactive_queue_wait_s: float) -> str:
    """Pick a tier by size for CLI `--priority auto` (pure). Interactive requests do not preempt each other -- while one long interactive request runs, others' short ones can only queue to the cap and get 503.
    => "short" = estimated engine time at floor speeds (input / `PREFILL_TPS_FLOOR` + output cap / `DECODE_TPS_FLOOR`) within the interactive queue cap.
    ⛔ CLI only: callers in code pass the tier explicitly."""
    engine_s = max(0, int(est_prompt_tokens)) / PREFILL_TPS_FLOOR + max(0, int(max_tokens)) / DECODE_TPS_FLOOR
    return "interactive" if engine_s <= float(interactive_queue_wait_s) else "background"


def _clip(s: str, n: int = DETAIL_MAX) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[:n] + "…"


def _scrub(text: str, secret: str) -> str:
    return (text or "").replace(secret, "<key>") if secret else (text or "")


def attempt_floor(min_attempt_s: Optional[float]) -> float:
    """Minimum seconds that must remain before an attempt (incl. a `run` correction round) starts (pure): not given = `MIN_ATTEMPT_S`; given = the larger of it and `MIN_ATTEMPT_S`
    (the library floor still holds). Governs only **retries after backoff** and correction rounds: the first attempt, capability backoff, and the attempt right after a 401 key refetch only use the library floor (as before) --
    whether the first attempt fits is the caller's call when choosing `budget_s`; before the key refetch the engine has computed nothing, ⛔ so do not block it into "still rejected after key refetch" (`auth`).
    Not a positive finite number -> ValueError (programming error)."""
    if min_attempt_s is None:
        return MIN_ATTEMPT_S
    if (not isinstance(min_attempt_s, (int, float)) or isinstance(min_attempt_s, bool)
            or not math.isfinite(min_attempt_s) or min_attempt_s <= 0):
        raise ValueError("min_attempt_s must be a positive finite number of seconds (minimum time left to start an attempt; not given = library floor MIN_ATTEMPT_S), got %r"
                         % (min_attempt_s,))
    return max(MIN_ATTEMPT_S, float(min_attempt_s))


def _left_too_little(wait_s: float, floor_s: float, left_s: float) -> str:
    """Sentence appended to `detail` when no further attempt is started (pure): how long it would have to wait (omitted if nothing to wait for), the per-attempt minimum, and the time left."""
    wait = "would wait %.0fs to retry, " % wait_s if wait_s > 0 else ""
    return " (%san attempt needs at least %.0fs, only %ds left: not starting)" % (wait, floor_s, int(max(0.0, left_s)))   # remaining time floored


def check_args(purpose: str, max_tokens: int, budget_s: float) -> None:
    if not isinstance(purpose, str) or not _PURPOSE_RE.fullmatch(purpose):
        raise ValueError("purpose must be a short machine-readable name (%s), got %r" % (_PURPOSE_RE.pattern, purpose))
    if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens <= 0:
        raise ValueError("max_tokens must be a positive integer (the output cap is the caller's decision, ⛔ no default)")
    if not isinstance(budget_s, (int, float)) or isinstance(budget_s, bool) or budget_s <= 0:
        raise ValueError("budget_s must be > 0 (how long this step may take is the caller's decision, ⛔ no default)")


def correction_prompt(problems: Sequence[str]) -> str:
    """User message appended for the bounded correction round (generated from the validation result)."""
    return ("Your previous answer was not acceptable. Problems:\n- " + "\n- ".join(str(p) for p in problems)
            + "\nFix only these problems and output the complete answer again per the original instructions (no explanation).")


#: Max tokens the user message appended in the correction round may take.
CORRECTION_PROMPT_TOKENS = 512


def run_input_budget(max_tokens: int, *, window: int) -> int:
    """With `run` (possibly one correction round), the max size of the **first round's** material: the correction round resends the first answer (<= `max_tokens`) plus the correction note,
    so this is `context.input_budget` minus those two parts (pure; `window` = the window the caller packs material into). Observed: material trimmed to `input_budget`
    finished round one, then the correction round overflowed the window (31,376 > 30,244) -- 100 seconds wasted."""
    return X.input_budget(max_tokens, window=window) - int(max_tokens) - CORRECTION_PROMPT_TOKENS


def empty_cut(r: Result) -> bool:
    """Did this round **hit the output cap without writing a single character of answer** (pure): succeeded, `finish_reason == "length"`, text is all whitespace,
    and no tool calls -- with thinking on, thinking ate all of `max_tokens`. Such a first `run` round is ⛔ not corrected: the correction round's assistant turn is an empty string,
    effort and output cap are unchanged, so it will be cut again and waste a whole engine round (pitfall docs/pitfalls/client/empty-answer-cut-at-the-cap-is-not-corrected.md).
    An empty answer that finished normally (`stop`) does not count: no evidence asking again would also be empty."""
    return bool(r.ok and r.finish_reason == "length" and not (r.text or "").strip() and not r.tool_calls)


def _empty_cut_note(r: Result, max_tokens: int) -> str:
    """One-line explanation of an `empty_cut` round (pure): with a reasoning part = thinking ate the cap; otherwise just say it hit the cap (⛔ do not blame thinking without evidence)."""
    why = " (thinking used up the cap)" if (r.reasoning or "").strip() else ""
    return "hit the output cap of %d tokens without writing any answer%s" % (max_tokens, why)


def _with_truncation(r: Result, probs: List[str], max_tokens: int) -> List[str]:
    """When the answer was truncated at `max_tokens`, put "too long, truncated" first in the problem list (pure). Reporting only "JSON not closed" makes
    the correction round write just as long and get truncated again (observed: both rounds finish_reason=length). Hit the cap without writing any answer (`empty_cut`) ->
    explain how the cap was reached (⛔ do not say "write shorter": no answer was written at all)."""
    if empty_cut(r):
        return [_empty_cut_note(r, max_tokens)] + list(probs)
    if r.ok and r.finish_reason == "length":
        return ["the answer was truncated at the output cap of %d tokens -- write shorter to fit the limit (merge similar items, drop minor ones) and finish properly" % max_tokens] + list(probs)
    return probs


def _sum_usage(a: Mapping, b: Mapping) -> dict:
    out = {}
    for k in ("prompt_tokens", "completion_tokens", "cached_tokens"):
        xs = [v for v in (a.get(k), b.get(k)) if isinstance(v, int)]
        out[k] = sum(xs) if xs else None
    return out


def ledger_row(r: Result, *, caller: str, purpose: str, task_type: str, stream: bool, images: int,
               tools: Optional[list], max_tokens: int, priority: str, profile: str, status: str = "",
               at: Optional[float] = None, host: Optional[str] = None) -> dict:
    """One ledger row (pure). ⛔ No content: no text / reasoning / tool_calls content / prompt / detail / key."""
    u = r.usage or {}
    return {
        "at": round(time.time() if at is None else at, 3), "host": host or socket.gethostname(),
        "executed_by": "local_llm", "caller": caller, "purpose": purpose, "task_type": task_type,
        "status": status or ("done" if r.ok else "failed"), "failure": r.failure,
        "advice": "" if status == "stopped" else r.advice, "stop_reason": "" if status == "stopped" else r.stop_reason,
        "fallback": not r.ok, "model": "local_llm/%s" % purpose, "profile": profile,
        "stream": bool(stream), "priority": priority, "thinking": r.thinking or "off", "seed": r.seed,
        "images": int(images), "tools": len(tools or ()), "max_tokens": int(max_tokens),
        "est_prompt_tokens": r.est_prompt_tokens, "prompt_tokens": u.get("prompt_tokens"),
        "completion_tokens": u.get("completion_tokens"), "cached_tokens": u.get("cached_tokens"),
        "finish_reason": r.finish_reason, "ttft_s": r.ttft_s, "duration_s": r.duration_s,
        "attempts": [dict(a) for a in r.attempts], "corrected": r.corrected, "problems": len(r.problems),
        "fixed_problems": len(r.fixed_problems),
    }


# ── One HTTP attempt ─────────────────────────────────────────────────────────────
@dataclasses.dataclass
class _Io:
    base_url: str
    key_fn: Callable[..., str]
    sleep: Callable[[float], None]
    clock: Callable[[], float]


def _attempt(io: _Io, body_bytes: bytes, key: str, *, caps: CAPS.Caps, stream: bool, deadline: float, est: int,
             on_delta: Optional[Callable[[str], None]], r: Result, t0: float, priority: str,
             max_tokens: int) -> Tuple[str, Optional[float], str, str]:
    """Send one HTTP request. Success -> fill `r` and return `("", None, "", "")`; failure -> `(failure class, retry_after, machine reason, detail)`."""
    u = urlsplit(io.base_url)
    path = (u.path.rstrip("/") or "") + "/chat/completions"
    remaining = deadline - io.clock()
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=max(0.1, min(CONNECT_TIMEOUT_S, remaining)))
    try:
        try:
            conn.connect()
        except (OSError, http.client.HTTPException) as e:
            return FAIL_UNREACHABLE, None, "", "%s: %s" % (type(e).__name__, e)
        # Hold the socket ourselves: with `Connection: close`, `conn.sock` is set to None after getresponse (the body is still read from this socket)
        sock = conn.sock
        left = deadline - io.clock()
        head_cap = header_timeout(est, stream=stream, max_tokens=max_tokens, queue_wait_max_s=caps.queue_wait_max_s[priority])
        sock.settimeout(max(0.1, min(head_cap, left)))
        try:
            conn.request("POST", path, body=body_bytes, headers={
                "Content-Type": "application/json", "Authorization": "Bearer %s" % key, "Connection": "close",
                "Accept": "text/event-stream" if stream else "application/json", caps.priority_header: priority,
                caps.queue_budget_header: str(queue_budget_s(left, est, stream=stream, max_tokens=max_tokens))})
            resp = conn.getresponse()
        except socket.timeout:
            return FAIL_TIMEOUT, None, "", timeout_detail(WAIT_HEADER, stage_cap_s=head_cap, left_s=left,
                                                          spent_s=io.clock() - t0)
        except (OSError, http.client.HTTPException) as e:
            return FAIL_UNREACHABLE, None, "", "%s: %s" % (type(e).__name__, e)
        r.status = resp.status
        if resp.status != 200:
            try:
                raw = resp.read(4096).decode("utf-8", "replace")
            except (OSError, http.client.HTTPException):
                raw = ""
            reason, msg = "", raw
            try:
                err = (json.loads(raw) or {}).get("error")
                if isinstance(err, Mapping):
                    reason, msg = str(err.get("reason") or ""), str(err.get("message") or raw)
            except (ValueError, AttributeError):
                pass
            return (classify_status(resp.status), parse_retry_after(resp.getheader("Retry-After")), reason,
                    "HTTP %d:%s" % (resp.status, _clip(_scrub(msg, key))))
        # Asked for streaming but got one JSON body (an OpenAI-compatible service that ignores `stream`) -> parse as non-streaming
        if not stream or "text/event-stream" not in (resp.getheader("Content-Type") or "").lower():
            left = deadline - io.clock()
            sock.settimeout(max(0.1, left))
            try:
                raw = resp.read()
            except socket.timeout:
                return FAIL_TIMEOUT, None, "", timeout_detail(WAIT_BODY, stage_cap_s=None, left_s=left,
                                                              spent_s=io.clock() - t0)
            except (OSError, http.client.HTTPException) as e:
                return FAIL_UNREACHABLE, None, "", "connection dropped while reading the answer (%s: %s)" % (type(e).__name__, e)
            try:
                text, calls, reasoning, fin, usage = parse_completion(json.loads(raw.decode("utf-8", "replace")))
            except ValueError as e:
                return FAIL_BAD_RESPONSE, None, "", "unrecognizable answer: %s" % _clip(str(e))
            r.text, r.tool_calls, r.reasoning, r.finish_reason, r.usage = text, calls, reasoning, fin, usage
            r.ttft_s = round(io.clock() - t0, 3)
            return "", None, "", ""
        return _read_stream(io, sock, resp, deadline=deadline, first_wait=first_byte_timeout(est),
                            on_delta=on_delta, r=r, t0=t0)
    finally:
        conn.close()


def _read_stream(io: _Io, sock, resp, *, deadline: float, first_wait: float, on_delta, r: Result, t0: float):
    """Read SSE. Two timeouts: before any content (prefill) use `first_wait`; after content started, `IDLE_TIMEOUT_S` between chunks; both clamped to the total budget
    (whichever cap comes first is what `timeout_detail` reports: total budget running out != a stalled stream)."""
    parts: List[str] = []
    think: List[str] = []
    calls: List[dict] = []
    buf = b""
    done = False
    last_data: Optional[float] = None                        # when the previous chunk arrived (timeout message says "previous chunk N s ago")

    def timed_out(stage: str, cap: float, left: float) -> Tuple[str, Optional[float], str, str]:
        now = io.clock()
        return FAIL_TIMEOUT, None, "", timeout_detail(stage, stage_cap_s=cap, left_s=left, spent_s=now - t0,
                                                      since_data_s=None if last_data is None else now - last_data)
    while not done:
        left = deadline - io.clock()
        stage, wait = (WAIT_IDLE, IDLE_TIMEOUT_S) if r.ttft_s is not None else (WAIT_FIRST_BYTE, first_wait)
        if left <= 0:
            return timed_out(stage, wait, left)
        try:
            sock.settimeout(max(0.1, min(wait, left)))
        except OSError as e:                                 # the peer already closed the connection (socket reclaimed)
            return FAIL_UNREACHABLE, None, "", "stream dropped mid-way (%s: %s)" % (type(e).__name__, e)
        try:
            chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
        except socket.timeout:
            return timed_out(stage, wait, left)
        except (OSError, http.client.HTTPException) as e:
            return FAIL_UNREACHABLE, None, "", "stream dropped mid-way (%s: %s)" % (type(e).__name__, e)
        if not chunk:
            break
        last_data = io.clock()
        events, buf = sse_data(buf + chunk)
        for d in events:
            if d.strip() == "[DONE]":
                done = True
                break
            try:
                obj = json.loads(d)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("error") is not None or obj.get("type") == "error":
                fail, ra, reason, msg = error_fields(obj.get("error"))
                return fail, ra, reason, "error mid-stream: " + _clip(msg)
            for ch in obj.get("choices") or ():
                delta = ch.get("delta") or {}
                piece = delta.get("content") or ""
                rpiece = delta.get("reasoning_content") or delta.get("reasoning") or ""
                if (piece or rpiece or delta.get("tool_calls")) and r.ttft_s is None:
                    r.ttft_s = round(io.clock() - t0, 3)
                if piece:
                    parts.append(piece)
                    if on_delta is not None:
                        on_delta(piece)
                if rpiece:
                    think.append(rpiece)
                if delta.get("tool_calls"):
                    merge_tool_call_deltas(calls, delta["tool_calls"])
                if ch.get("finish_reason"):
                    r.finish_reason = str(ch["finish_reason"])
            if obj.get("usage"):
                r.usage = _usage_of(obj["usage"])
    if not done and not r.finish_reason:
        # The peer closed the connection before the end marker = a **transport** failure (proxy / engine restarting), not an "unrecognizable answer": `unreachable` (TRANSIENT).
        # The proxy usually appends an error event with retry_after in this case (handled above); this covers cases where it cannot, e.g. the proxy itself was SIGKILLed.
        return FAIL_UNREACHABLE, None, "", "stream ended before [DONE] (peer closed the connection: proxy / engine restarting?)"
    r.text, r.reasoning, r.tool_calls = "".join(parts), "".join(think), calls
    return "", None, "", ""


# ── Client ───────────────────────────────────────────────────────────────────
class Client:
    """One caller's connection settings (stateless requests; only server capabilities are cached).

    - `base_url`: the proxy's OpenAI-compatible URL (`http://<host>:<port>/v1`).
    - `key`: callback `fn(force: bool) -> str`, or `KeyFile(path)` (mode-600 file), or a path string.
    - `caller`: caller name written into the `on_record` row (the proxy identifies callers by key, not by this).
    - `route`: `() -> reach.Route` (how to reach the proxy this time); not given = connect directly to `base_url`. The caller decides forwarding via another host / not-allowlisted.
    - `on_record`: `(row) -> None`, one usage row per `chat` / `run` (no content); not given = not recorded.
    - `off_env`: name of the env var acting as a local kill switch (non-empty and not "0" -> everything `disabled`); not given = no switch.
    """

    def __init__(self, *, base_url: str, key: Union[KS.KeyFn, KS.KeyFile, str], caller: str,
                 route: Optional[Callable[[], R.Route]] = None, on_record: Optional[Callable[[dict], None]] = None,
                 off_env: str = "", opener: Optional[Callable[..., Any]] = None,
                 sleep: Optional[Callable[[float], None]] = None, clock: Optional[Callable[[], float]] = None,
                 env: Optional[Mapping[str, str]] = None, caps_ttl_s: float = CAPS_TTL_S,
                 rand_seed: Optional[Callable[[], int]] = None):
        if not base_url:
            raise ValueError("base_url is required (proxy URL; ⛔ this library knows no hosts)")
        if not caller:
            raise ValueError("caller is required (who usage is recorded for)")
        self.base_url = base_url.rstrip("/")
        self.key_fn = KS.as_key_fn(key)
        self.caller = caller
        self.route = route or (lambda: R.fixed(self.base_url))
        self.on_record = on_record
        self.off_env = off_env
        self.opener = opener
        self.sleep = sleep or time.sleep
        self.clock = clock or time.monotonic
        self.env = env
        self.caps_ttl_s = float(caps_ttl_s)
        self.rand_seed = rand_seed or (lambda: secrets.randbelow(SEED_MAX) + 1)
        self._caps: Optional[CAPS.Caps] = None
        self._caps_at = 0.0
        self._caps_lock = threading.Lock()

    # ── Capabilities ──
    def capabilities(self, *, base_url: str = "", force: bool = False) -> CAPS.Caps:
        """Server capabilities (cached in-process for `caps_ttl_s`). Unavailable -> `capabilities.CapsError`.
        `base_url` = the address actually used this time (a local port when forwarding within a call); not given = walk `route` now (direct / forwarded via another host / unreachable ->
        `CapsError(kind="forbidden")`) -- so callers asking for capabilities outside a call (health checks, CLI) take the same path as generation calls."""
        with self._caps_lock:
            if not force and self._caps is not None and self.clock() - self._caps_at < self.caps_ttl_s:
                return self._caps
        if base_url:
            caps = CAPS.fetch(base_url, timeout=CAPS_TIMEOUT_S)
        else:
            rt = self.route()
            if rt.kind == R.KIND_BLOCKED:
                raise CAPS.CapsError("this host cannot reach the proxy: %s" % rt.why, "forbidden")
            with R.endpoint(rt, base_url=self.base_url, opener=self.opener) as ep:
                if ep.failure:
                    raise CAPS.CapsError(ep.detail, "forbidden" if ep.failure == R.EP_BLOCKED else "unreachable")
                caps = CAPS.fetch(ep.base_url, timeout=CAPS_TIMEOUT_S)
        with self._caps_lock:
            self._caps, self._caps_at = caps, self.clock()
        return caps

    def _disabled(self) -> str:
        if not self.off_env:
            return ""
        e = os.environ if self.env is None else self.env
        v = str(e.get(self.off_env) or "").strip()
        return "" if v in ("", "0") else "%s=%s on this host (temporarily disabled; all calls degrade)" % (self.off_env, v)

    # ── Generation ──
    def chat(self, messages: Sequence[Mapping], *, purpose: str, max_tokens: int, budget_s: float, priority: str,
             thinking: Optional[str] = None, temperature: float = 0.0, seed: Optional[int] = None, stream: bool = False,
             on_delta: Optional[Callable[[str], None]] = None, tools: Optional[list] = None, tool_choice: Any = None,
             response_format: Optional[dict] = None, extra: Optional[Mapping[str, Any]] = None,
             task_type: str = "", min_attempt_s: Optional[float] = None) -> Result:
        """One call (see the contract in the module docstring). `purpose` / `max_tokens` / `budget_s` / `priority` are required (⛔ no defaults).
        `min_attempt_s` = minimum seconds that must remain before each retry after backoff (`attempt_floor`; not given = library floor)."""
        check_args(purpose, max_tokens, budget_s)
        _check_priority(priority)
        floor = attempt_floor(min_attempt_s)
        wire = bool(stream) or must_stream(priority)
        try:
            r = self._call(messages, purpose=purpose, max_tokens=max_tokens, budget_s=budget_s, priority=priority,
                           thinking=thinking, temperature=temperature, seed=seed, stream=wire, on_delta=on_delta,
                           tools=tools, tool_choice=tool_choice, response_format=response_format, extra=extra,
                           floor=floor)
        except KeyboardInterrupt:
            self._record(Result(failure="cancelled", priority=priority), purpose=purpose, task_type=task_type,
                         stream=wire, messages=messages, tools=tools, max_tokens=max_tokens, status="stopped")
            raise
        self._record(r, purpose=purpose, task_type=task_type, stream=wire, messages=messages, tools=tools,
                     max_tokens=max_tokens)
        _note(r, purpose)
        return r

    def run(self, messages: Sequence[Mapping], *, validate: Callable[[str], Sequence[str]], purpose: str,
            max_tokens: int, budget_s: float, priority: str, thinking: Optional[str] = None, temperature: float = 0.0,
            seed: Optional[int] = None, stream: bool = False, on_delta: Optional[Callable[[str], None]] = None,
            tools: Optional[list] = None, tool_choice: Any = None, response_format: Optional[dict] = None,
            extra: Optional[Mapping[str, Any]] = None, task_type: str = "",
            min_attempt_s: Optional[float] = None) -> Result:
        """`chat` + validation + **at most one** correction. `validate(text)` -> list of problems (empty = acceptable). Still failing after correction -> `invalid_output`.
        Both rounds share one `budget_s`; one ledger row (`corrected` = number of correction rounds, tokens summed). The correction round changes the seed (unless pinned).
        Two cases go straight to `invalid_output` without correcting: round one hit the output cap without writing any answer (`empty_cut`: the correction would be cut again);
        not enough budget left for an attempt (`min_attempt_s`, `attempt_floor`). `validate` is still called once with the first round's text (so the caller can record it)."""
        check_args(purpose, max_tokens, budget_s)
        _check_priority(priority)
        floor = attempt_floor(min_attempt_s)
        wire = bool(stream) or must_stream(priority)
        common = dict(purpose=purpose, max_tokens=max_tokens, priority=priority, thinking=thinking,
                      temperature=temperature, seed=seed, stream=wire, on_delta=on_delta, tools=tools,
                      tool_choice=tool_choice, response_format=response_format, extra=extra, floor=floor)
        t0 = self.clock()
        try:
            first = self._call(messages, budget_s=budget_s, **common)
            final = first
            if first.ok:
                probs = _with_truncation(first, list(validate(first.text) or ()), max_tokens)
                if probs:
                    second_msgs = list(messages) + [{"role": "assistant", "content": first.text},
                                                    {"role": "user", "content": correction_prompt(probs)}]
                    left = budget_s - (self.clock() - t0)
                    # Neither no-correction case ⛔ keeps the text (same as failing after correction: invalid text never flows out with the result; the caller records round one inside validate)
                    if empty_cut(first):
                        final = dataclasses.replace(
                            first, ok=False, failure=FAIL_INVALID_OUTPUT, problems=probs, text="",
                            detail="round one %s, not correcting: the correction round would be cut again -- raise max_tokens%s / split the input"
                                   % (_empty_cut_note(first, max_tokens), " / lower the thinking effort" if (first.reasoning or "").strip() else ""))
                    elif left < floor:
                        final = dataclasses.replace(first, ok=False, failure=FAIL_INVALID_OUTPUT, problems=probs, text="",
                                                    detail="validation failed, not enough budget for a correction round%s" % _left_too_little(0.0, floor, left))
                    else:
                        second = self._call(second_msgs, budget_s=left, **common)
                        second.attempts = first.attempts + second.attempts
                        second.usage = _sum_usage(first.usage, second.usage)
                        second.corrected = 1
                        second.fixed_problems = list(probs)
                        second.ttft_s = first.ttft_s
                        if not second.ok:
                            second.problems = probs
                        else:
                            probs2 = _with_truncation(second, list(validate(second.text) or ()), max_tokens)
                            if probs2:
                                second.ok, second.failure, second.problems = False, FAIL_INVALID_OUTPUT, probs2
                                second.detail = "still invalid after one correction: " + _clip("; ".join(probs2))
                                second.text = ""
                        final = second
            final.duration_s = round(self.clock() - t0, 3)
        except KeyboardInterrupt:
            self._record(Result(failure="cancelled", priority=priority), purpose=purpose, task_type=task_type,
                         stream=wire, messages=messages, tools=tools, max_tokens=max_tokens, status="stopped")
            raise
        self._record(final, purpose=purpose, task_type=task_type, stream=wire, messages=messages, tools=tools,
                     max_tokens=max_tokens)
        _note(final, purpose)
        return final

    def _call(self, messages: Sequence[Mapping], *, purpose: str, max_tokens: int, budget_s: float, priority: str,
              thinking: Optional[str], temperature: float, seed: Optional[int], stream: bool, on_delta, tools,
              tool_choice, response_format, extra, floor: float) -> Result:
        """One logical call (not recorded). If pre-checks fail -> no request is sent; afterwards it retries within budget. `stream` is **what is actually sent**;
        `floor` = minimum seconds that must remain before each retry after backoff (`attempt_floor`)."""
        t0 = self.clock()
        deadline = t0 + float(budget_s)
        r = Result(priority=priority, thinking=thinking or "")
        why = self._disabled()
        if why:
            r.failure, r.detail = FAIL_DISABLED, why
            return r
        rt = self.route()
        if rt.kind == R.KIND_BLOCKED:
            r.failure, r.detail = FAIL_NOT_ALLOWLISTED, _clip(rt.why)
            r.duration_s = round(self.clock() - t0, 3)
            return r
        with R.endpoint(rt, base_url=self.base_url, opener=self.opener) as ep:   # forward: the forward only stays open for this one call
            if ep.failure:
                r.failure = FAIL_NOT_ALLOWLISTED if ep.failure == R.EP_BLOCKED else FAIL_UNREACHABLE
                r.detail = _clip(ep.detail)
                r.duration_s = round(self.clock() - t0, 3)
                return r
            caps, e = self._caps_within(ep.base_url, deadline)
            if caps is None:
                r.failure = {"unreachable": FAIL_UNREACHABLE, "forbidden": FAIL_FORBIDDEN,
                             "incompatible": FAIL_INCOMPATIBLE}.get(e.kind, FAIL_BAD_RESPONSE)
                r.detail = _clip("failed to fetch server capabilities: %s" % e)
                r.duration_s = round(self.clock() - t0, 3)
                return r
            if priority not in caps.priorities:
                raise ValueError("priority accepts only %s (offered by the server), got %r" % (" / ".join(caps.priorities), priority))
            thinking_body = thinking_fields(thinking, caps)
            n_img = count_images(messages)
            if n_img and not caps.vision:
                r.failure, r.detail = FAIL_VISION, "the server's current engine profile %s cannot see images" % caps.engine_profile
                return r
            est, probs = X.message_tokens(messages)
            if tools:
                est += X.estimate_tokens(json.dumps(tools, ensure_ascii=False))
            r.est_prompt_tokens = est
            budget = X.input_budget(max_tokens, window=caps.context_window)
            if est > budget:
                r.failure = FAIL_CONTEXT
                r.detail = "input ~%d tokens > budget %d (window %d - output %d - margin %d) -- chunk first (context.chunk_lines) / trim" \
                           " (context.fit_head_tail) / shrink images%s" % (est, budget, caps.context_window, max_tokens,
                                                               X.SAFETY_TOKENS, ";" + ";".join(probs) if probs else "")
                return r
            try:
                key = self.key_fn()
            except Exception as e:  # noqa: BLE001 -- callback / file yielded nothing: hand it back to the caller as is (reason contains no key)
                r.failure, r.detail = FAIL_NO_KEY, _clip("%s: %s" % (type(e).__name__, e))
                r.duration_s = round(self.clock() - t0, 3)
                return r
            io = _Io(base_url=ep.base_url, key_fn=self.key_fn, sleep=self.sleep, clock=self.clock)

            reserved = ("seed", caps.thinking_switch_field, caps.thinking_effort_field)

            def body_for(attempt_seed: Optional[int]) -> bytes:
                return json.dumps(build_body(messages, purpose=purpose, max_tokens=max_tokens, temperature=temperature,
                                             stream=stream, thinking_body=thinking_body, seed=attempt_seed, tools=tools,
                                             tool_choice=tool_choice, response_format=response_format, extra=extra,
                                             forbidden_fields=caps.thinking_ignored_fields, reserved_fields=reserved),
                                  ensure_ascii=False).encode("utf-8")
            body_for(seed)                                   # argument errors (extra colliding with a field …) raise before sending
            return self._attempts(io, r, body_for, key, caps=caps, t0=t0, deadline=deadline, stream=stream, est=est,
                                  on_delta=on_delta, priority=priority, max_tokens=max_tokens, seed=seed, floor=floor)

    def _caps_within(self, base_url: str, deadline: float) -> Tuple[Optional[CAPS.Caps], Optional[CAPS.CapsError]]:
        """Ask for server capabilities -> `(caps, None)` / `(None, last error)`. Unreachable (`unreachable`, TRANSIENT) is re-asked within budget per `BACKOFF_S`
        -- the same "back off per BACKOFF_S when unreachable" rule as for requests (⛔ do not turn the few seconds of a proxy restart into an immediate degrade just because capabilities are not cached yet);
        403 / unknown version / unrecognizable answer -> will never heal, hand back immediately. Only the library floor applies: this precedes the first attempt, `min_attempt_s` is not consulted."""
        err: Optional[CAPS.CapsError] = None
        for n in range(MAX_ATTEMPTS):
            try:
                return self.capabilities(base_url=base_url), None
            except CAPS.CapsError as e:
                err = e
            wait = backoff_s(n, None)
            if err.kind != "unreachable" or n == MAX_ATTEMPTS - 1 or self.clock() + wait + MIN_ATTEMPT_S > deadline:
                break
            self.sleep(wait)
        return None, err

    def _attempts(self, io: _Io, r: Result, body_for, key: str, *, caps: CAPS.Caps, t0: float, deadline: float,
                  stream: bool, est: int, on_delta, priority: str, max_tokens: int, seed: Optional[int],
                  floor: float) -> Result:
        """The attempts within budget (refetch the key once on 401, back off on retryable failures; a fresh seed per attempt unless pinned). Before a retry after backoff at least
        `floor` seconds (`attempt_floor`) must remain: otherwise it is not started and the previous failure is returned (preempted / queue timeout = TRANSIENT + `retry_after_s`, the caller comes back next tick).
        The attempt after a 401 key refetch only uses the library floor `MIN_ATTEMPT_S` (the engine has computed nothing yet; holding it to `floor` = reporting `auth` without ever sending the new key)."""
        rekeyed = False
        retries = 0
        delivered = [0]
        need = MIN_ATTEMPT_S                                 # minimum time left before the next attempt starts (not checked for the first)

        def _deliver(piece: str) -> None:
            delivered[0] += 1
            on_delta(piece)
        last: Tuple[str, Optional[float], str, str] = (FAIL_TIMEOUT, None, "", "not enough budget to start the first request")
        for n in range(MAX_ATTEMPTS):
            if n > 0 and deadline - io.clock() < need:
                last = (last[0], last[1], last[2], last[3] + _left_too_little(0.0, need, deadline - io.clock()))
                break
            a0 = io.clock()
            r.text, r.tool_calls, r.reasoning, r.finish_reason, r.ttft_s, r.usage = "", [], "", "", None, {}
            r.seed = seed if seed is not None else int(self.rand_seed())
            fail, ra, reason, detail = _attempt(io, body_for(r.seed), key, caps=caps, stream=stream, deadline=deadline,
                                                est=est, on_delta=_deliver if on_delta is not None else None, r=r, t0=a0,
                                                priority=priority, max_tokens=max_tokens)
            row = {"status": r.status, "failure": fail or "ok", "seconds": round(io.clock() - a0, 3)}
            if reason:
                row["reason"] = reason
            r.attempts.append(row)
            if not fail:
                r.ok, r.failure, r.detail, r.retry_after_s, r.reason = True, "", "", None, ""
                r.duration_s = round(io.clock() - t0, 3)
                return r
            last = (fail, ra, reason, detail)
            if fail == FAIL_AUTH and not rekeyed:
                rekeyed = True
                try:
                    key = io.key_fn(force=True)
                except Exception as e:  # noqa: BLE001
                    last = (FAIL_NO_KEY, None, "", _clip("refetching the key after 401 failed: %s: %s" % (type(e).__name__, e)))
                    break
                need = MIN_ATTEMPT_S                         # the key-refetch attempt: engine has computed nothing, only the library floor
                continue
            if fail not in RETRYABLE or n == MAX_ATTEMPTS - 1:
                break                                        # after the last failure, do not sleep through another backoff
            if delivered[0]:                                 # text already handed to on_delta: a retry would hand it over again, let the caller decide
                last = (fail, ra, reason, detail + " (already delivered %d chunks of content; not retrying)" % delivered[0])
                break
            wait = backoff_s(retries, ra)
            if io.clock() + wait + floor > deadline:
                last = (fail, ra if ra is not None else wait, reason,
                        detail + _left_too_little(wait, floor, deadline - io.clock()))
                break
            row["waited_s"] = round(wait, 3)
            last = (fail, ra if ra is not None else wait, reason, detail)   # when the wake-up gate stops it, still report how long to wait
            io.sleep(wait)
            retries += 1
            need = floor                                     # retry after backoff: if oversleeping left too little, do not start either
        r.ok = False
        r.failure, r.retry_after_s, r.reason, r.detail = last
        r.text, r.tool_calls, r.reasoning = "", [], ""
        r.duration_s = round(io.clock() - t0, 3)
        return r

    def _record(self, r: Result, *, purpose: str, task_type: str, stream: bool, messages, tools, max_tokens: int,
                status: str = "") -> None:
        if self.on_record is None:
            return
        profile = self._caps.engine_profile if self._caps is not None else ""
        try:
            self.on_record(ledger_row(r, caller=self.caller, purpose=purpose, task_type=task_type, stream=stream,
                                      images=count_images(messages), tools=tools, max_tokens=max_tokens,
                                      priority=r.priority, profile=profile, status=status))
        except Exception as e:  # noqa: BLE001 -- a failed ledger write does not change the outcome, but must be visible
            print("[local_llm] usage-record callback failed (%s: %s) -- this result is unaffected" % (type(e).__name__, e), file=sys.stderr)

    # ── embedding ──
    def embed(self, texts: Sequence[str], *, input_type: str, priority: str, budget_s: float,
              dimensions: Optional[int] = None, skip_health: bool = False):
        """One embedding call (`local_llm.client.embed`; same proxy, same key, same failure classes)."""
        from local_llm.client import embed as E  # noqa: PLC0415
        return E.embed(self, texts, input_type=input_type, priority=priority, budget_s=budget_s,
                       dimensions=dimensions, skip_health=skip_health)

    # ── Web search ──
    def web_search(self, query: str, *, purpose: str, budget_s: float):
        """One web search (`local_llm.client.websearch`; same proxy, same key, same failure classes; design doc docs/design/websearch.md §5)."""
        from local_llm.client import websearch as WSC  # noqa: PLC0415
        return WSC.web_search(self, query, purpose=purpose, budget_s=budget_s)


def must_stream(priority: str) -> bool:
    """Is this tier always streamed (pure): every tier other than interactive (background / batch) may be preempted by the proxy, and only streaming requests can be
    (a non-streaming one makes the engine finish the whole generation and cannot yield; server `serve/sched.py::can_preempt`)."""
    return priority != "interactive"


def _check_priority(priority: str) -> None:
    if not isinstance(priority, str) or not priority:
        raise ValueError("priority is required (every call must pass a tier explicitly; only the server's /v1/capabilities priorities are accepted)")


def _note(r: Result, purpose: str) -> None:
    if not r.ok:
        print("[local_llm] %s: not done this time (%s, %s, %s) -> caller should %s: %s" % (
            purpose, r.failure, r.stop_reason, r.advice, "defer or fall back" if r.advice == ADVICE_DEFER else "switch to another model",
            r.detail), file=sys.stderr)
