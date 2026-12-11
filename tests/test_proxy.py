# -*- coding: utf-8 -*-
"""Auth proxy (`serve/proxy.py`) end to end: a fake engine + the proxy on local loopback (deployment config via `helpers.make_deploy`, all in a temp dir).

Covers: identifying callers by key, per-caller usage files, swapping in the engine key, passing streaming bytes through, callers can't pick the model, `/admin/*` blocked, source-IP allowlist,
engine down 503 (with `reason`), `/healthz`, no misjudgment by the prober when the engine hangs; plus a few pure functions of the proxy (path classification, error envelope, key identification).
Expected values are hand-written.
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import make_deploy, strata_deploy_dict  # noqa: E402
from local_llm.serve import config as C  # noqa: E402
from local_llm.serve import health as H  # noqa: E402
from local_llm.serve import keys as K  # noqa: E402
from local_llm.serve import proxy as PX  # noqa: E402

KW = "work-key-" + "w" * 40
KG = "gideon-key-" + "g" * 40
KE = "engine-key-" + "e" * 40
PIN = "/h/models/Qwen3.8-27B-8bit"

SSE_CHUNKS = [
    b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n',
    b'data: {"choices":[{"delta":{"content":"\xe4\xbd\xa0\xe5\xa5\xbd"}}]}\n\n',
    b'data: {"choices":[{"delta":{"content":"!"}}]}\n\n',
    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":11,"completion_tokens":2,'
    b'"total_tokens":13,"prompt_tokens_details":{"cached_tokens":5}},'
    b'"x_mlx_dspark":{"mode":"dflash","accept_len":2.5,"decode_tokens_per_sec":17.0}}\n\n',
    b"data: [DONE]\n\n",
]


class FakeEngine:
    """Fake engine: accepts only the engine key; records every request (method + path + Authorization header) and the model in the request body."""

    def __init__(self):
        self.seen = []
        self.models = []
        self.headers = []
        self.bodies = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.seen.append(("GET", self.path, self.headers.get("Authorization")))
                if self.path == "/health":
                    body = json.dumps({"status": "ok", "model": "m", "mode": "dflash"}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                outer.seen.append(("POST", self.path, self.headers.get("Authorization")))
                outer.models.append(body.get("model"))
                outer.bodies.append(body)
                outer.headers.append({k.lower(): v for k, v in self.headers.items()})
                if self.headers.get("Authorization") != f"Bearer {KE}":
                    self.send_response(401)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    for ch in SSE_CHUNKS:
                        self.wfile.write(ch)
                        self.wfile.flush()
                        time.sleep(0.01)
                    self.close_connection = True
                    return
                out = json.dumps({"choices": [{"message": {"content": "ok"}}],
                                  "usage": {"prompt_tokens": 7, "completion_tokens": 3}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    @property
    def addr(self):
        return self.srv.server_address

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def stack(tmp_path):
    eng = FakeEngine()
    dep = make_deploy(tmp_path)
    root = str(tmp_path / "usage-root")
    settings = PX.Settings(deploy=dep, engine=eng.addr, engine_key=KE,
                           keyring=PX.KeyRing.static({"work": KW, "gideon": KG}), usage_root=root, pin_model=PIN)
    srv = PX.serve(settings, ("127.0.0.1", 0))
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield {"engine": eng, "proxy": srv.server_address, "settings": settings, "root": root, "deploy": dep}
    srv.shutdown()
    srv.server_close()
    eng.close()


def _req(addr, method, path, *, key=None, body=None, header="auth", extra=None):
    conn = http.client.HTTPConnection(*addr, timeout=10)
    h = {"Content-Type": "application/json"}
    if key:
        h["Authorization" if header == "auth" else "x-api-key"] = (f"Bearer {key}" if header == "auth" else key)
    h.update(extra or {})
    data = json.dumps(body).encode() if body is not None else None
    conn.request(method, path, body=data, headers=h)
    r = conn.getresponse()
    raw = r.read()
    hdrs = dict(r.getheaders())
    conn.close()
    return r.status, raw, hdrs


def _read_lines(root, sub):
    out = []
    for dirpath, _d, files in os.walk(os.path.join(root, sub)):
        for f in files:
            with open(os.path.join(dirpath, f), encoding="utf-8") as fh:
                out += [(os.path.relpath(os.path.join(dirpath, f), root), json.loads(x)) for x in fh if x.strip()]
    return out


def _log_lines(root, sub, *, want=1, wait_s=5.0):
    """The proxy **responds first, then accounts in finally** => when the client has read the body the line may not be on disk yet: wait (bounded) for at least `want` lines."""
    deadline = time.monotonic() + wait_s
    while True:
        out = _read_lines(root, sub)
        if len(out) >= want or time.monotonic() > deadline:
            return out
        time.sleep(0.02)


# ═══════════ proxy end to end ═══════════
def test_stream_passes_through_byte_for_byte_and_is_billed_to_the_right_caller(stack):
    """Name the Break: proxy rewrites / drops streaming chunks -> bytes differ; wrong caller by key / no per-caller files -> billed to someone else;
    the caller's key forwarded to the engine as is (not swapped for the engine key) -> fake engine answers 401."""
    st, raw, _h = _req(stack["proxy"], "POST", "/v1/chat/completions", key=KW,
                       body={"model": "qwen", "stream": True, "messages": [{"role": "user", "content": "hi"}]})
    assert st == 200
    assert raw == b"".join(SSE_CHUNKS)
    assert stack["engine"].seen[-1] == ("POST", "/v1/chat/completions", f"Bearer {KE}")
    lines = _log_lines(stack["root"], "usage")
    assert len(lines) == 1
    rel, rec = lines[0]
    assert rel.startswith(os.path.join("usage", "work") + os.sep)
    assert (rec["caller"], rec["status"], rec["stream"]) == ("work", 200, True)
    assert (rec["prompt_tokens"], rec["completion_tokens"], rec["cached_tokens"], rec["accept_len"]) == (11, 2, 5, 2.5)
    assert (rec["priority"], rec["queue"]) == ("background", "admitted")    # work's declared priority (deployment config)
    assert "hi" not in json.dumps(rec, ensure_ascii=False)          # no content recorded


