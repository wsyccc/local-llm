# -*- coding: utf-8 -*-
"""local_llm.serve.proxy -- the **minimal** auth-forwarding layer in front of the engine (stdlib, no third-party deps).

Why it exists: the engine (mlx-dspark / mlx-vlm) supports only **one** `--api-key`, while the service has several callers (deployment config `callers`) that need "one key each,
separate logs" => the engine listens only on 127.0.0.1; the proxy listens on the LAN, identifies callers by key, accounts separately and queues fairly.

## How each request flows (criteria live in `config` / the deployment config; this only executes them)
1. Source IP not in the deployment config's `allowed_peers` -> 403 (pf is the second layer; this layer blocks even before pf is installed).
2. Path: `config.classify_path` -> open (`/healthz` answered by the proxy, `/health` forwarded to the engine, `/v1/capabilities` answered by the proxy) / forward / embed /
   deny (403; `/admin/*` model swap and `/metrics` cross-caller stats are never exposed).
3. forward: unknown key -> 401; known -> swap in the engine key and forward, **passing through** status / headers / body as is (streams flushed chunk by chunk).
   Generation paths (`config.GENERATION_PATHS`) go through the scheduler `sched` first: fair per-caller queueing, at most `config.ENGINE_SLOTS` in the engine at once;
   priority from header `config.PRIORITY_HEADER` (absent = the caller's declared priority, unrecognized -> 400); quota full -> 429, queue timeout -> 503, both with
   `Retry-After` and a machine-readable `reason` (`config.REASONS`); an interactive arrival while a streaming background request runs -> preemption (its engine connection is dropped and the engine cancels on the spot;
   its client gets 503, or an error event in the stream if it was already emitting, both with retry_after).
   embed (`config.EMBED_PATHS`): only for callers with an `embed` rule in the deployment config; accepted / answered per the OpenAI embeddings spec
   (`embedgate.openai_request` / `openai_response`), through embedding's own scheduler first (queries before bulk, callers take turns),
   then handed to `embedgate.Supervisor` (launches the embedding worker on demand; bulk yields to generation / heavy host work) -- ⛔ never forwarded to the generation engine.
   web_search (`config.WEB_SEARCH_PATHS`): only for callers with a `web_search` rule in the deployment config; handed entirely to `websearch.Gate`
   (query checks, search gate, call caps, ssh to SearXNG on the NAS, result normalization; design doc docs/design/websearch.md) -- ⛔ never forwarded to the generation engine.
4. Every forward / embed / web_search request writes one usage log line (`usage`, one file per caller); rejections go to `denied/` (no keys recorded).
- Engine unreachable -> 503 (`Retry-After: config.ENGINE_DOWN_RETRY_AFTER_S`), ⛔ never fabricates an answer for the engine. Client disconnects midway -> close the engine connection.
- Stream cut before its end marker while the client is still there (engine restart / crash, preemption, proxy shutting down) -> append an error event to the stream (with retry_after),
  ⛔ never hand the client a bare EOF (the client would treat it as a "bad answer").
- Shutdown (SIGINT / SIGTERM) -> `drain` (see the comment on `config.PROXY_DRAIN_S`).
- Every response is `Connection: close` (one request per connection; no keep-alive state to manage).
"""
from __future__ import annotations

import datetime as _dt
import http.client
import itertools
import json
import os
import select
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, Optional, Sequence, Tuple

from local_llm import models as M
from local_llm._internal import sse as SSE
from local_llm.serve import capabilities as CAP
from local_llm.serve import config as C
from local_llm.serve import embedgate as EG
from local_llm.serve import keys as K
from local_llm.serve import sched as S
from local_llm.serve import usage as U
from local_llm.serve import websearch as WS

#: Request body cap (requests with base64 images can be several MB; anything larger is most likely misuse).
MAX_BODY = 32 * 1024 * 1024
#: Read timeout towards the engine (long-context prefill can take minutes; mlx-dspark streams a heartbeat every 15s).
ENGINE_TIMEOUT_S = 1800.0
#: Bytes of response head / tail kept for usage extraction.
HEAD_KEEP = 16 * 1024
TAIL_KEEP = 64 * 1024
#: Hop-by-hop headers not passed downstream / upstream.
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "host", "content-length"}
#: Auth headers not passed to the engine (replaced by the engine key) + priority headers meant for the proxy only.
AUTH_HEADERS = {"authorization", "x-api-key", C.PRIORITY_HEADER.lower(), C.QUEUE_BUDGET_HEADER.lower()}
ANTHROPIC_PATHS = C.ANTHROPIC_PATHS
#: After shutdown, max seconds to wait for scheduler events to reach disk (a line takes microseconds; this only guards against a stuck disk delaying exit).
SCHED_LOG_FLUSH_S = 0.5


def client_message(why: str, *, status: int, retry_after_s: int) -> str:
    """The `message` given to the caller when the proxy itself rejects / cuts a request (pure function): a generic English tag + status code + when to retry, followed by the human-readable reason.
    Why the English tag: many agent clients decide "retryable or not" only from the **message text** (matching overloaded / rate limit / 429 / 503 …),
    ignoring `type` / `code` / `retry_after` -- measured: Pi 1.4.0 (`pi-ai/utils/retry.js::isRetryableAssistantError`) judged an untagged
    preemption event non-retryable and the whole agent session ended in error (E1, 2026-10-22). `local_llm.client` only reads `reason` / `code` /
    `retry_after` and is unaffected."""
    tag = "rate limit exceeded" if status == 429 else "overloaded"
    return "%s (HTTP %d, retry after %ds): %s" % (tag, int(status), int(retry_after_s), why)


