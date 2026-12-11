# -*- coding: utf-8 -*-
"""local_llm.agent.pi.relay -- the **local relay** between Pi and the proxy (IO module + pure criteria).

## Why this layer (instead of writing the key into Pi's config)
- **The key never leaves the Python process**: Pi gets a one-time token generated for this round (accepted on 127.0.0.1 only); the relay swaps it in memory for the caller's key
  (`Client.key_fn`, a caller callback / 0600 file) before forwarding to the proxy. So a real key can never appear in Pi's session files / event stream / logs.
- **Priority and thinking level are pinned**: every request gets the priority header (the caller's tier, no default), the thinking field is written to the **top-level** field the engine actually reads
  (server capability `thinking`; with thinking off the level field is **omitted**), `max_tokens` is capped, and a random seed is added when none is given (identical requests without a seed
  produce identical output).
- **Nullable tool-parameter types are normalized to a single type** (`single_type_schema`): the engine's streaming tool parser crashes on a parameter whose `type` is an array
  (`["integer", "null"]`) -- `unhashable type: 'list'` in the stream, no `[DONE]`, and Pi retries it as a dropped stream until it gives up (`docs/design/agent.md` section 6 item 1).
  Both Pi's built-in tools and caller extensions may declare nullable parameters; "one type + null" becomes that type (the model loses only the "pass null" option);
  unions of two or more non-null types cannot be reduced -- they are left as is (logged as `schema_unions` so the caller can fix its extension).
- **Bounded**: a request budget per case (`begin_case`); past it the relay answers 400 (Pi treats it as non-retryable -> wraps up), and the caller also stops Pi by wall clock / step count.
- **Log metadata, not content**: one row per request in `log_path`: time / case / status / latency / tokens / finish_reason / names of tool calls started this round --
  no prompts, screenshots, answer text or keys. `summary()["last"]` = status / error of the last request (the caller uses it to tell "the model is unavailable this time").
- **Guard endpoint** (only with `guard=`; device-tier tool loop `agent/pi/loop.py`): this package's Pi extension `guard_ext.ts` POSTs every tool call / tool result
  to `/tool_call` / `/tool_result` under `GUARD_PATH`; the relay hands it to `guard.Guard` (whitelist / directory sandbox / output limits) and returns the verdict as is.
  The guard endpoint only accepts a **separate** one-time token (`guard_token`; model requests only accept `token`, neither works for the other): `token` stays in Pi's env (Pi needs it for model requests),
  and bash children started by Pi inherit it -- with it they still cannot reach the guard endpoint or forge the ledger. Guard requests do not count against the case's request budget and are not written to `log_path`.
- **Shutdown** (`close`): first cut requests still waiting on upstream (close their upstream sockets: the proxy then dequeues queued ones and the engine cancels running ones on the spot --
  never leave them to run later and make the engine do useless work), start no new ones, and wait at most `CLOSE_DRAIN_S` for the cut ones to finish bookkeeping (booked as `CLIENT_CLOSED`: Pi was stopped,
  not an upstream fault). `summary()` is only complete after `close()` (pitfall card `docs/pitfalls/agent/relay-close-must-cut-inflight-upstream-before-the-summary.md`).
- **How to reach the proxy**: the same criterion as `Client` (`Client.route` + `reach.endpoint`); the route is decided once at relay start and the forward stays open while the relay lives.

## Pass-through
Non-200 upstream answers (429 / 503 / in-stream error) are forwarded to Pi as is -- the proxy's error messages already carry an English marker (`overloaded (HTTP 503, retry after 10s): …`),
and Pi decides retryability from the message text (pitfall card `docs/pitfalls/agent/agent-clients-judge-retry-by-message-text.md`). When Pi disconnects the relay closes the upstream connection at once,
and the proxy then makes the engine cancel generation on the spot (background priority must stream to be preemptible).
"""
from __future__ import annotations

import contextlib
import hmac
import http.client
import http.server
import json
import os
import secrets
import socket
import threading
import time
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlsplit

from local_llm._internal import sse as SSE
from local_llm.client import reach as R