def test_second_caller_lands_in_its_own_file_and_anthropic_header_works(stack):
    st, raw, _h = _req(stack["proxy"], "POST", "/v1/chat/completions", key=KG, header="x-api-key",
                       body={"model": "qwen", "messages": [{"role": "user", "content": "x"}]})
    assert st == 200 and json.loads(raw)["usage"]["completion_tokens"] == 3
    recs = _log_lines(stack["root"], "usage")
    assert {rec["caller"] for _rel, rec in recs} == {"gideon"}
    assert recs[0][1]["priority"] == "interactive"
    assert os.path.isdir(os.path.join(stack["root"], "usage", "gideon"))
    assert not os.path.exists(os.path.join(stack["root"], "usage", "work"))


def test_priority_and_auth_headers_never_reach_the_engine(stack):
    """Priority / queue-budget headers are for the proxy only; the caller's key is swapped for the engine key. Name the Break: AUTH_HEADERS missing one -> the engine sees it -> red."""
    st, _raw, _h = _req(stack["proxy"], "POST", "/v1/chat/completions", key=KW, body={"messages": []},
                        extra={C.PRIORITY_HEADER: "interactive", C.QUEUE_BUDGET_HEADER: "5", "x-api-key": KW})
    assert st == 200
    seen = stack["engine"].headers[-1]
    assert "x-qwen-priority" not in seen and "x-qwen-max-queue-s" not in seen and "x-api-key" not in seen
    assert seen["authorization"] == f"Bearer {KE}"