def busy_error_body(route: str, *, message: str, status: int, retry_after_s: int, reason: str) -> dict:
    """JSON returned when the scheduler rejects (429 / 503) / a request is preempted before any response (503) (pure function): Anthropic-shape paths get Anthropic's error envelope
    (`{"type": "error", "error": {type, message}}`), others the OpenAI shape; both carry `retry_after` (same as the `Retry-After` header).
    `message` is wrapped by `client_message`; `reason` ∈ `config.REASONS` (machine-readable; clients map it to a stop reason)."""
    etype = "rate_limit_error" if status == 429 else "overloaded_error"
    msg = client_message(message, status=status, retry_after_s=retry_after_s)
    if route in ANTHROPIC_PATHS:
        return {"type": "error", "error": {"type": etype, "message": msg, "retry_after": retry_after_s, "reason": reason}}
    return {"error": {"message": msg, "type": etype, "code": status, "retry_after": retry_after_s, "reason": reason}}


def stream_error_event(route: str, *, message: str, status: int, retry_after_s: int, reason: str) -> bytes:
    """The SSE event appended once a stream has started, to tell the client "this was cut, try again in a while" (pure function).
    An empty event boundary goes first: at the moment of the cut the engine's last chunk may be only half an event; without it the two stick together and neither parses.
    `message` is likewise wrapped by `client_message`."""
    msg = client_message(message, status=status, retry_after_s=retry_after_s)
    if route in ANTHROPIC_PATHS:
        obj = {"type": "error", "error": {"type": "overloaded_error", "message": msg, "retry_after": retry_after_s,
                                          "reason": reason}}
        return b"\n\nevent: error\ndata: " + json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n\n"
    obj = {"error": {"message": msg, "type": "overloaded_error", "code": status, "retry_after": retry_after_s,
                     "reason": reason}}
    return b"\n\ndata: " + json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n\n"


#: Reasons used in the error event / 503 when a stream is cut (`client_message` prepends the English tag; `localllm` reads only `code` / `retry_after`).
RESTART_WHY = "the proxy is restarting (code swap); try again shortly"
ENGINE_CUT_WHY = "the engine disconnected before this stream finished (engine restart / crash?)"


#: Is the stream's last event already an error (criterion `_internal/sse.stream_errored`, shared with the Pi relay).
#: Yes -> the proxy doesn't append its own (callers stop at the first error; another one is just noise).
stream_errored = SSE.stream_errored


def cut_notice(*, finished: bool, disconnected: bool, preempted: bool, closing: bool, sse: bool,
               errored: bool, preempt_why: str = "", preempt_retry_after_s: int = 0) -> Tuple[str, int, str]:
    """At the end of forwarding, does this stream count as "cut" and what should the client get (pure function) -> `(why, retry_after_s, reason)`; `("", 0, "")` = nothing.
    - finished normally / client left on its own -> nothing;
    - preempted by interactive -> the preemption reason + `PREEMPTED_RETRY_AFTER_S` (written on the ticket by the scheduler);
    - proxy shutting down -> `RESTART_WHY` + `config.RESTART_RETRY_AFTER_S`;
    - none of those, it's SSE, and the last event isn't an error -> the engine cut it itself (restart / crash) -> `ENGINE_CUT_WHY` + `config.ENGINE_DOWN_RETRY_AFTER_S`.
    Non-SSE responses (non-streaming, with Content-Length) get nothing here: a caller reading a short body already knows the transport broke."""
    if finished or disconnected:
        return "", 0, ""
    if preempted:
        return preempt_why, int(preempt_retry_after_s), C.REASON_PREEMPTED
    if closing:
        return RESTART_WHY, C.RESTART_RETRY_AFTER_S, C.REASON_RESTARTING
    if sse and not errored:
        return ENGINE_CUT_WHY, C.ENGINE_DOWN_RETRY_AFTER_S, C.REASON_ENGINE_CUT
    return "", 0, ""


