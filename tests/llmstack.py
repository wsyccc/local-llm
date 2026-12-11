# -*- coding: utf-8 -*-
"""Test rig for client-side tests: a **real proxy** (`local_llm.serve.proxy`) in front of a **fake engine** (⛔ not fixture magic: explicit import, explicit calls).

- `FakeEngine`: a fake OpenAI-compatible engine on loopback (stdlib `ThreadingHTTPServer`) that answers each POST from a script and records path / headers / body.
  Given `caps=` (an answer for `GET /v1/capabilities`) it **acts as the proxy itself**: the client connects directly and every request header it sends is visible
  (through the real proxy, tier headers / queue-budget headers are stripped and the engine never sees them).
- `Stack`: real proxy (`KeyRing.static` + a temp deploy from `helpers.make_deploy` + only 127.0.0.1 allowed) -> fake engine. When the deploy configures `web_search`
  the proxy carries a real search gate (`serve.websearch.Gate`), but the ssh step is replaced by `web_search_run` (⛔ missing -> immediately red: tests never ssh out);
  `searx_out` builds the output "the remote script would print".
- `Kit`: injected IO -- key callback (records whether each call was forced), sleep (records, never sleeps), ledger (collected into a list).
Everything listens on / connects to 127.0.0.1 only (backstopped by conftest's network seal).
"""
from __future__ import annotations

import json
import os
import select
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional

_TESTS = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_TESTS), "src"), _TESTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from helpers import make_deploy  # noqa: E402
from local_llm.client import Client  # noqa: E402
from local_llm.serve import capabilities as SCAP  # noqa: E402
from local_llm.serve import proxy as P  # noqa: E402
from local_llm.serve import usage as U  # noqa: E402
from local_llm.serve import websearch as WS  # noqa: E402

WORK_KEY = "work-key-one-" + "a" * 40
GIDEON_KEY = "gideon-key-" + "g" * 40
ENGINE_KEY = "engine-key-" + "e" * 40
MSGS = [{"role": "user", "content": "Compress this log"}]


def sse(*objs, done: bool = True, sep: bytes = b"\n\n") -> bytes:
    out = b"".join(b"data: " + json.dumps(o, ensure_ascii=False).encode("utf-8") + sep for o in objs)
    return out + (b"data: [DONE]" + sep if done else b"")


def sse_text(text: str, finish: str = "stop", usage: Optional[dict] = None) -> tuple:
    last = {"choices": [{"delta": {"content": text}, "finish_reason": finish}]}
    if usage:
        last["usage"] = usage
    return ("sse", sse(last))


def ok_json(text: str = "OK", usage: Optional[dict] = None, finish: str = "stop", **msg) -> tuple:
    m = {"role": "assistant", "content": text}
    m.update(msg)
    return ("json", 200, {"choices": [{"message": m, "finish_reason": finish}],
                          "usage": usage or {"prompt_tokens": 11, "completion_tokens": 3,
                                             "prompt_tokens_details": {"cached_tokens": 4}}}, {})


#: A search backend config (cannot reach any real machine: the ssh step is always injected by the test) and callers' search quotas.
WS_BACKEND = {"ssh": "nas-test", "url": "http://127.0.0.1:18888/search", "slots": 1, "per_min": 50, "per_hour": 500}
WS_RULE = {"max_pending": 2, "per_min": 20, "per_hour": 200}


def ws_callers(**rule_over) -> Dict[str, Any]:
    """Caller table where both `work` and `gideon` may search (`rule_over` changes both quotas)."""
    rule = dict(WS_RULE, **rule_over)
    return {"work": {"default_priority": "background", "max_pending": 8, "web_search": dict(rule)},
            "gideon": {"default_priority": "interactive", "max_pending": 4, "web_search": dict(rule)},
            "isolation-probe": {"default_priority": "interactive", "max_pending": 2, "probe": True}}


def searx_out(results=(), unresponsive=(), answers=(), status: int = 200, **extra) -> bytes:
    """Remote script stdout: `STATUS <code>` + SearXNG JSON. Missing fields in `results` items are filled with plausible values."""
    rows = []
    for i, r in enumerate(results):
        row = {"title": "t%d" % i, "content": "c%d" % i, "engines": ["duckduckgo"]}
        row.update(r)
        rows.append(row)
    obj = {"query": "q", "results": rows, "unresponsive_engines": [list(u) for u in unresponsive],
           "answers": list(answers), "infoboxes": [], "suggestions": []}
    obj.update(extra)
    return b"STATUS %d\n" % status + json.dumps(obj, ensure_ascii=False).encode("utf-8")