def test_caller_cannot_choose_the_model(stack):
    """Name the Break: the proxy doesn't rewrite `model` -> mlx-vlm unloads the resident model and loads whatever the caller wrote (measured on friday).
    The usage log still records the name the caller wrote (for debugging)."""
    for m in ("qwen", "/Users/user/models/some-other-model", None):
        body = {"messages": [{"role": "user", "content": "x"}]}
        if m is not None:
            body["model"] = m
        st, _, _h = _req(stack["proxy"], "POST", "/v1/chat/completions", key=KW, body=body)
        assert st == 200
    assert stack["engine"].models == [PIN] * 3
    recs = [rec for _rel, rec in _log_lines(stack["root"], "usage", want=3)]
    assert sorted(r["model"] for r in recs) == sorted(["qwen", "/Users/user/models/some-other-model", ""])


def test_unknown_key_is_401_never_reaches_engine_and_denied_log_has_no_key(stack):
    st, _, _h = _req(stack["proxy"], "POST", "/v1/chat/completions", key="nope-" + "x" * 40,
                     body={"model": "qwen", "messages": []})
    assert st == 401
    assert stack["engine"].seen == []
    denied = _log_lines(stack["root"], "denied")
    assert len(denied) == 1 and denied[0][1]["status"] == 401
    assert "nope-" not in json.dumps(denied, ensure_ascii=False)
    assert _log_lines(stack["root"], "usage", want=0) == []


def test_admin_and_metrics_are_never_forwarded_even_with_a_valid_key(stack):
    """Name the Break: adding `/admin/load` to the allowed table -> callers can swap / unload the model."""
    for path in ("/admin/load", "/admin/unload", "/metrics"):
        st, _, _h = _req(stack["proxy"], "POST", path, key=KW, body={})
        assert st == 403, path
    st, _, _h = _req(stack["proxy"], "POST", "/v1/whatever", key=KW, body={})
    assert st == 404
    assert stack["engine"].seen == []


def test_peer_outside_whitelist_is_refused(stack):
    stack["settings"].allowed = ("10.0.0.6",)       # 127.0.0.1 not on the allowlist
    st, _, _h = _req(stack["proxy"], "POST", "/v1/chat/completions", key=KW, body={"messages": []})
    assert st == 403
    st, _, _h = _req(stack["proxy"], "GET", "/healthz")
    assert st == 403                                   # keyless paths also go through the allowlist
    assert stack["engine"].seen == []


def test_settings_default_whitelist_is_the_deploys(tmp_path):
    """Name the Break: Settings doesn't take the allowlist from the deployment config (e.g. allows everything by default) -> red."""
    dep = make_deploy(tmp_path, allowed_peers={"server": "10.0.0.6", "loopback": "127.0.0.1"})
    s = PX.Settings(deploy=dep, engine_key=KE, keyring=PX.KeyRing.static({"work": KW}), usage_root=str(tmp_path))
    assert s.allowed == ("10.0.0.6", "127.0.0.1")
    assert s.engine == ("127.0.0.1", 18081) and s.profile == "vlm-dflash2"
    assert s.sched.caps == {"work": 8, "gideon": 4, "isolation-probe": 2, "probe-bg": 4}
    assert s.embed_sched.caps == {"work": 8, "gideon": 4}


def test_engine_down_is_503_with_retry_after_reason_and_still_billed(stack):
    """Name the Break: 503 without `reason` (clients can't give a stop_reason) / without the English tag (text-only clients judge it non-retryable) /
    not accounted -> red."""
    stack["engine"].close()
    st, raw, h = _req(stack["proxy"], "POST", "/v1/chat/completions", key=KW, body={"messages": []})
    assert st == 503 and h.get("Retry-After") == "30"
    err = json.loads(raw)["error"]
    assert err["reason"] == "engine_down" and err["retry_after"] == 30 and err["code"] == 503
    assert err["message"].startswith("overloaded (HTTP 503, retry after 30s): ")
    rec = _log_lines(stack["root"], "usage")[0][1]
    assert rec["status"] == 503 and rec["completion_tokens"] is None and rec.get("error")