class KeyRing:
    """Identifies callers by **hash** (the forwarding layer holds no caller's plaintext key).

    - Hashes come from `<caller>.sha256` in the key dir, re-read when the mtime changes (no restart after rotating with `serve keys set-hash`).
    - Callers with `hash_refresh_cmd` in the deployment config (source of truth elsewhere): `refresh` runs that command every `REFRESH_S` to refresh the cache;
      an unrecognized key in a request triggers another rate-limited (`MISS_REFRESH_S`) refresh -- a key just rotated at the source is recognized quickly; refresh fails -> cache used, service stays up.
    """
    REFRESH_S = 600
    MISS_REFRESH_S = 60

    def __init__(self, key_dir: str = "", *, callers: Sequence[str] = (), real_callers: Sequence[str] = (),
                 refreshers: Optional[Dict[str, Callable[[], dict]]] = None,
                 static: Optional[Dict[str, str]] = None):
        self.key_dir = key_dir
        self.callers = tuple(callers)
        #: Which callers `ready()` reports (probe callers excluded).
        self.real_callers = tuple(real_callers) or self.callers
        self.refreshers = dict(refreshers or {})
        self._static = dict(static or {})
        self._cache: Dict[str, str] = {}
        self._stamp = None
        self._last_refresh = 0.0
        self._last_miss_refresh = 0.0
        self._lock = threading.Lock()

    @classmethod
    def static(cls, keys: Dict[str, str]) -> "KeyRing":
        """For tests: given plaintext -> hash computed on the spot (no files touched, no refresh command run)."""
        return cls(callers=tuple(keys), static={c: K.sha256_hex(k) for c, k in keys.items()})

    @classmethod
    def for_deploy(cls, deploy) -> "KeyRing":
        refreshers = {n: K.cmd_fetcher(c.hash_refresh_cmd) for n, c in deploy.callers.items() if c.hash_refresh_cmd}
        return cls(deploy.key_dir, callers=deploy.caller_names(), real_callers=deploy.caller_names(with_probe=False),
                   refreshers=refreshers)

    def _files_stamp(self):
        out = []
        for c in self.callers:
            try:
                out.append(os.stat(K.hash_file(self.key_dir, c)).st_mtime_ns)
            except OSError:
                out.append(None)
        return tuple(out)

    def hashes(self) -> Dict[str, str]:
        if self._static:
            return dict(self._static)
        stamp = self._files_stamp()
        with self._lock:
            if stamp != self._stamp:
                self._cache = K.caller_hashes(self.key_dir, self.callers)
                self._stamp = stamp
            return dict(self._cache)

    def refresh(self, *, why: str = "scheduled") -> Dict[str, Dict[str, object]]:
        out: Dict[str, Dict[str, object]] = {}
        if not self.key_dir:
            return out
        for caller, fetch in self.refreshers.items():
            r = K.refresh_hash(self.key_dir, caller, fetch)
            out[caller] = r
            if r.get("error"):
                print(f"[local-llm-proxy] {caller} key hash ({why}) not refreshed: {r['error']} -> using local cache"
                      f" ({'present' if r.get('sha256') else 'absent'})", file=sys.stderr, flush=True)
        self._last_refresh = time.time()
        return out

    def caller_for(self, presented: str) -> str:
        got = C.caller_for_hash(presented, self.hashes())
        if got or not presented or not self.refreshers:
            return got
        now = time.time()
        with self._lock:
            if now - self._last_miss_refresh < self.MISS_REFRESH_S:
                return ""
            self._last_miss_refresh = now
        self.refresh(why="unrecognized key")
        return C.caller_for_hash(presented, self.hashes())

    def ready(self) -> Dict[str, bool]:
        h = self.hashes()
        return {c: c in h for c in self.real_callers}

    def start_refresher(self) -> None:
        if not self.refreshers:
            return

        def loop():
            while True:
                time.sleep(self.REFRESH_S)
                try:
                    self.refresh()
                except Exception as e:  # noqa: BLE001  the refresh thread must never die
                    print(f"[local-llm-proxy] refresh thread error: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        threading.Thread(target=loop, name="key-hash-refresh", daemon=True).start()


class Settings:
    """Runtime parameters of the proxy. `deploy` = the deployment config (`deploycfg.Deploy`); in tests `engine` / `allowed` can be swapped for local loopback + a fake engine."""

    def __init__(self, *, deploy, engine_key: str, keyring: KeyRing, usage_root: str,
                 engine: Optional[Tuple[str, int]] = None, allowed: Optional[Sequence[str]] = None,
                 pin_model: str = "", sched: Optional[S.Scheduler] = None,
                 embed: Optional["EG.Supervisor"] = None, embed_sched: Optional[S.Scheduler] = None,
                 web_search: Optional["WS.Gate"] = None):
        self.deploy = deploy
        self.engine = engine if engine is not None else (C.ENGINE_HOST, deploy.engine_port)
        self.engine_key = engine_key
        self.keyring = keyring
        self.usage_root = usage_root
        self.allowed = tuple(allowed) if allowed is not None else deploy.allowed()
        self.profile = deploy.profile.name
        self.pin_model = pin_model
        #: How the engine side spells the thinking field (model profile `wire`; None = the engine reads the caller's format directly, no translation).
        self.wire = deploy.model.wire
        self.thinking = deploy.model.thinking
        #: Scheduler events on disk (`<usage_root>/sched/<day>.jsonl`; reconstruct later who held the slot, who starved, who was preempted, `usage.SchedLog`).
        self.sched_log = U.SchedLog(usage_root)
        self.sched = sched if sched is not None else S.Scheduler(caps=deploy.caller_max_pending())
        if self.sched.on_event is None:
            self.sched.on_event = self.sched_log.emit
        #: Embedding worker supervisor (None = this proxy offers no embedding -> those paths return 404).
        self.embed = embed
        #: Fair per-caller queueing for embedding (one slot = the worker is serial; priority mapping `config.EMBED_SCHED_PRIORITY`).
        self.embed_sched = embed_sched if embed_sched is not None else S.Scheduler(
            slots=1, caps=deploy.embed_max_pending(), max_wait_s=C.EMBED_QUEUE_WAIT_MAX_S,
            retry_after_s=C.EMBED_RETRY_AFTER_S, retry_after_max_s=C.EMBED_RETRY_AFTER_MAX_S,
            est_hold_s=C.EMBED_EST_HOLD_S, priorities=C.EMBED_SCHED_PRIORITIES)
        #: Web search gate (None = this proxy offers no web search -> that path returns 404).
        self.web_search = web_search
        self.started = time.time()
        self._pruned_day = ""
        self._lock = threading.Lock()
        #: How many **generation** requests are in the engine right now (bulk embedding yields to generation by it, `embedgate.admission`).
        self._inflight = 0
        #: Shutting down (`drain`): in-flight forwards treat "cut" as a restart and give the client a 503.
        self.closing = threading.Event()
        #: In-flight forwards: id -> function that drops its engine connection (None = not connected yet). `drain` waits on / cuts by it.
        self._active: Dict[int, Optional[Callable[[], None]]] = {}
        self._active_ids = itertools.count(1)

    def inflight(self) -> int:
        with self._lock:
            return self._inflight

    def _bump(self, d: int) -> None:
        with self._lock:
            self._inflight = max(0, self._inflight + d)

    def track(self) -> int:
        with self._lock:
            aid = next(self._active_ids)
            self._active[aid] = None
            return aid

    def set_cutter(self, aid: int, fn: Callable[[], None]) -> None:
        with self._lock:
            if aid in self._active:
                self._active[aid] = fn

    def untrack(self, aid: int) -> None:
        with self._lock:
            self._active.pop(aid, None)

    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def cut_all(self) -> int:
        """Drop every in-flight forward's engine connection (last step of shutdown) -> how many were cut."""
        with self._lock:
            fns = [f for f in self._active.values() if f is not None]
        for f in fns:
            S._safe(f)
        return len(fns)

    def maybe_prune(self) -> None:
        today = _dt.datetime.now(_dt.timezone.utc).date()
        with self._lock:
            if self._pruned_day == today.isoformat():
                return
            self._pruned_day = today.isoformat()
        U.prune(self.usage_root, today)


def _today() -> str:
    return _dt.datetime.now(_dt.timezone.utc).date().isoformat()


def engine_health(settings: Settings, timeout: Optional[float] = None) -> dict:
    """Ask the engine `/health` -> `{reachable, ok, status, model, mode}` (status fields only). Timeout defaults to `config.ENGINE_HEALTH_TIMEOUT_S`
    (read at call time: the prober's timeout derives from it, see `health.probe_timeout_s`)."""
    conn = http.client.HTTPConnection(*settings.engine,
                                      timeout=C.ENGINE_HEALTH_TIMEOUT_S if timeout is None else timeout)
    try:
        conn.request("GET", "/health", headers={"Authorization": f"Bearer {settings.engine_key}"})
        r = conn.getresponse()
        raw = r.read(1 << 20)
        try:
            j = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            j = {}
        st = str(j.get("status") or "")
        return {"reachable": True, "http": r.status, "ok": r.status == 200 and st in ("ok", "healthy"),
                "status": st, "model": j.get("model") or j.get("loaded_model"), "mode": j.get("mode")}
    except (OSError, http.client.HTTPException) as e:
        return {"reachable": False, "ok": False, "error": f"{type(e).__name__}: {e}"}
    finally:
        conn.close()


def make_handler(settings: Settings):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "local-llm-proxy"

        def log_message(self, fmt, *args):  # the usage log replaces the access log; stderr keeps only errors
            pass

        # ── helpers ──
        def _json(self, status: int, obj: dict, extra: Optional[Dict[str, str]] = None) -> int:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True
            return len(body)

        def _deny(self, status: int, why: str, etype: str) -> None:
            U.append(U.denied_path(settings.usage_root, _today()),
                     {"ts": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                      "peer": self.client_address[0], "method": self.command,
                      "path": C.route_of(self.path), "status": status, "why": why})
            self._json(status, {"error": {"message": why, "type": etype, "code": status}})

        def _read_body(self) -> Optional[bytes]:
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                self._deny(411, "request body needs Content-Length (chunked request bodies not accepted)", "invalid_request_error")
                return None
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0 or n > MAX_BODY:
                self._deny(413, f"invalid request body size (max {MAX_BODY} bytes)", "invalid_request_error")
                return None
            return self.rfile.read(n) if n else b""

        # ── entry points ──
        def do_GET(self):
            self._handle()

        def do_POST(self):
            self._handle()

        def do_OPTIONS(self):
            self._deny(405, "OPTIONS not supported (this service is not for browsers)", "invalid_request_error")

        def _handle(self):
            if not C.peer_allowed(self.client_address[0], settings.allowed):
                return self._deny(403, "source address not on the allowlist", "permission_error")
            kind = C.classify_path(self.path)
            route = C.route_of(self.path)
            if kind == "deny":
                return self._deny(403 if route.startswith("/admin") or route == "/metrics" else 404,
                                  f"path not exposed: {route}", "permission_error")
            if kind == "open":
                if route == "/healthz":
                    eh = engine_health(settings)
                    out = {"ok": bool(eh.get("ok")), "proxy": "ok", "engine": eh, "profile": settings.profile,
                           "model": settings.deploy.model.id,
                           "callers": settings.keyring.ready(), "queue": settings.sched.snapshot(),
                           "uptime_s": int(time.time() - settings.started)}
                    if settings.embed is not None:
                        out["embed"] = dict(settings.embed.status(), queue=settings.embed_sched.snapshot())
                    if settings.web_search is not None:
                        out["web_search"] = settings.web_search.status()      # ⛔ no live search: only the gate's counters and latest outcome
                    return self._json(200 if eh.get("ok") else 503, out)
                if route == C.CAPABILITIES_PATH:
                    return self._json(200, CAP.build(settings.deploy))      # public facts: no engine call, no key
                return self._forward(caller="", body=b"", log=False)       # /health: forwarded to the engine, not accounted
            if kind == "embed" and settings.embed is None:
                return self._deny(404, "this proxy does not offer embedding", "not_found")
            if kind == "web_search" and settings.web_search is None:
                return self._deny(404, "this proxy does not offer web search (no web_search in the deployment config)", "not_found")
            caller = settings.keyring.caller_for(C.presented_key(self.headers))
            if not caller:
                return self._deny(401, "invalid api key", "authentication_error")
            if kind == "embed" and caller not in settings.deploy.embed_callers():
                return self._deny(403, "caller %s may not use embedding (only %s)" % (
                    caller, "/".join(settings.deploy.embed_callers())),
                                  "permission_error")
            if kind == "embed" and self.command != "POST":
                return self._deny(405, "embedding accepts POST only", "invalid_request_error")
            if kind == "web_search" and caller not in settings.deploy.web_search_callers():
                return self._deny(403, "caller %s may not use web search (deployment config callers.%s.web_search not set)" % (caller, caller),
                                  "permission_error")
            if kind == "web_search" and self.command != "POST":
                return self._deny(405, "web search accepts POST only", "invalid_request_error")
            priority, queue_cap = "", None
            if kind == "web_search":
                queue_cap, qerr = C.queue_budget_of(self.headers.get(C.QUEUE_BUDGET_HEADER))
                if qerr:
                    return self._deny(400, qerr, "invalid_request_error")
            if route in C.GENERATION_PATHS:
                priority, perr = C.priority_of(caller, self.headers.get(C.PRIORITY_HEADER),
                                               settings.deploy.caller_default_priority())
                if perr:
                    return self._deny(400, perr, "invalid_request_error")
                queue_cap, qerr = C.queue_budget_of(self.headers.get(C.QUEUE_BUDGET_HEADER))
                if qerr:
                    return self._deny(400, qerr, "invalid_request_error")
            body = self._read_body() if self.command == "POST" else b""
            if body is None:
                return
            if kind == "embed":
                return self._embed(caller=caller, body=body)
            if kind == "web_search":
                return self._web_search(caller=caller, body=body, queue_cap=queue_cap)
            self._forward(caller=caller, body=body, log=True, priority=priority, queue_cap=queue_cap)

        def _client_gone(self) -> bool:
            """Is the client still there while queued: readable and peeking EOF = gone (still sending data / unknown both count as present)."""
            s = self.connection
            try:
                r, _w, _x = select.select([s], [], [], 0)
                if not r:
                    return False
                return s.recv(1, socket.MSG_PEEK) == b""
            except (BlockingIOError, InterruptedError):
                return False
            except OSError:
                return True

        def _embed(self, *, caller: str, body: bytes):
            t0 = time.monotonic()
            prio = EG.priority_of(self.headers)
            status, headers, raw, meta, err = 500, {}, b"", {}, ""
            queue, queue_wait_ms = None, None
            wbody, enc, berr = EG.openai_request(body, settings.deploy.callers[caller].embed)   # this caller's EmbedRule
            ticket: Optional[S.Ticket] = None
            if berr:
                status, err = 400, berr
                raw = json.dumps({"error": {"message": berr, "type": "invalid_request_error", "code": 400}},
                                 ensure_ascii=False).encode("utf-8")
            else:
                ticket = settings.embed_sched.acquire(caller, C.EMBED_SCHED_PRIORITY[prio], preemptible=False,
                                                      client_gone=self._client_gone)
                queue, queue_wait_ms = ticket.outcome, ticket.queue_wait_ms
                if ticket.outcome == S.GONE:
                    status, err = 499, ticket.why
                elif ticket.outcome != S.ADMITTED:
                    status, err = ticket.status, ticket.why
                    headers = {"Retry-After": str(ticket.retry_after_s)}
                    raw = json.dumps(busy_error_body(C.route_of(self.path), message=ticket.why, status=ticket.status,
                                                     retry_after_s=ticket.retry_after_s,
                                                     reason=S.REASON_OF.get(ticket.outcome, "")),
                                     ensure_ascii=False).encode()
                else:
                    try:
                        status, headers, raw, meta = settings.embed.handle(wbody, priority=prio,
                                                                           engine_inflight=settings.inflight())
                        raw = EG.openai_response(raw, enc) if status == 200 else raw
                    except Exception as e:  # noqa: BLE001 -- even if the supervisor blows up, answer rather than leave the caller hanging
                        err = "embedding supervisor error: %s: %s" % (type(e).__name__, e)
                        print("[local-llm-proxy] %s" % err, file=sys.stderr, flush=True)
                        status, raw = 500, json.dumps({"error": {"message": err, "code": 500}},
                                                      ensure_ascii=False).encode()
                    finally:
                        settings.embed_sched.release(ticket, done=True)
            if ticket is not None and ticket.outcome == S.GONE:      # client left while queued: nobody to receive the response
                self.close_connection = True
                settings.maybe_prune()
                U.append(U.day_path(settings.usage_root, caller, _today()), U.record(
                    caller=caller, method=self.command, path=C.route_of(self.path), status=status,
                    duration_ms=int((time.monotonic() - t0) * 1000), ttfb_ms=None, stream=False,
                    model="embed:%s:%s" % (settings.embed.model.name, prio), req_bytes=len(body), resp_bytes=0,
                    usage=U.extract("", b"", b""), disconnected=True, priority=prio, queue=queue,
                    queue_wait_ms=queue_wait_ms, error=err))
                return
            sent = 0
            try:
                self.send_response(status)
                self.send_header("Content-Type", headers.get("Content-Type") or "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                for k, v in headers.items():
                    if k.lower() not in ("content-type", "content-length", "connection"):
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)
                sent = len(raw)
            except (BrokenPipeError, ConnectionResetError, socket.timeout):
                pass
            self.close_connection = True
            settings.maybe_prune()
            us = U.extract("application/json", b"", raw[-TAIL_KEEP:], complete=len(raw) <= TAIL_KEEP)
            U.append(U.day_path(settings.usage_root, caller, _today()), U.record(
                caller=caller, method=self.command, path=C.route_of(self.path), status=status,
                duration_ms=int((time.monotonic() - t0) * 1000), ttfb_ms=None, stream=False,
                model="embed:%s:%s" % (settings.embed.model.name, prio), req_bytes=len(body), resp_bytes=sent,
                usage=us, priority=prio, queue=queue, queue_wait_ms=queue_wait_ms,
                error=err or meta.get("deferred") or ""))

        def _web_search(self, *, caller: str, body: bytes, queue_cap: Optional[float]):
            """Web search: handed entirely to `websearch.Gate.handle` (design doc docs/design/websearch.md §4); this only responds + accounts.
            In-flight searches are registered as cancellable (shutdown `drain` deadline -> cancel flag set -> the whole ssh process group is killed). ⛔ Queries / results never go into the usage log."""
            t0 = time.monotonic()
            route = C.route_of(self.path)
            cancel = threading.Event()
            aid = settings.track()
            settings.set_cutter(aid, cancel.set)
            try:
                out = settings.web_search.handle(caller, body, client_gone=self._client_gone, wait_cap_s=queue_cap,
                                                 cancel=cancel, closing=settings.closing.is_set)
            except Exception as e:  # noqa: BLE001 -- even if the gate blows up, answer rather than leave the caller hanging
                print("[local-llm-proxy] web search gate error: %s: %s" % (type(e).__name__, e), file=sys.stderr, flush=True)
                out = WS.Outcome(500, why="web search gate error: %s" % type(e).__name__, kind="internal")
            finally:
                settings.untrack(aid)
            sent, disconnected = 0, out.queue == S.GONE
            if not disconnected:
                extra = {"Retry-After": str(out.retry_after_s)} if out.retry_after_s else {}
                if out.status == 200:
                    payload = out.payload or {}
                elif out.status in (429, 503):
                    payload = busy_error_body(route, message=out.why, status=out.status,
                                              retry_after_s=int(out.retry_after_s or 0), reason=out.reason)
                else:
                    err = {"message": out.why, "type": "search_error" if out.status >= 500 else "invalid_request_error",
                           "code": out.status, "kind": out.kind}
                    if out.reason:
                        err["reason"] = out.reason
                    payload = {"error": err}
                try:
                    sent = self._json(out.status, payload, extra)
                except (BrokenPipeError, ConnectionResetError, socket.timeout):
                    disconnected = True
            self.close_connection = True
            settings.maybe_prune()
            U.append(U.day_path(settings.usage_root, caller, _today()), U.record(
                caller=caller, method=self.command, path=route, status=out.status,
                duration_ms=int((time.monotonic() - t0) * 1000), ttfb_ms=None, stream=False,
                model="web_search:%s" % (out.purpose or "-"), req_bytes=len(body), resp_bytes=sent,
                usage=U.extract("", b"", b""), disconnected=disconnected, priority=None, queue=out.queue,
                queue_wait_ms=out.queue_wait_ms, error="" if out.status == 200 else "%s %s" % (out.kind or out.reason,
                                                                                               out.why)))

        def _forward(self, *, caller: str, body: bytes, log: bool, priority: str = "",
                     queue_cap: Optional[float] = None):
            t0 = time.monotonic()
            req_bytes = len(body)
            meta = {"model": "", "stream": None}
            if body:
                try:
                    j = json.loads(body.decode("utf-8", "replace"))
                except ValueError:
                    j = None
                if isinstance(j, dict):
                    meta["model"] = str(j.get("model") or "")[:80]
                    meta["stream"] = bool(j.get("stream")) if "stream" in j else False
                    out = j
                    if settings.pin_model and j.get("model") != settings.pin_model:
                        out = dict(out, model=settings.pin_model)    # callers can't switch the model (see config.served_model)
                    if settings.wire is not None and C.route_of(self.path) in C.THINKING_WIRE_PATHS:
                        # the engine doesn't read the caller's thinking field (Strata ignores top-level enable_thinking, no level = thinks at low): translate per the model profile
                        out = M.engine_body(settings.wire, settings.thinking, out)
                    if out != j:
                        body = json.dumps(out, ensure_ascii=False).encode("utf-8")
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in HOP and k.lower() not in AUTH_HEADERS}
            headers["Authorization"] = f"Bearer {settings.engine_key}"
            if body or self.command == "POST":
                headers["Content-Length"] = str(len(body))
            route = C.route_of(self.path)
            ticket: Optional[S.Ticket] = None
            if priority:
                ticket = settings.sched.acquire(caller, priority, preemptible=bool(meta["stream"]),
                                                client_gone=self._client_gone, wait_cap_s=queue_cap)
                if ticket.outcome != S.ADMITTED:
                    sent, status = 0, ticket.status or 499          # 499 = the client left on its own while queued (nobody to receive the response)
                    if ticket.outcome != S.GONE:
                        sent = self._json(ticket.status, busy_error_body(
                            route, message=ticket.why, status=ticket.status, retry_after_s=ticket.retry_after_s,
                            reason=S.REASON_OF.get(ticket.outcome, "")), {"Retry-After": str(ticket.retry_after_s)})
                    if log:
                        self._log(caller=caller, t0=t0, status=status, ttfb=None, meta=meta, req_bytes=req_bytes,
                                  sent=sent, usage=U.extract("", b"", b""), disconnected=ticket.outcome == S.GONE,
                                  err=ticket.why, priority=priority, queue=ticket.outcome,
                                  queue_wait_ms=ticket.queue_wait_ms)
                    return
            # each write to the client may block at most CLIENT_STALL_S: a connected but non-reading client would hold the only engine slot and jam both sides
            # (write timeout -> treated as client disconnect -> engine connection dropped, slot released). The request body is fully read before this.
            self.connection.settimeout(C.CLIENT_STALL_S)
            conn = http.client.HTTPConnection(*settings.engine, timeout=ENGINE_TIMEOUT_S)
            status, ttfb, sent, disconnected, err = 0, None, 0, False, ""
            head, tail, ctype = b"", b"", ""
            finished = False
            if log:
                settings._bump(+1)                      # generation in flight (bulk embedding yields by it)
            aid = settings.track()
            try:
                try:
                    if (ticket is not None and ticket.preemptible and not ticket.protected
                            and ticket.priority != C.PRIORITY_INTERACTIVE and ticket.wait_preempted(C.BACKGROUND_SETTLE_S)):
                        raise ConnectionAbortedError("preempted before connecting to the engine")   # takes the "preempted" branch below: 503, never enters the engine
                    if settings.closing.is_set():
                        raise ConnectionAbortedError("proxy shutting down")         # takes the "shutdown" branch below: 503, never enters the engine
                    conn.connect()
                    settings.set_cutter(aid, _cutter(conn.sock))
                    if ticket is not None:
                        ticket.set_cancel(_cutter(conn.sock))
                    conn.request(self.command, self.path, body=body if body else None, headers=headers)
                    resp = conn.getresponse()
                except (OSError, http.client.HTTPException) as e:
                    if ticket is not None and ticket.preempted:       # preempted before the engine answered: client gets 503 and retries
                        err, status = ticket.why, 503
                        sent = self._json(503, busy_error_body(route, message=ticket.why, status=503,
                                                               retry_after_s=ticket.retry_after_s,
                                                               reason=C.REASON_PREEMPTED),
                                          {"Retry-After": str(ticket.retry_after_s)})
                        return
                    if settings.closing.is_set():                    # the proxy is shutting down; we cut it ourselves
                        err, status = RESTART_WHY, 503
                        sent = self._json(503, busy_error_body(route, message=RESTART_WHY, status=503,
                                                               retry_after_s=C.RESTART_RETRY_AFTER_S,
                                                               reason=C.REASON_RESTARTING),
                                          {"Retry-After": str(C.RESTART_RETRY_AFTER_S)})
                        return
                    err = f"engine unreachable: {type(e).__name__}: {e}"
                    status = 503
                    sent = self._json(503, {"error": {"message": client_message(
                        "engine temporarily unavailable (restarting / loading?)", status=503, retry_after_s=C.ENGINE_DOWN_RETRY_AFTER_S),
                                                      "type": "service_unavailable", "code": 503,
                                                      "retry_after": C.ENGINE_DOWN_RETRY_AFTER_S,
                                                      "reason": C.REASON_ENGINE_DOWN}},
                                      {"Retry-After": str(C.ENGINE_DOWN_RETRY_AFTER_S)})
                    return
                status = resp.status
                ttfb = int((time.monotonic() - t0) * 1000)
                ctype = resp.getheader("Content-Type") or ""
                length = resp.getheader("Content-Length")
                chunked = "chunked" in (resp.getheader("Transfer-Encoding") or "").lower()
                self.send_response(status)
                for k, v in resp.getheaders():
                    if k.lower() not in HOP:
                        self.send_header(k, v)
                if length is not None and not chunked:
                    self.send_header("Content-Length", length)
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                while True:
                    try:
                        chunk = resp.read1(65536)
                    except (OSError, http.client.HTTPException):
                        if (ticket is not None and ticket.preempted) or settings.closing.is_set():
                            break                                    # we cut it ourselves (preemption / shutdown)
                        raise
                    if not chunk:
                        break
                    if len(head) < HEAD_KEEP:
                        head += chunk[:HEAD_KEEP - len(head)]
                    tail = (tail + chunk)[-TAIL_KEEP:]
                    try:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, socket.timeout):
                        disconnected = True
                        break
                    sent += len(chunk)
                    if ticket is not None:
                        settings.sched.note_progress(ticket)     # the health check uses this to judge whether a streaming request is stuck
                finished = stream_finished(tail)
                sse = "text/event-stream" in ctype.lower()
                why, ra, reason = cut_notice(finished=finished, disconnected=disconnected,
                                     preempted=ticket is not None and ticket.preempted,
                                     closing=settings.closing.is_set(), sse=sse, errored=stream_errored(tail),
                                     preempt_why=ticket.why if ticket is not None else "",
                                     preempt_retry_after_s=ticket.retry_after_s if ticket is not None else 0)
                if why:
                    err = why
                    if sse:
                        notice = stream_error_event(route, message=why, status=503, retry_after_s=ra, reason=reason)
                        try:
                            self.wfile.write(notice)
                            self.wfile.flush()
                            sent += len(notice)
                        except (BrokenPipeError, ConnectionResetError, socket.timeout):
                            disconnected = True
            except (OSError, http.client.HTTPException) as e:
                err = err or f"{type(e).__name__}: {e}"
            finally:
                conn.close()
                settings.untrack(aid)
                if ticket is not None:       # every ticket is released (preempted ones too); done = ran to completion (not preempted, or already finished when preempted)
                    settings.sched.release(ticket, done=(not ticket.preempted) or finished)
                if log:
                    settings._bump(-1)
                    queue = None
                    if ticket is not None:
                        queue = S.PREEMPTED if (ticket.preempted and not finished) else S.ADMITTED
                    self._log(caller=caller, t0=t0, status=status, ttfb=ttfb, meta=meta, req_bytes=req_bytes,
                              sent=sent, usage=U.extract(ctype, head, tail,
                                                         complete=(sent <= TAIL_KEEP and not disconnected)),
                              disconnected=disconnected, err=err, priority=priority or None, queue=queue,
                              queue_wait_ms=ticket.queue_wait_ms if ticket is not None else None)

        def _log(self, *, caller: str, t0: float, status: int, ttfb: Optional[int], meta: dict, req_bytes: int,
                 sent: int, usage: dict, disconnected: bool, err: str, priority: Optional[str],
                 queue: Optional[str], queue_wait_ms: Optional[int]) -> None:
            settings.maybe_prune()
            U.append(U.day_path(settings.usage_root, caller, _today()), U.record(
                caller=caller, method=self.command, path=C.route_of(self.path), status=status,
                duration_ms=int((time.monotonic() - t0) * 1000), ttfb_ms=ttfb, stream=meta["stream"],
                model=meta["model"], req_bytes=req_bytes, resp_bytes=sent, usage=usage,
                disconnected=disconnected, error=err, priority=priority, queue=queue, queue_wait_ms=queue_wait_ms))

    return Handler