class FakeSsh:
    """Stand-in for `websearch.run_remote`: records each argv / stdin and answers `(rc, stdout)` from a script (the last item repeats); an exception item is raised."""

    def __init__(self, *outs):
        self.outs = list(outs)
        self.calls: List[dict] = []

    def __call__(self, argv, data, *, timeout_s, cap_bytes, cancel=None):
        self.calls.append({"argv": list(argv), "data": data, "timeout_s": timeout_s, "cap_bytes": cap_bytes})
        out = self.outs[min(len(self.calls) - 1, len(self.outs) - 1)]
        if isinstance(out, BaseException):
            raise out
        if callable(out):
            return out(cancel)
        return out if isinstance(out, tuple) else (0, out)


def _no_real_ssh(*_a, **_k):
    raise AssertionError("test configured web_search but gave no web_search_run: ⛔ tests never ssh out")


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def caps_dict(tmp, **model_over) -> Dict[str, Any]:
    """Capabilities a real server would return (`serve.capabilities.build` computed against the temp deploy); `model_over` changes cells under `model`."""
    d = SCAP.build(make_deploy(str(tmp)))
    d["model"].update(model_over)
    return d


class FakeEngine:
    """Scripted fake engine: each item in `script` answers one POST (in arrival order; the last item repeats). Items:
    - `("json", status, object, extra headers)`
    - `("sse", bytes)`: 200 + text/event-stream, written in 7-byte chunks (events split across chunks must reassemble), then closed
    - `("hold", bytes to write first, release event)`: write headers + one chunk, then wait for `release event` (up to 20s) and close -- for preemption / slot holding
    - `("hang", seconds)`: never answer (until the seconds pass or `close()`)
    - `("hang_watch", seconds)`: like hang, but keeps watching the connection: if the peer hangs up first -> recorded in `gone` (which POST), sets `gone_evt`, stops at once --
      for "the caller cuts the still-waiting upstream request when it wraps up" (the real proxy also dequeues on peer disconnect while queued, `sched.acquire(client_gone=...)`)
    - `("drip", bytes per chunk, interval seconds, max chunks)`: 200 + text/event-stream, writes one chunk per interval, always producing text (no end marker) --
      for "the stream keeps moving and what expires is the caller's total budget"
    - `("delay", sleep before answering, sleep after answering, inner item)`
    `got(n)` waits until n POSTs arrived. `healthz` / `healthz_delay`: how `/healthz` answers in direct mode."""

    def __init__(self, script, *, caps: Optional[dict] = None, healthz: int = 200, healthz_delay: float = 0.0):
        self.script = list(script)
        self.caps = caps
        self.healthz = healthz
        self.healthz_delay = healthz_delay
        self.seen: List[dict] = []
        self.gets: List[str] = []
        self.gone: List[int] = []
        self.gone_evt = threading.Event()
        self._cv = threading.Condition()
        self._stop = threading.Event()
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send_json(self, status, obj, headers=None):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                outer.gets.append(self.path)
                if self.path == "/health":
                    return self._send_json(200, {"status": "ok"})
                if self.path == "/v1/capabilities" and outer.caps is not None:
                    return self._send_json(200, outer.caps)
                if self.path == "/healthz" and outer.caps is not None:
                    outer._stop.wait(outer.healthz_delay)
                    return self._send_json(outer.healthz, {"ok": outer.healthz == 200})
                return self._send_json(404, {"error": {"message": "no such path"}})

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    body = {"_raw": raw.decode("utf-8", "replace")}
                with outer._cv:
                    outer.seen.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                                       "body": body})
                    idx = len(outer.seen) - 1
                    outer._cv.notify_all()
                item = outer.script[min(idx, len(outer.script) - 1)]
                self._idx = idx
                outer._play(self, item)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.httpd.block_on_close = False
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.port = self.httpd.server_address[1]
        self.base_url = "http://127.0.0.1:%d/v1" % self.port

    def _play(self, h, item) -> None:
        kind = item[0]
        after = 0.0
        if kind == "delay":
            self._stop.wait(item[1])
            after, item = item[2], item[3]
            kind = item[0]
        try:
            if kind == "hang":
                self._stop.wait(item[1])
                return
            if kind == "hang_watch":
                s = h.connection
                t_end = time.monotonic() + item[1]
                while not self._stop.is_set() and time.monotonic() < t_end:
                    r, _w, _x = select.select([s], [], [], 0.05)
                    if r and s.recv(1, socket.MSG_PEEK) == b"":
                        with self._cv:
                            self.gone.append(getattr(h, "_idx", -1))
                        self.gone_evt.set()
                        return
                return
            if kind in ("sse", "hold"):
                h.send_response(200)
                h.send_header("Content-Type", "text/event-stream")
                h.end_headers()
                h.wfile.flush()
                self._stop.wait(after)
                data = item[1]
                for i in range(0, len(data), 7):
                    h.wfile.write(data[i:i + 7])
                    h.wfile.flush()
                if kind == "hold":
                    t_end = time.monotonic() + 20
                    while not item[2].wait(0.05) and not self._stop.is_set() and time.monotonic() < t_end:
                        pass
                return
            if kind == "drip":
                _, piece, gap, n = item
                h.send_response(200)
                h.send_header("Content-Type", "text/event-stream")
                h.end_headers()
                h.wfile.flush()
                for _ in range(int(n)):
                    if self._stop.is_set():
                        break
                    h.wfile.write(piece)
                    h.wfile.flush()
                    self._stop.wait(gap)
                return
            if kind == "json":
                _, status, obj, headers = item
                h._send_json(status, obj, headers)
                return
            raise AssertionError("unknown script item %r" % (item,))
        except (BrokenPipeError, ConnectionResetError):
            return

    def got(self, n: int, timeout: float = 10.0) -> bool:
        with self._cv:
            return self._cv.wait_for(lambda: len(self.seen) >= n, timeout)

    def bodies(self) -> List[dict]:
        return [s["body"] for s in self.seen]

    def close(self) -> None:
        self._stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()