#: Name of the thinking-off level (other names = one of the server capability `thinking.efforts`; one level for the whole round -- never switched mid-session: switching = the whole prefix cache is invalidated).
THINKING_OFF = "off"
#: Output cap for one answer (the engine server default is 2048, not enough with thinking on).
MAX_TOKENS = 8192
#: Range of the random seed added.
SEED_MAX = 2 ** 31 - 1
#: Upstream connect / response-header timeout (seconds). Background queue cap 15s + cold prefill (about 2+ minutes at the top of a 64K window).
CONNECT_TIMEOUT_S = 10
HEADER_TIMEOUT_S = 300
#: Max idle time per streaming read (seconds): the engine may send no bytes for a long time while pushing a long prefill.
READ_IDLE_S = 300
#: Max seconds `close()` waits for cut in-flight requests to finish bookkeeping (ones stuck connecting to the proxy / fetching the caller key may notice the cut after that).
CLOSE_DRAIN_S = 5
CHAT_PATH = "/chat/completions"
#: Prefix of the guard endpoint (`Relay.guard_url`; the extension appends `/tool_call` / `/tool_result`).
GUARD_PATH = "/local_llm/guard"


def levels(efforts: Sequence[str]) -> tuple:
    """Thinking levels selectable this round (pure) = off + the levels the server accepts."""
    return (THINKING_OFF,) + tuple(efforts)


#: JSON Schema keys that nest another schema (`single_type_schema` walks down through them).
_SCHEMA_CHILD_MAPS = ("properties", "patternProperties", "$defs", "definitions")
_SCHEMA_CHILD_ONE = ("items", "additionalProperties", "not")
_SCHEMA_CHILD_LISTS = ("anyOf", "oneOf", "allOf", "prefixItems")


def single_type_schema(schema: Any) -> tuple:
    """Tool parameter schema -> `(new schema, number of fixes, number of unfixable unions)` (pure; does not mutate its input). When `type` is an array: if removing `"null"` leaves
    one type -> replace with that string; two or more remain -> leave as is (counted in the third item). Recurses into `properties` / `items` / `anyOf` etc. (`_SCHEMA_CHILD_*`)."""
    if isinstance(schema, list):
        outs = [single_type_schema(x) for x in schema]
        return [o[0] for o in outs], sum(o[1] for o in outs), sum(o[2] for o in outs)
    if not isinstance(schema, dict):
        return schema, 0, 0
    out = dict(schema)
    fixed = unions = 0
    t = out.get("type")
    if isinstance(t, list):
        rest = [x for x in t if x != "null"]
        if len(rest) == 1 and isinstance(rest[0], str):
            out["type"] = rest[0]
            fixed += 1
        else:
            unions += 1
    for k in _SCHEMA_CHILD_MAPS:
        if isinstance(out.get(k), dict):
            m = {}
            for name, sub in out[k].items():
                m[name], f, u = single_type_schema(sub)
                fixed, unions = fixed + f, unions + u
            out[k] = m
    for k in _SCHEMA_CHILD_ONE + _SCHEMA_CHILD_LISTS:
        if isinstance(out.get(k), (dict, list)):
            out[k], f, u = single_type_schema(out[k])
            fixed, unions = fixed + f, unions + u
    return out, fixed, unions


def single_type_tools(tools: Any) -> tuple:
    """Request body `tools` (OpenAI shape: `[{type: function, function: {name, parameters}}]`) -> `(new tools, number fixed, number unfixable)` (pure)."""
    if not isinstance(tools, list):
        return tools, 0, 0
    out, fixed, unions = [], 0, 0
    for t in tools:
        fn = t.get("function") if isinstance(t, dict) else None
        if isinstance(fn, dict) and "parameters" in fn:
            params, f, u = single_type_schema(fn["parameters"])
            t = dict(t, function=dict(fn, parameters=params))
            fixed, unions = fixed + f, unions + u
        out.append(t)
    return out, fixed, unions