def _cutter(sock):
    """For preemption: close both directions of the engine socket -- the forwarding thread in `read1` immediately reads EOF / errors, and the engine cancels the request when it sees the disconnect
    (measured on friday: "Generation cancelled"; cut mid-decode 1.1s, cut mid-prefill the next request starts within one prefill chunk)."""
    def cut() -> None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    return cut


#: Did the stream finish on its own (whole-line comparison with end markers, ⛔ no substring matching; criterion `_internal/sse.stream_finished`, shared with the Pi relay).
#: Used when preemption and stream end collide: an already-finished stream doesn't count as preempted and gets no appended error event.
stream_finished = SSE.stream_finished


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    #: `server_close` doesn't join handler threads (in-flight streams may need tens of seconds): `drain` decides how long to wait on shutdown.
    block_on_close = False


def serve(settings: Settings, bind: Tuple[str, int]) -> _Server:
    """Start the server (non-blocking; the caller runs `serve_forever()`). Tests use `bind=("127.0.0.1", 0)`."""
    return _Server(bind, make_handler(settings))


def drain(settings: Settings, srv: Optional[_Server], *, drain_s: float = C.PROXY_DRAIN_S,
          cut_grace_s: float = C.PROXY_CUT_GRACE_S, sleep: Callable[[float], None] = time.sleep,
          clock: Callable[[], float] = time.monotonic) -> Dict[str, int]:
    """Shutdown wind-down (SIGINT / SIGTERM; criteria and timings in the comment on `config.PROXY_DRAIN_S`) -> counts (one stderr line).
    ⛔ Don't wait out in-flight long streams here: background streams take tens of seconds, pm2 SIGKILLs at kill_timeout, and then not a single notice gets out."""
    settings.closing.set()
    if srv is not None:
        try:
            srv.server_close()                               # close the listener: new connections refused (callers back off as "unreachable")
        except OSError:
            pass
    closed = settings.sched.close(why=RESTART_WHY, retry_after_s=C.RESTART_RETRY_AFTER_S)
    closed += settings.embed_sched.close(why=RESTART_WHY, retry_after_s=C.RESTART_RETRY_AFTER_S)
    if settings.web_search is not None:
        closed += settings.web_search.close(why=RESTART_WHY, retry_after_s=C.RESTART_RETRY_AFTER_S)
    in_flight = settings.active_count()
    t_end = clock() + float(drain_s)
    while settings.active_count() and clock() < t_end:
        sleep(0.05)
    finished = in_flight - settings.active_count()
    cut = settings.cut_all()
    t_end = clock() + float(cut_grace_s)
    while settings.active_count() and clock() < t_end:
        sleep(0.05)
    return {"queued_closed": closed, "in_flight": in_flight, "finished_in_drain": max(0, finished), "cut": cut,
            "left": settings.active_count()}


