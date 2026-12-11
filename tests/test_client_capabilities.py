# -*- coding: utf-8 -*-
"""`local_llm.client.capabilities` (reads the server's `GET /v1/capabilities`) + caching and failure mapping of `Client.capabilities`. New API, no corresponding old tests.

The server side is real: `serve.capabilities.build` computed against a temporary deployment / answered by a real proxy. Expected values hand-written (facts from the model profile and protocol constants).
"""
from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_T = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_T), "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

import llmstack as LS  # noqa: E402
from local_llm.client import capabilities as CAPS  # noqa: E402
from local_llm.client import core as CL  # noqa: E402

MSGS = LS.MSGS


def test_parse_reads_every_fact_the_client_needs(tmp_path):
    """Goes red if: any field is read from the wrong place / with the wrong type (window, thinking fields, valid efforts, tier header, queue cap, embedding)."""
    c = CAPS.parse(LS.caps_dict(tmp_path))
    assert (c.api_version, c.model_id, c.context_window, c.vision, c.engine_profile) == (
        1, "qwen3.8-27b-8bit", 65536, True, "vlm-dflash2")
    assert (c.thinking_switch_field, c.thinking_effort_field) == ("enable_thinking", "reasoning_effort")
    assert c.thinking_efforts == ("low", "medium", "xhigh") and c.thinking_ignored_fields == ("chat_template_kwargs",)
    assert c.priorities == ("interactive", "background", "batch")
    assert (c.priority_header, c.queue_budget_header) == ("X-Qwen-Priority", "X-Qwen-Max-Queue-S")
    assert c.queue_wait_max_s == {"interactive": 10.0, "background": 15.0, "batch": 30.0}
    assert set(c.reasons) == {"queue_full", "queue_timeout", "preempted", "restarting", "engine_down", "engine_cut",
                              "rate_limited", "search_failed", "search_inconclusive"}
    assert c.embed["priority_header"] == "X-Embed-Priority" and c.embed["dim"] == 1024
    assert c.web_search is None                         # temporary deployment has no web search backend (the configured case is in tests/test_websearch_serve.py)
    assert any("seed" in x for x in c.caveats)


@pytest.mark.parametrize("mutate", [
    lambda d: d.pop("api_version"),
    lambda d: d.update(api_version=2),
    lambda d: d.update(api_version="x"),
    lambda d: d.pop("model"),
    lambda d: d["model"].pop("thinking"),
    lambda d: d.pop("priority_header"),
    lambda d: d.update(queue_wait_max_s=["interactive"]),
])
def test_parse_refuses_shapes_it_does_not_know(tmp_path, mutate):
    """Unknown version / missing fields / wrong shape -> `incompatible` (⛔ never paper over it with defaults: a wrong window or tier guess costs an engine 500 or jumping someone else's queue)."""
    d = LS.caps_dict(tmp_path)
    mutate(d)
    with pytest.raises(CAPS.CapsError) as ei:
        CAPS.parse(d)
    assert ei.value.kind == "incompatible"


def test_fetch_through_the_real_proxy_needs_no_key(tmp_path):
    e = LS.FakeEngine([LS.ok_json()])
    s = LS.Stack(tmp_path, e)
    try:
        c = CAPS.fetch(s.base_url, timeout=5)
        assert c.model_id == "qwen3.8-27b-8bit" and c.priorities == ("interactive", "background", "batch")
    finally:
        s.close()
        e.close()


class _Answer:
    """A tiny server answering `/v1/capabilities` with the given status / body."""

    def __init__(self, status, raw):
        outer = self
        self.hits = 0

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                outer.hits += 1
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.base_url = "http://127.0.0.1:%d/v1" % self.srv.server_address[1]

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.mark.parametrize("status,raw,kind", [
    (404, b"{}", "incompatible"),        # server too old: no such path
    (403, b"{}", "forbidden"),           # source not allowlisted
    (500, b"{}", "unreachable"),         # 5xx: server temporarily unable
    (400, b"{}", "bad_response"),
    (200, b"not json", "bad_response"),
    (200, json.dumps({"api_version": 9}).encode(), "incompatible"),
])
def test_fetch_maps_each_answer_to_a_kind(status, raw, kind):
    a = _Answer(status, raw)
    try:
        with pytest.raises(CAPS.CapsError) as ei:
            CAPS.fetch(a.base_url, timeout=5)
        assert ei.value.kind == kind
    finally:
        a.close()


def test_fetch_unreachable():
    with pytest.raises(CAPS.CapsError) as ei:
        CAPS.fetch("http://127.0.0.1:%d/v1" % LS.closed_port(), timeout=2)
    assert ei.value.kind == "unreachable"


def test_client_caches_capabilities_for_the_ttl_and_force_refetches(tmp_path):
    """Goes red if: asked on every call (an extra round trip) / never expires (client keeps an old window after the server changes models) / force has no effect."""
    e = LS.FakeEngine([LS.ok_json()], caps=LS.caps_dict(tmp_path))
    now = [1000.0]
    try:
        c = LS.Kit().client(e.base_url, clock=lambda: now[0], caps_ttl_s=60)
        for _ in range(3):
            assert c.chat(MSGS, purpose="t.caps", max_tokens=10, budget_s=30, priority="interactive").ok
        assert e.gets.count("/v1/capabilities") == 1
        now[0] += 59.0
        c.capabilities()
        assert e.gets.count("/v1/capabilities") == 1
        now[0] += 2.0                                              # past 60s
        c.capabilities()
        assert e.gets.count("/v1/capabilities") == 2
        c.capabilities(force=True)
        assert e.gets.count("/v1/capabilities") == 3
    finally:
        e.close()


@pytest.mark.parametrize("status,raw,failure,stop", [
    (404, b"{}", "incompatible_server", "rejected"),
    (200, b"not json", "bad_response", "error"),
    (403, b"{}", "forbidden", "rejected"),
])
def test_client_hands_back_capability_failures_without_taking_a_key(status, raw, failure, stop):
    a = _Answer(status, raw)
    try:
        k = LS.Kit()
        r = k.client(a.base_url).chat(MSGS, purpose="t.caps", max_tokens=10, budget_s=30, priority="interactive")
        assert not r.ok and (r.failure, r.stop_reason) == (failure, stop) and k.key_calls == [] and k.slept == []
        assert r.advice == CL.ADVICE_FALLBACK and a.hits == 1
    finally:
        a.close()


def test_capabilities_without_a_base_url_goes_through_the_route():
    """Asking for capabilities outside a call (no base_url) must follow `route`: an unreachable host is forbidden at once, ⛔ no pointless wait on an address it cannot reach.
    Break: ignoring route and connecting to base_url directly (a host that forwards via another machine could never fetch capabilities)."""
    from local_llm.client import capabilities as CAPS
    from local_llm.client import core as CL
    from local_llm.client import reach as R
    c = CL.Client(base_url="http://127.0.0.1:9/v1", key=lambda force=False: "k", caller="t",
                  route=lambda: R.Route(R.KIND_BLOCKED, machine="m", why="not on the list"))
    with pytest.raises(CAPS.CapsError) as ei:
        c.capabilities()
    assert ei.value.kind == "forbidden" and "not on the list" in str(ei.value)
