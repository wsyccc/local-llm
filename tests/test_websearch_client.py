# -*- coding: utf-8 -*-
"""Web search client: `Client.web_search` (`client/websearch.py`). End to end: client -> real proxy -> real search gate -> injected ssh (`llmstack.FakeSsh`).
Design doc docs/design/websearch.md §5. Expected values hand-written. ⛔ Never touches the NAS, never ssh's out.
"""
from __future__ import annotations

import os
import sys

_T = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_T), "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

import llmstack as LS  # noqa: E402
from local_llm.client import core as CL  # noqa: E402

GOOD = "https://developer.contoso.example/docs/issuing-physical-cards"


@pytest.fixture
def ws_stack(tmp_path):
    made = []

    def make(*outs, callers=None, clock=None):
        fake = LS.FakeSsh(*outs)
        home = tmp_path / ("s%d" % len(made))
        home.mkdir()
        s = LS.Stack(home, None, engine_addr=("127.0.0.1", LS.closed_port()), callers=callers or LS.ws_callers(),
                     web_search=dict(LS.WS_BACKEND), web_search_run=fake, web_search_clock=clock)
        made.append(s)
        return s, fake
    yield make
    for s in made:
        s.close()


def test_web_search_returns_structured_results(ws_stack):
    """Goes red if: result fields read wrong / urls not in result order / failed engines dropped."""
    s, fake = ws_stack(LS.searx_out([{"url": GOOD, "title": "Issuing Physical Cards", "content": "how to"},
                                     {"url": "https://www.contoso.example/"}], unresponsive=[("google", "denied")]))
    kit = LS.Kit()
    r = kit.client(s.base_url).web_search("Contoso card issuing API", purpose="t.lookup", budget_s=30)
    assert r.ok and (r.failure, r.advice, r.status) == ("", "", 200)
    assert r.urls == [GOOD, "https://www.contoso.example/"]
    assert r.results[0] == {"title": "Issuing Physical Cards", "url": GOOD, "content": "how to", "engines": ["duckduckgo"]}
    assert r.unresponsive_engines == ["google:denied"] and r.query == "Contoso card issuing API"
    assert kit.rows == [] and len(fake.calls) == 1                  # no on_record (the proxy records per caller)


@pytest.mark.parametrize("out, failure", [
    (LS.searx_out([], unresponsive=[("google", "denied")]), "search_inconclusive"),
    ((255, b""), "search_failed"),
    (b"STATUS 200\n<html>", "search_failed"),
])
def test_backend_failures_are_not_retried(ws_stack, out, failure):
    """Goes red if: 502 search_failed / search_inconclusive treated as unavailable and retried with backoff (calls into the NAS container must be restrained)."""
    s, fake = ws_stack(out)
    kit = LS.Kit()
    r = kit.client(s.base_url).web_search("python docs", purpose="t.lookup", budget_s=30)
    assert (r.ok, r.failure, r.advice, r.status) == (False, failure, "fallback", 502)
    assert len(r.attempts) == 1 and kit.slept == [] and len(fake.calls) == 1


class _Clock:
    """A fake clock shared by the proxy's search gate and the client: the client "sleeping" = moving the clock forward (the rate limit's sliding window follows it)."""

    def __init__(self):
        self.t = 5000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += float(s)


def test_rate_limited_waits_retry_after_within_budget_then_succeeds(ws_stack):
    """Goes red if: 429 rate_limited does not back off per Retry-After / does not retry after backing off."""
    clk = _Clock()
    s, _ = ws_stack(LS.searx_out([{"url": GOOD}]), callers=LS.ws_callers(per_min=1), clock=clk)
    kit = LS.Kit()
    c = kit.client(s.base_url, sleep=clk.sleep, clock=clk)
    assert c.web_search("first", purpose="t.lookup", budget_s=30).ok
    clk.t += 30
    r = c.web_search("second", purpose="t.lookup", budget_s=120)
    assert r.ok and [a["status"] for a in r.attempts] == [429, 200] and r.attempts[0]["reason"] == "rate_limited"
    assert 29 <= r.attempts[0]["waited_s"] <= 31


def test_rate_limited_longer_than_budget_returns_busy_at_once(ws_stack):
    """Goes red if: it waits even though the wait exceeds the remaining budget (burning the caller's budget) / returns without retry_after_s."""
    s, _ = ws_stack(LS.searx_out([{"url": GOOD}]), callers=LS.ws_callers(per_min=1))
    kit = LS.Kit()
    c = kit.client(s.base_url)
    assert c.web_search("first", purpose="t.lookup", budget_s=30).ok
    r = c.web_search("second", purpose="t.lookup", budget_s=20)
    assert (r.ok, r.failure, r.reason, r.advice) == (False, "busy", "rate_limited", "defer_or_fallback")
    assert 50 <= r.retry_after_s <= 60 and kit.slept == []