def test_healthz_needs_no_key_and_reports_engine(stack):
    st, raw, _h = _req(stack["proxy"], "GET", "/healthz")
    j = json.loads(raw)
    assert st == 200 and j["ok"] is True and j["engine"]["status"] == "ok"
    assert j["callers"] == {"work": True, "gideon": True}
    assert j["model"] == "qwen3.8-27b-8bit" and j["profile"] == "vlm-dflash2"
    assert j["queue"]["slots"] == 1 and "embed" not in j
    assert KW not in raw.decode() and KE not in raw.decode()
    assert stack["engine"].seen[-1] == ("GET", "/health", f"Bearer {KE}")   # the proxy uses the engine key to ask the engine


def test_health_path_is_forwarded_to_the_engine_without_a_key(stack):
    st, raw, _h = _req(stack["proxy"], "GET", "/health")
    assert st == 200 and json.loads(raw)["status"] == "ok"
    assert _log_lines(stack["root"], "usage", want=0) == []          # /health not accounted


def test_hung_engine_reads_as_engine_trouble_not_as_proxy_unreachable(tmp_path, monkeypatch):
    """Engine accepts connections but never answers (busy / hung) -> the proxy waits out its engine timeout before 503; the prober must wait longer. With the engine cell shrunk to 0.4s,
    the prober's timeout derives from it (`health.probe_timeout_s`), and the proxy's engine timeout is also read at call time.
    Name the Break: probe timeout = the engine cell / the proxy's engine timeout bound to 5s at definition -> the prober times out first -> reported as "proxy unreachable" -> red."""
    monkeypatch.setattr(C, "ENGINE_HEALTH_TIMEOUT_S", 0.4)
    hung = socket.socket()
    hung.bind(("127.0.0.1", 0))
    hung.listen(8)                                            # the kernel completes the handshake, but nobody ever answers
    dep = make_deploy(tmp_path)
    settings = PX.Settings(deploy=dep, engine=hung.getsockname(), engine_key=KE,
                           keyring=PX.KeyRing.static({"work": KW}), usage_root=str(tmp_path / "u"))
    srv = PX.serve(settings, ("127.0.0.1", 0))
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        got = H.probe_proxy("http://127.0.0.1:%d/healthz" % srv.server_address[1])
    finally:
        srv.shutdown()
        srv.server_close()
        hung.close()
    assert got.get("http") == 503 and not got.get("error"), got
    assert H.render_probe(got).startswith("proxy up, engine unhealthy"), H.render_probe(got)
    word, why, _heal = H.tick_state(dep, {"pm2": {"t-engine": "online", "t-proxy": "online"}, "probe": got})
    assert word == H.T_FAILING and "proxy up, engine unhealthy" in why, why


def test_chunked_request_body_is_refused(stack):
    conn = http.client.HTTPConnection(*stack["proxy"], timeout=10)
    conn.putrequest("POST", "/v1/chat/completions")
    conn.putheader("Authorization", f"Bearer {KW}")
    conn.putheader("Transfer-Encoding", "chunked")
    conn.endheaders()
    conn.send(b"2\r\n{}\r\n0\r\n\r\n")
    r = conn.getresponse()
    r.read()
    conn.close()
    assert r.status == 411 and stack["engine"].seen == []


# ═══════════ pure functions ═══════════
def test_path_and_peer_classification():
    assert C.classify_path("/v1/messages?beta=true") == "forward"
    assert C.classify_path("/v1/chat/completions/") == "forward"
    assert C.classify_path("/admin/load") == "deny"
    assert C.classify_path("/metrics") == "deny"
    assert C.classify_path("/healthz") == "open"
    assert C.classify_path("/v1/capabilities") == "open"
    allowed = ("127.0.0.1", "10.0.0.6", "10.0.0.8")
    assert C.peer_allowed("::ffff:10.0.0.6", allowed) is True
    assert C.peer_allowed("10.0.0.8", allowed) is True
    assert C.peer_allowed("10.0.0.160", allowed) is False
    assert C.peer_allowed("", allowed) is False