def rewrite_body(body: Dict[str, Any], *, thinking: str, switch_field: str, effort_field: str,
                 efforts: Sequence[str], ignored_fields: Sequence[str] = (), max_tokens: int = MAX_TOKENS,
                 seed: Optional[int] = None) -> Dict[str, Any]:
    """Request body from Pi -> request body sent to the proxy (pure). Pins the thinking level (field name / valid levels come from server capabilities), caps output, adds a seed when missing,
    normalizes nullable tool-parameter types to a single type (`single_type_tools`); fields the engine ignores (`ignored_fields`) are dropped; other fields pass through."""
    if thinking not in levels(efforts):
        raise ValueError("thinking must be one of %s (got %r)" % ("/".join(levels(efforts)), thinking))
    out = dict(body or {})
    for k in ignored_fields:
        out.pop(k, None)
    out.pop("reasoning", None)
    if thinking == THINKING_OFF:
        out[switch_field] = False
        out.pop(effort_field, None)
    else:
        out[switch_field] = True
        out[effort_field] = thinking
    mt = out.get("max_tokens")
    out["max_tokens"] = min(int(mt), max_tokens) if isinstance(mt, int) and mt > 0 else max_tokens
    out.pop("max_completion_tokens", None)
    if "seed" not in out and seed is not None:
        out["seed"] = int(seed)
    if "tools" in out:
        out["tools"], _fixed, _unions = single_type_tools(out["tools"])
    return out


def sse_digest(chunks: List[bytes]) -> Dict[str, Any]:
    """Streaming response (SSE) -> `{usage, finish_reason, tool_calls[names], error}` (pure; reads metadata only, keeps no content)."""
    text = b"".join(chunks).decode("utf-8", "replace")
    usage: Dict[str, Any] = {}
    finish = ""
    tools: List[str] = []
    err = ""
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("error"):
            e = obj["error"]
            err = str(e.get("message") if isinstance(e, dict) else e)[:300]
        if isinstance(obj.get("usage"), dict):
            usage = obj["usage"]
        for ch in obj.get("choices") or []:
            if not isinstance(ch, dict):
                continue
            if ch.get("finish_reason"):
                finish = str(ch["finish_reason"])
            delta = ch.get("delta") or ch.get("message") or {}
            for tc in (delta.get("tool_calls") or []) if isinstance(delta, dict) else []:
                fn = (tc or {}).get("function") or {}
                if fn.get("name"):
                    tools.append(str(fn["name"]))
    return {"usage": usage, "finish_reason": finish, "tool_calls": tools, "error": err}


def stream_finished(chunks: List[bytes]) -> bool:
    """Did the SSE stream finish properly (pure): some **whole line** is an end marker, or the last event is already an error (a stream the proxy cut itself gets an error appended).
    Same criterion as the proxy (`_internal/sse`); no substring matching -- when a stream whose answer text contains "[DONE]" / "error" is cut, a substring match would skip appending
    the retryable error event and the Pi session dies outright (pitfall card `docs/pitfalls/internal/sse-eof-before-end-marker-is-a-transport-failure.md`)."""
    tail = b"".join(chunks)[-4096:]
    return SSE.stream_finished(tail) or SSE.stream_errored(tail)


def _emit_retryable(h: http.server.BaseHTTPRequestHandler, why: str) -> None:
    """Append an in-stream error event Pi recognizes as "retryable" to a still-open SSE response (English marker first; knowledge card
    `agent-clients-judge-retry-by-error-message-text`). If it cannot be written (Pi already disconnected), give up."""
    evt = {"error": {"message": "overloaded (HTTP 503, retry after 10s): local relay %s" % why,
                     "type": "overloaded_error", "code": 503}}
    try:
        h.wfile.write(("data: %s\n\n" % json.dumps(evt, ensure_ascii=False)).encode("utf-8"))
        h.wfile.flush()
    except OSError:
        pass


#: The two budget refusal reasons (returned by `budget_verdict`, found in `summary()["last"]["refused"]`; callers use it to tell "request count" from "wall clock").
REFUSE_REQUESTS = "request budget exhausted for this case"
REFUSE_WALLCLOCK = "case wall-clock budget exhausted"
#: Prefix of the ledger row `error` when Pi disconnects (stopped / cancelled) -- not an upstream fault. In-flight requests cut at relay shutdown are booked the same way (followed by `RELAY_CLOSED`).
CLIENT_CLOSED = "client closed the stream"
RELAY_CLOSED = "relay closed while the request was in flight (Pi was stopped)"


def budget_verdict(used: int, limit: int, deadline: Optional[float], now: float) -> str:
    """Whether to let this request through (pure) -> `""` allow / a reason (`REFUSE_*`)."""
    if limit > 0 and used >= limit:
        # Never put the limit number in here: Pi decides retryability from the message text and a number could match its 429 / 503 regex
        return REFUSE_REQUESTS
    if deadline is not None and now >= deadline:
        return REFUSE_WALLCLOCK
    return ""