def main(deploy) -> int:
    """The proxy started by pm2 (`local-llm serve proxy --config <deployment config>`)."""
    engine_key = K.ensure_engine_key(deploy.key_dir)
    if not engine_key:
        print(f"local-llm-proxy: cannot read or create the engine key ({deploy.key_dir}/{K.ENGINE_FILE}) -- run on {deploy.machine} "
              f"`local-llm serve keys init --config {deploy.path}`", file=sys.stderr, flush=True)
        return 3
    ring = KeyRing.for_deploy(deploy)
    ring.refresh(why="startup")
    ready = ring.ready()
    if not all(ready.values()):
        print(f"local-llm-proxy: ⚠ some callers are not recognized yet ({json.dumps(ready, ensure_ascii=False)}); starting anyway, unrecognized ones get 401. "
              f"Check `local-llm serve keys status --config {deploy.path}`", file=sys.stderr, flush=True)
    ring.start_refresher()
    embed = EG.Supervisor(key=engine_key, deploy=deploy) if deploy.embed_model is not None else None
    web = WS.Gate.for_deploy(deploy) if deploy.web_search is not None else None
    settings = Settings(deploy=deploy, engine_key=engine_key, keyring=ring, usage_root=deploy.usage_dir,
                        pin_model=deploy.served_model(), embed=embed, web_search=web)
    settings.maybe_prune()
    try:
        srv = serve(settings, (deploy.lan_addr, deploy.proxy_port))
    except OSError as e:
        print(f"local-llm-proxy: cannot bind {deploy.lan_addr}:{deploy.proxy_port} ({e}) -- NIC not up yet / port taken; pm2 will restart it",
              file=sys.stderr, flush=True)
        return 3
    print(f"local-llm-proxy: listening on {deploy.lan_addr}:{deploy.proxy_port} -> engine {C.ENGINE_HOST}:{deploy.engine_port}"
          f" (model {deploy.model.id} / {deploy.profile.name}; callers ready {json.dumps(ready, ensure_ascii=False)};"
          f" web search {'via ssh ' + deploy.web_search.ssh if web is not None else 'not configured'};"
          f" usage log {settings.usage_root})", file=sys.stderr, flush=True)
    import signal  # noqa: PLC0415

    def _stop(_sig, _frm):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _stop)                     # pm2 restart sends SIGINT; other stops send SIGTERM -- same wind-down
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        res = drain(settings, srv)
        print(f"local-llm-proxy: shutdown wind-down {json.dumps(res, ensure_ascii=False)}", file=sys.stderr, flush=True)
        settings.sched_log.flush(SCHED_LOG_FLUSH_S)
    return 0