def test_caller_for_hash_matches_only_the_real_key():
    hashes = {"work": K.sha256_hex(KW), "gideon": K.sha256_hex(KG)}
    assert C.caller_for_hash(KG, hashes) == "gideon"
    assert C.caller_for_hash(K.sha256_hex(KG), hashes) == ""      # a hash submitted as the key -> not recognized
    assert C.caller_for_hash("", {"work": "", "gideon": hashes["gideon"]}) == ""
    assert C.caller_for_hash("x", {"work": ""}) == ""             # an empty hash matches no key


def test_presented_key_reads_bearer_or_x_api_key():
    assert C.presented_key({"Authorization": "Bearer  abc "}) == "abc"
    assert C.presented_key({"authorization": "bearer abc"}) == "abc"
    assert C.presented_key({"x-api-key": "k2"}) == "k2"
    assert C.presented_key({"Authorization": "Basic zzz"}) == ""


def test_client_message_carries_an_english_retryable_marker():
    """Name the Break: removing the English tag -> clients that decide retries from message text only (Pi) judge a non-English rejection non-retryable -> red."""
    assert PX.client_message("busy", status=429, retry_after_s=7) == "rate limit exceeded (HTTP 429, retry after 7s): busy"
    assert PX.client_message("busy", status=503, retry_after_s=3) == "overloaded (HTTP 503, retry after 3s): busy"



# ═══════════ thinking-field translation (Strata: ignores top-level enable_thinking, no level = thinks at low) ═══════════
@pytest.fixture
def ink_stack(tmp_path):
    eng = FakeEngine()
    dep = make_deploy(tmp_path, **{k: v for k, v in strata_deploy_dict().items() if k in ("model", "engine_profile", "strata")})
    root = str(tmp_path / "usage-root")
    settings = PX.Settings(deploy=dep, engine=eng.addr, engine_key=KE, keyring=PX.KeyRing.static({"work": KW}),
                           usage_root=root, pin_model=dep.served_model())
    srv = PX.serve(settings, ("127.0.0.1", 0))
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield {"engine": eng, "proxy": srv.server_address}
    srv.shutdown()
    srv.server_close()
    eng.close()


def test_proxy_translates_thinking_for_an_engine_that_reads_another_field(ink_stack):
    """Callers keep sending top-level enable_thinking / reasoning_effort; Strata receives a single reasoning_effort cell (off = none).
    Name the Break: the proxy doesn't translate (every thinking-off request thinks at low) / translates Anthropic-shape paths / doesn't pin model to the served model -> red."""
    a = ink_stack["proxy"]
    msgs = [{"role": "user", "content": "hi"}]
    for given, want in [({"enable_thinking": False}, "none"), ({}, "none"),
                        ({"enable_thinking": True, "reasoning_effort": "high"}, "high")]:
        st, _raw, _h = _req(a, "POST", "/v1/chat/completions", key=KW, body=dict(given, model="local_llm/t", messages=msgs),
                            extra={C.PRIORITY_HEADER: "interactive"})
        assert st == 200
        got = ink_stack["engine"].bodies[-1]
        assert got["reasoning_effort"] == want and "enable_thinking" not in got and got["model"] == "inkling-2-mini-sq20"
    st, _raw, _h = _req(a, "POST", "/v1/messages", key=KW, body={"model": "m", "messages": msgs, "enable_thinking": False},
                        extra={C.PRIORITY_HEADER: "interactive"})
    got = ink_stack["engine"].bodies[-1]
    assert "reasoning_effort" not in got and got["enable_thinking"] is False


def test_proxy_leaves_the_thinking_fields_of_an_mlx_engine_alone(stack):
    """27B (mlx-vlm reads top-level enable_thinking): forwarded as is. Name the Break: translation enabled for every model -> 27B receives a `none` it doesn't understand -> red."""
    st, _raw, _h = _req(stack["proxy"], "POST", "/v1/chat/completions", key=KW,
                        body={"model": "q", "enable_thinking": False, "messages": [{"role": "user", "content": "hi"}]},
                        extra={C.PRIORITY_HEADER: "interactive"})
    assert st == 200
    got = stack["engine"].bodies[-1]
    assert got["enable_thinking"] is False and "reasoning_effort" not in got