class Relay:
    """Local relay server. After `start()`, `base_url` / `token` are usable; `begin_case` sets each case's budget.
    `client` = a `local_llm.client.Client` (its address, key and route to the proxy are used); `priority` / `thinking` are required."""

    def __init__(self, client, *, thinking: str, priority: str, log_path: str, max_tokens: int = MAX_TOKENS,
                 guard=None):
        if not priority:
            raise ValueError("priority is required (every request carries an explicit tier)")
        self.client = client
        self.guard = guard                 # a `guard.Guard` or None (None = no guard endpoint)
        self.thinking = thinking
        self.priority = priority
        self.log_path = log_path
        self.max_tokens = int(max_tokens)
        self.token = secrets.token_hex(16)            # for Pi's model requests (goes into Pi's env)
        self.guard_token = secrets.token_hex(16)      # for the guard extension only (never in any env; session passes it via a 0600 file)
        self._stack = contextlib.ExitStack()
        self._srv: Optional[http.server.ThreadingHTTPServer] = None
        self.caps = None
        self.upstream = ""
        self.via = ""
        self.lock = threading.Lock()
        self._cv = threading.Condition(self.lock)     # changes to the in-flight table (`close` waits for it to empty)
        self._closing = False
        self._inflight: List[Dict[str, Any]] = []     # one entry per in-flight request {"sock": upstream socket or None, "aborted": bool}
        self.case = ""
        self.case_limit = 0
        self.case_used = 0
        self.case_deadline: Optional[float] = None
        self.totals = {"requests": 0, "ok": 0, "errors": 0, "prompt_tokens": 0, "completion_tokens": 0,
                       "tool_calls": 0, "refused": 0}
        self.per_case: Dict[str, Dict[str, int]] = {}
        self.last: Dict[str, Any] = {}

    # ── Route + key ──
    def _resolve_upstream(self) -> str:
        ep = self._stack.enter_context(R.endpoint(self.client.route(), base_url=self.client.base_url,
                                                  opener=self.client.opener))
        if ep.failure:
            raise RuntimeError("cannot reach the proxy (%s): %s" % (ep.failure, ep.detail))
        self.via = ep.via
        return ep.base_url.rstrip("/")

    def _key(self, force: bool = False) -> str:
        return self.client.key_fn(force=force)

    @property
    def base_url(self) -> str:
        assert self._srv is not None
        return "http://127.0.0.1:%d/v1" % self._srv.server_address[1]

    @property
    def guard_url(self) -> str:
        assert self._srv is not None
        return "http://127.0.0.1:%d%s" % (self._srv.server_address[1], GUARD_PATH)

    def begin_case(self, case_id: str, *, max_requests: int, deadline: Optional[float]) -> None:
        with self.lock:
            self.case, self.case_limit, self.case_used, self.case_deadline = case_id, int(max_requests), 0, deadline
            self.per_case.setdefault(case_id, {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0,
                                               "tool_calls": 0, "errors": 0})

    def _log(self, row: Dict[str, Any]) -> None:
        try:
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _account(self, row: Dict[str, Any]) -> None:
        with self.lock:
            t = self.totals
            pc = self.per_case.setdefault(row.get("case") or "", {"requests": 0, "prompt_tokens": 0,
                                                                  "completion_tokens": 0, "tool_calls": 0,
                                                                  "errors": 0})
            t["requests"] += 1
            pc["requests"] += 1
            self.last = {"status": row.get("status"), "error": str(row.get("error") or "")[:300]}
            if row.get("status") == 200 and not row.get("error"):
                t["ok"] += 1
            else:
                t["errors"] += 1
                pc["errors"] += 1
            u = row.get("usage") or {}
            for k in ("prompt_tokens", "completion_tokens"):
                v = u.get(k)
                if isinstance(v, int):
                    t[k] += v
                    pc[k] += v
            n = len(row.get("tool_calls") or [])
            t["tool_calls"] += n
            pc["tool_calls"] += n
        self._log(row)

    # ── In-flight requests (`close` must be able to cut them) ──
    def _enter(self, flight: Dict[str, Any]) -> bool:
        """Register an in-flight request; relay already shutting down -> False (never start a new upstream request)."""
        with self._cv:
            if self._closing:
                return False
            self._inflight.append(flight)
            return True

    def _arm(self, flight: Dict[str, Any], sock) -> bool:
        """Record this attempt's upstream socket (`close` uses it to cut); already cut -> False (the caller closes it and does not send the request)."""
        with self._cv:
            flight["sock"] = sock
            return not flight["aborted"]

    def _leave(self, flight: Dict[str, Any]) -> None:
        with self._cv:
            if flight in self._inflight:
                self._inflight.remove(flight)
            self._cv.notify_all()

    def _book_aborted(self, row: Dict[str, Any], t0: float) -> None:
        row.update(error="%s: %s" % (CLIENT_CLOSED, RELAY_CLOSED), ms=int((time.time() - t0) * 1000))
        self._account(row)

    # ── Server ──
    def start(self) -> "Relay":
        """Decide the route (the forward stays open while the relay lives) -> ask server capabilities (the thinking level must be one it accepts) -> start the local server. Failure -> raise (the caller wraps up)."""
        try:
            self.upstream = self._resolve_upstream()
            self.caps = self.client.capabilities(base_url=self.upstream)
            if self.thinking not in levels(self.caps.thinking_efforts):
                raise ValueError("thinking must be one of %s (server capabilities), got %r" % ("/".join(levels(self.caps.thinking_efforts)),
                                                                           self.thinking))
            if self.priority not in self.caps.priorities:
                raise ValueError("priority must be one of %s (server capabilities), got %r" % ("/".join(self.caps.priorities), self.priority))
        except BaseException:
            self._stack.close()          # failed half-way: close the already-open forward (the route via another machine) right away, never leave it to the caller
            raise
        relay = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                return

            def _reply(self, status: int, obj: Dict[str, Any]) -> None:
                data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802
                self._reply(404, {"error": {"message": "local relay: only POST /v1/chat/completions"}})

            def do_POST(self):  # noqa: N802
                received = time.monotonic()
                path = self.path.rstrip("/")
                is_guard = path.startswith(GUARD_PATH + "/")
                want = relay.guard_token if is_guard else relay.token        # the two tokens are not interchangeable
                auth = self.headers.get("authorization") or ""
                if not hmac.compare_digest(auth.encode("utf-8"), ("Bearer %s" % want).encode("utf-8")):
                    self._reply(401, {"error": {"message": "local relay: bad token", "type": "invalid_request_error"}})
                    return
                if is_guard:
                    self._guard(path[len(GUARD_PATH):], received)
                    return
                if not path.endswith(CHAT_PATH):
                    self._reply(404, {"error": {"message": "local relay: only /v1/chat/completions"}})
                    return
                n = int(self.headers.get("content-length") or 0)
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    self._reply(400, {"error": {"message": "local relay: body is not JSON", "type": "invalid_request_error"}})
                    return
                with relay.lock:
                    why = budget_verdict(relay.case_used, relay.case_limit, relay.case_deadline, time.time())
                    case = relay.case
                    if not why:
                        relay.case_used += 1
                if why:
                    with relay.lock:
                        relay.totals["refused"] += 1
                        relay.last = {"status": 400, "error": "", "refused": why}
                    relay._log({"ts": time.time(), "case": case, "status": 400, "refused": why})
                    self._reply(400, {"error": {"message": "local relay: %s — stop now" % why,
                                                "type": "invalid_request_error"}})
                    return
                relay._forward(self, body, case)

            def _guard(self, sub: str, received: float) -> None:
                """Guard endpoint (the extension blocks on any failure, so anything unrecognized here gets a non-200). `received` lets the guard judge the verdict budget."""
                g = relay.guard
                if g is None or sub not in ("/tool_call", "/tool_result"):
                    self._reply(404, {"error": {"message": "local relay: no guard here"}})
                    return
                try:
                    req = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
                    if not isinstance(req, dict):
                        raise ValueError("not an object")
                except ValueError:
                    self._reply(400, {"error": {"message": "local relay: guard body is not a JSON object"}})
                    return
                try:
                    if sub == "/tool_call":
                        verdict = g.on_tool_call(req.get("tool"), req.get("input"), req.get("id"), received=received)
                    else:
                        verdict = g.on_tool_result(req.get("tool"), req.get("content"), req.get("isError"), req.get("id"),
                                                   received=received)
                except Exception as exc:  # noqa: BLE001 -- the guard itself failed: answer a clear 500 (the extension then blocks / withholds); never let the handler thread crash into a disconnect
                    self._reply(500, {"error": {"message": "local relay: guard failed: %s" % type(exc).__name__}})
                    return
                # ASCII escaping: tool results may contain lone surrogates (Pi cuts lines itself and can split them); ensure_ascii=False plus encode would crash right there
                data = json.dumps(verdict).encode("ascii")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self._srv.daemon_threads = True
        threading.Thread(target=self._srv.serve_forever, name="local-llm-relay", daemon=True).start()
        return self

    def _forward(self, h: http.server.BaseHTTPRequestHandler, body: Dict[str, Any], case: str) -> None:
        t0 = time.time()
        row: Dict[str, Any] = {"ts": t0, "case": case, "thinking": self.thinking, "stream": bool(body.get("stream"))}
        _t, fixed, unions = single_type_tools(body.get("tools"))
        if fixed or unions:
            row.update(schema_fixed=fixed, schema_unions=unions)      # counts only (never the tool definitions)
        caps = self.caps
        try:
            out = rewrite_body(body, thinking=self.thinking, switch_field=caps.thinking_switch_field,
                               effort_field=caps.thinking_effort_field, efforts=caps.thinking_efforts,
                               ignored_fields=caps.thinking_ignored_fields, max_tokens=self.max_tokens,
                               seed=secrets.randbelow(SEED_MAX) + 1)
        except ValueError as exc:
            h._reply(400, {"error": {"message": "local relay: %s" % exc}})
            return
        data = json.dumps(out).encode("utf-8")
        flight: Dict[str, Any] = {"sock": None, "aborted": False}
        if not self._enter(flight):                  # relay shutting down: never start a new upstream request
            self._book_aborted(row, t0)
            return
        try:
            self._send_upstream(h, out, data, row, flight, t0)
        finally:
            self._leave(flight)                      # after bookkeeping is done: this is what `close` waits for

    def _send_upstream(self, h: http.server.BaseHTTPRequestHandler, out: Dict[str, Any], data: bytes,
                       row: Dict[str, Any], flight: Dict[str, Any], t0: float) -> None:
        caps = self.caps
        u = urlsplit(self.upstream)
        path = (u.path.rstrip("/") or "") + CHAT_PATH
        resp = None
        conn = None
        for attempt in (0, 1):
            try:
                key = self._key(force=attempt == 1)
            except Exception as exc:  # noqa: BLE001 -- the caller's key callback / 0600 file failed (KeyFile raises KeyError): tell Pi honestly,
                # never let the handler thread crash (Pi would only see a dropped connection and retry 10 times as network jitter). The reason contains no key.
                why = "%s: %s" % (type(exc).__name__, str(exc)[:200])
                row.update(status=401, error="caller key unavailable: " + why, ms=int((time.time() - t0) * 1000))
                self._account(row)
                try:
                    h._reply(401, {"error": {"message": "local relay: caller key unavailable (%s)" % why,
                                             "type": "authentication_error"}})
                except OSError:
                    pass
                return
            conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=CONNECT_TIMEOUT_S)
            sock = None
            try:
                conn.connect()
                # Hold the socket ourselves: with `connection: close`, `conn.sock` is set to None after getresponse (the body is still read from this
                # socket), so taking it from conn.sock later cannot set a read timeout (pitfall card docs/pitfalls/client/http-client-connection-close-nulls-conn-sock.md)
                sock = conn.sock
                if not self._arm(flight, sock):      # check before sending (starting new work): already cut while fetching the key / connecting -> do not send
                    conn.close()
                    self._book_aborted(row, t0)
                    return
                sock.settimeout(HEADER_TIMEOUT_S)
                conn.request("POST", path, body=data, headers={
                    "content-type": "application/json", "authorization": "Bearer %s" % key,
                    "accept": "text/event-stream" if out.get("stream") else "application/json",
                    "connection": "close", caps.priority_header: self.priority})
                resp = conn.getresponse()
            except (OSError, http.client.HTTPException, RuntimeError) as exc:
                conn.close()
                if flight["aborted"]:                # `close` cut this request while it was still waiting for an answer (queued / in prefill)
                    self._book_aborted(row, t0)
                    return
                msg = "%s: %s" % (type(exc).__name__, str(exc)[:200])
                row.update(status=502, error="upstream unreachable: " + msg, ms=int((time.time() - t0) * 1000))
                self._account(row)
                try:
                    h._reply(503, {"error": {"message": "overloaded (HTTP 503, retry after 10s): local relay cannot reach the proxy %s" % msg,
                                             "type": "overloaded_error", "code": 503}})
                except OSError:
                    pass
                return
            if resp.status == 401 and attempt == 0:
                resp.read()
                conn.close()
                continue
            break
        assert resp is not None and conn is not None
        row["status"] = resp.status
        clean = False                                # this upstream request completed fully (stream ended properly / non-stream body read fully)
        try:
            h.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() in ("content-type", "retry-after", "x-request-id"):
                    h.send_header(k, v)
            h.send_header("connection", "close")
            h.end_headers()
            chunks: List[bytes] = []
            if sock is not None:
                sock.settimeout(READ_IDLE_S)
            while True:
                b = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                if not b:
                    break
                chunks.append(b)
                h.wfile.write(b)
                h.wfile.flush()
            if out.get("stream"):
                row.update(sse_digest(chunks))
                clean = stream_finished(chunks)
                if resp.status == 200 and not clean and not row.get("error") and not flight["aborted"]:
                    # the stream broke before the end marker (upstream / proxy cut it, connection closed): append an in-stream error event with an English retry marker for Pi
                    row["error"] = "upstream stream ended before [DONE]"
                    _emit_retryable(h, "upstream stream ended before the end marker")
            else:
                try:
                    obj = json.loads(b"".join(chunks) or b"{}")
                    clean = True
                    row["usage"] = obj.get("usage") or {}
                    ch = (obj.get("choices") or [{}])[0]
                    row["finish_reason"] = ch.get("finish_reason") or ""
                    row["tool_calls"] = [((t or {}).get("function") or {}).get("name") for t in
                                         ((ch.get("message") or {}).get("tool_calls") or [])]
                    if obj.get("error"):
                        row["error"] = str(obj["error"])[:300]
                except ValueError:
                    pass
            if resp.status != 200 and not row.get("error"):
                row["error"] = b"".join(chunks)[:300].decode("utf-8", "replace")
        except (BrokenPipeError, ConnectionResetError) as exc:
            row["error"] = "%s: %s" % (CLIENT_CLOSED, type(exc).__name__)     # Pi disconnected (stopped / cancelled)
        except (socket.timeout, OSError, http.client.HTTPException) as exc:
            # the upstream stream broke mid-way: append an in-stream error event with an English retry marker for Pi (it judges retryability by message text; without it the session dies,
            # knowledge card agent-clients-judge-retry-by-error-message-text)
            row["error"] = "upstream stream broke: %s" % type(exc).__name__
            if out.get("stream") and not flight["aborted"]:
                _emit_retryable(h, "upstream stream broke mid-way (%s)" % type(exc).__name__)
        finally:
            conn.close()
            if flight["aborted"] and not clean:      # cut by `close` half-way through reading: Pi was stopped, never book it as an upstream stream break
                row["error"] = "%s: %s" % (CLIENT_CLOSED, RELAY_CLOSED)
            row["ms"] = int((time.time() - t0) * 1000)
            self._account(row)

    def close(self) -> None:
        """Shutdown ("Shutdown" in the module docstring): cut in-flight upstream requests, start no new ones -> close the local server -> wait at most `CLOSE_DRAIN_S` for them to finish bookkeeping.
        Idempotent."""
        with self._cv:
            self._closing = True
            for f in self._inflight:
                f["aborted"] = True
            socks = [f["sock"] for f in self._inflight if f["sock"] is not None]
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)     # handler threads blocked waiting for an answer / reading the stream wake up right away; the proxy sees the connection drop
            except OSError:
                pass
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
            self._srv = None
        with self._cv:
            self._cv.wait_for(lambda: not self._inflight, timeout=CLOSE_DRAIN_S)
        self._stack.close()

    def summary(self) -> Dict[str, Any]:
        with self.lock:
            return {"thinking": self.thinking, "priority": self.priority, "upstream": self.upstream,
                    "via": self.via, "totals": dict(self.totals), "last": dict(self.last),
                    "per_case": {k: dict(v) for k, v in self.per_case.items()}}