class Stack:
    """Real proxy -> fake engine. `callers` overrides the temp deploy's caller table; `engine_addr` points the proxy elsewhere (e.g. a port nobody listens on = engine down)."""

    def __init__(self, tmp, engine: Optional[FakeEngine], *, callers: Optional[dict] = None,
                 engine_addr=None, allowed=("127.0.0.1",), keys: Optional[Dict[str, str]] = None,
                 web_search_run=None, web_search_clock=None, **deploy_over):
        over = dict(deploy_over)
        if callers is not None:
            over["callers"] = callers
        self.tmp = str(tmp)
        self.deploy = make_deploy(self.tmp, **over)
        self.keys = keys or {"work": WORK_KEY, "gideon": GIDEON_KEY}
        self.usage_root = os.path.join(self.tmp, "usage-root")
        addr = engine_addr if engine_addr is not None else ("127.0.0.1", engine.port)
        self.gate = None
        if self.deploy.web_search is not None:
            kw = {"clock": web_search_clock} if web_search_clock is not None else {}
            self.gate = WS.Gate(self.deploy.web_search, self.deploy.web_search_rules(),
                                run=web_search_run or _no_real_ssh, **kw)
        self.settings = P.Settings(deploy=self.deploy, engine_key=ENGINE_KEY, keyring=P.KeyRing.static(self.keys),
                                   usage_root=self.usage_root, engine=addr, allowed=tuple(allowed),
                                   web_search=self.gate)
        self.srv = P.serve(self.settings, ("127.0.0.1", 0))
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.base_url = "http://127.0.0.1:%d/v1" % self.srv.server_address[1]

    def usage_rows(self, caller: str, n: int, timeout: float = 5.0) -> List[dict]:
        """This caller's usage log on the proxy side (the proxy writes that line after answering => bounded polling until >= n lines)."""
        path = U.day_path(self.usage_root, caller, P._today())
        t_end = time.monotonic() + timeout
        rows: List[dict] = []
        while True:
            try:
                with open(path, encoding="utf-8") as fh:
                    rows = [json.loads(x) for x in fh if x.strip()]
            except OSError:
                rows = []
            if len(rows) >= n or time.monotonic() >= t_end:
                return rows
            time.sleep(0.02)

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


class Kit:
    """Injected IO. `keys` = keys handed out by the key callback in order (the last one repeats)."""

    def __init__(self, keys=(WORK_KEY,)):
        self.keys = list(keys)
        self.key_calls: List[bool] = []
        self.slept: List[float] = []
        self.rows: List[dict] = []

    def key(self, force: bool = False) -> str:
        self.key_calls.append(force)
        return self.keys[min(len(self.key_calls) - 1, len(self.keys) - 1)]

    def client(self, base_url: str, *, caller: str = "work", **over) -> Client:
        kw: Dict[str, Any] = dict(base_url=base_url, key=self.key, caller=caller, sleep=self.slept.append,
                                  on_record=self.rows.append, env={})
        kw.update(over)
        return Client(**kw)