def test_server_without_web_search_is_incompatible_and_sends_nothing(tmp_path):
    (tmp_path / "plain").mkdir()
    s = LS.Stack(tmp_path / "plain", None, engine_addr=("127.0.0.1", LS.closed_port()))
    try:
        kit = LS.Kit()
        r = kit.client(s.base_url).web_search("python docs", purpose="t.lookup", budget_s=10)
        assert (r.ok, r.failure, r.advice) == (False, "incompatible_server", "fallback") and kit.key_calls == []
    finally:
        s.close()


def test_401_rekeys_once_and_403_is_forbidden(ws_stack):
    callers = LS.ws_callers()
    del callers["gideon"]["web_search"]
    s, _ = ws_stack(LS.searx_out([{"url": GOOD}]), callers=callers)
    kit = LS.Kit(keys=("stale-key-" + "z" * 30, LS.WORK_KEY))
    r = kit.client(s.base_url).web_search("python docs", purpose="t.lookup", budget_s=30)
    assert r.ok and kit.key_calls == [False, True] and [a["status"] for a in r.attempts] == [401, 200]
    kit = LS.Kit(keys=(LS.GIDEON_KEY,))
    r = kit.client(s.base_url, caller="gideon").web_search("python docs", purpose="t.lookup", budget_s=30)
    assert (r.ok, r.failure, len(r.attempts)) == (False, "forbidden", 1)


def test_secret_looking_query_is_a_bad_request_not_retried(ws_stack):
    s, fake = ws_stack(LS.searx_out([{"url": GOOD}]))
    r = LS.Kit().client(s.base_url).web_search("ghp_" + "A1b2" * 6, purpose="t.lookup", budget_s=30)
    assert (r.ok, r.failure, len(r.attempts)) == (False, "bad_request", 1) and fake.calls == []


def test_bad_arguments_are_programming_errors(ws_stack):
    s, _ = ws_stack(LS.searx_out([{"url": GOOD}]))
    c = LS.Kit().client(s.base_url)
    for kw in (dict(purpose="Bad Purpose", budget_s=10), dict(purpose="t.x", budget_s=0), dict(purpose="t.x", budget_s=True)):
        with pytest.raises(ValueError):
            c.web_search("q", **kw)
    with pytest.raises(ValueError):
        c.web_search("   ", purpose="t.x", budget_s=10)


def test_200_with_an_unreadable_body_is_bad_response(tmp_path):
    """The client talks directly to a fake service "claiming to be the proxy" (200 but wrong body). Goes red if: a wrong shape is treated as ok."""
    caps = LS.caps_dict(tmp_path)
    caps["web_search"] = {"path": "/v1/web_search", "max_query_chars": 300, "max_results": 8, "max_snippet_chars": 300,
                          "max_url_chars": 500, "timeout_s": 30.0, "queue_wait_max_s": 20.0}
    e = LS.FakeEngine([("json", 200, {"results": [{"url": "ftp://x"}]}, {})], caps=caps)
    try:
        r = LS.Kit().client(e.base_url).web_search("python docs", purpose="t.lookup", budget_s=10)
        assert (r.ok, r.failure) == (False, "bad_response")
        assert e.seen[0]["path"] == "/v1/web_search" and e.seen[0]["body"] == {"query": "python docs", "purpose": "t.lookup"}
        assert e.seen[0]["headers"]["x-qwen-max-queue-s"] == "0"         # 10s left - 30s search timeout -> no queueing
    finally:
        e.close()


def test_failure_classes_are_registered_by_hand():
    assert CL.FAIL_SEARCH == "search_failed" and CL.FAIL_SEARCH_INCONCLUSIVE == "search_inconclusive"
    assert {"search_failed", "search_inconclusive"} <= set(CL.FAILURES)
    assert not {"search_failed", "search_inconclusive"} & set(CL.TRANSIENT)
    assert CL.stop_reason_of(ok=False, finish_reason="", failure="busy", reason="rate_limited") == "queue_full"


def test_header_wait_is_capped_by_the_servers_queue_and_search_timeouts(tmp_path):
    """Header wait = queue cap from server capabilities + search timeout + `HEADER_MARGIN_S`, not the whole budget. Goes red if: the whole budget is used as the socket timeout
    (a stuck peer would burn the caller's entire 120s budget)."""
    caps = LS.caps_dict(tmp_path)
    caps["web_search"] = {"path": "/v1/web_search", "max_query_chars": 300, "max_results": 8, "max_snippet_chars": 300,
                          "max_url_chars": 500, "timeout_s": 0.5, "queue_wait_max_s": 0.5}
    e = LS.FakeEngine([("hang", 60)], caps=caps)
    try:
        r = LS.Kit().client(e.base_url).web_search("python docs", purpose="t.lookup", budget_s=120)
        assert (r.ok, r.failure, len(r.attempts)) == (False, "timeout", 1) and r.duration_s < 20
    finally:
        e.close()
