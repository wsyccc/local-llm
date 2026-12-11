# -*- coding: utf-8 -*-
"""Web search, server side: `serve/websearch.py` (backend call / result normalization / query check / rate limits /
search gate) + proxy wiring + deploy config + capabilities. Design doc docs/design/websearch.md. ⛔ Never touches the NAS:
the ssh call is faked (`llmstack.FakeSsh`); the remote script itself runs on the local python against a fake SearXNG on
local loopback. Expected values hand-written (rules taken from Gideon's existing `gateway/websearch.py`).
"""
from __future__ import annotations

import http.client
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

_T = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_T), "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

import llmstack as LS  # noqa: E402
from helpers import deploy_dict, make_deploy  # noqa: E402
from local_llm.serve import capabilities as CAP  # noqa: E402
from local_llm.serve import deploycfg as D  # noqa: E402
from local_llm.serve import proxy as P  # noqa: E402
from local_llm.serve import websearch as WS  # noqa: E402

GOOD = "https://docs.python.org/3/library/urllib.request.html"


# ═══════════ result normalization (pure functions) ═══════════
def test_parse_output_normalises_results_like_gideon():
    """Name the Break: truncate before filtering (bad links take slots) / overlong URL truncated instead of dropped /
    snippet, title, engines not truncated / failed engines not passed through / more than 8 results."""
    raw = [{"url": "ftp://x.example/a"}, {"url": "https://e.example/" + "a" * 490}]          # the 2nd URL is 507 chars
    raw += [{"url": "https://r%d.example/" % i, "title": "T" * 200, "content": "C" * 400,
             "engines": ["a", "b", "c", "d", "e"]} for i in range(9)]
    out = WS.parse_output(0, LS.searx_out(raw, unresponsive=[("google", "access denied"), ("bing",)],
                                          answers=["A" * 250, "b", "c", "d"]), "q")
    assert [r["url"] for r in out["results"]] == ["https://r%d.example/" % i for i in range(8)]
    r0 = out["results"][0]
    assert (len(r0["title"]), len(r0["content"]), r0["engines"]) == (150, 300, ["a", "b", "c", "d"])
    assert out["unresponsive_engines"] == ["google:access denied", "bing"]
    assert [len(a) for a in out["answers"]] == [200, 1, 1]
    assert out["x_web_search"] == {"raw_results": 11, "dropped": 2, "answers_dropped": 0}
    assert out["query"] == "q"


def test_url_of_exactly_500_chars_is_kept_501_is_dropped():
    u500 = "https://k.example/" + "a" * (500 - len("https://k.example/"))
    out = WS.parse_output(0, LS.searx_out([{"url": u500}, {"url": u500 + "b"}]), "q")
    assert [len(r["url"]) for r in out["results"]] == [500]


def test_empty_results_with_failed_engines_is_inconclusive_not_empty():
    """Name the Break: no results + failed engines returned as "no results" (the caller would believe there really are none)."""
    with pytest.raises(WS.SearchError) as ei:
        WS.parse_output(0, LS.searx_out([], unresponsive=[("google", "access denied")]), "q")
    assert ei.value.kind == "inconclusive" and "google:access denied" in str(ei.value)
    ok = WS.parse_output(0, LS.searx_out([]), "q")                  # every engine answered and there really is nothing: a result, not an error
    assert ok["results"] == [] and ok["unresponsive_engines"] == []


@pytest.mark.parametrize("rc, out, kind", [
    (255, b"", "ssh_unreachable"),
    (1, b"Traceback ...", "bad_shape"),
    (0, b"", "bad_shape"),
    (0, b"STATUS 302\n", "http_status"),
    (0, b"STATUS 500\n{}", "http_status"),
    (0, b"STATUS 0 too_large\n", "too_large"),
    (0, b"STATUS 0 upstream:URLError\n", "upstream_down"),
    (0, b"STATUS \xc2\xb2\n{}", "bad_shape"),                       # superscript ² is not an ASCII digit
    (0, b"STATUS 200\n<html>forbidden</html>", "not_json"),
    (0, b'STATUS 200\n{"error": "rate limited"}', "bad_shape"),
    (0, b'STATUS 200\n{"results": {}}', "bad_shape"),
    (0, b'STATUS 200\n{"results": ["x"]}', "bad_shape"),
    (0, b'STATUS 200\n{"results": [{"url": "https://a.example", "content": null}]}', "bad_shape"),
    (0, b'STATUS 200\n{"results": [{"url": "https://a.example", "engines": null}]}', "bad_shape"),
    (0, b'STATUS 200\n{"results": [], "unresponsive_engines": [["g", 1]]}', "bad_shape"),
    (0, b'STATUS 200\n{"results": [], "answers": null}', "bad_shape"),
    (0, b'STATUS 200\n{"results": [{"url": "javascript:alert(1)"}]}', "all_dropped"),
])
def test_broken_backend_answers_are_errors_never_empty_results(rc, out, kind):
    """Non-2xx / not JSON / bad shape / too large / all dropped / ssh unreachable -- always SearchError, ⛔ never "no results"."""
    with pytest.raises(WS.SearchError) as ei:
        WS.parse_output(rc, out, "q")
    assert ei.value.kind == kind


def test_answers_are_objects_on_the_real_searxng_and_strings_on_old_ones():
    """Measured on the NAS 2026-11-01: `answers` is a list of objects `{"answer", "url", "engine", ...}`. Name the Break:
    only string lists accepted (any query with an instant answer -- avg / hash / unit conversion ... -- fails the whole search)."""
    real = [{"url": None, "engine": "answerer: avg", "parsed_url": None, "template": "answer/legacy.html",
             "answer": "[en] avg(1, 2, 3) = 2 "}]
    out = WS.parse_output(0, LS.searx_out([], answers=real), "avg 1 2 3")
    assert out["answers"] == ["[en] avg(1, 2, 3) = 2 "] and out["results"] == []
    assert WS.parse_output(0, LS.searx_out([{"url": GOOD}], answers=["old style"]), "q")["answers"] == ["old style"]
    odd = WS.parse_output(0, LS.searx_out([{"url": GOOD}], answers=[{"url": None}, 1, {"answer": 3}, "ok"]), "q")
    assert odd["answers"] == ["ok"] and odd["x_web_search"]["answers_dropped"] == 3 and odd["results"]   # unrecognized ones dropped, without sinking the search
    with pytest.raises(WS.SearchError):
        WS.parse_output(0, b'STATUS 200\n{"results": [], "answers": {}}', "q")


def test_reason_of_separates_broken_inconclusive_and_restart_by_hand():
    assert WS.reason_of("inconclusive") == (502, "search_inconclusive")
    assert WS.reason_of("cancelled") == (503, "restarting")
    for k in ("ssh_unreachable", "upstream_down", "timeout", "too_large", "http_status", "not_json", "bad_shape",
              "all_dropped"):
        assert WS.reason_of(k) == (502, "search_failed"), k


# ═══════════ query check (pure functions) ═══════════
@pytest.mark.parametrize("q", [
    "sk-" + "proj-abcdefghijklmnop1234", "ghp_" + "A1b2" * 6, "AKIA" + "ABCDEFGH12345678", "Bearer abcdefghijklmnopqrstu",
    "-----BEGIN OPENSSH " + "PRIVATE KEY-----", "eyJ" + "hbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0",
    "private key 0x" + "ab12" * 16, "xo" + "xb-1234567890-abcdefghijkl", "a\nb", "tab\there", "x" * 301, "",
    "lone \ud800 surrogate", "s\u200bk-proj-abcdefghijklmnop1234", "next\u0085line", "para\u2029graph", "rtl\u202eoverride",
    "iso\u2066late",
])
def test_query_problem_refuses_secrets_and_malformed_queries(q):
    """Name the Break: secret-looking queries let out (queries go to external search engines) / overlong or
    control-character queries let through."""
    assert WS.query_problem(q)


@pytest.mark.parametrize("q", [   # the CJK query is deliberate: non-ASCII queries must be accepted
    "python urllib.request documentation", "ZETA 示例云 支付 API 文档", "how-to-integrate-payment-api-v2-with-webhooks-2024",
    "site:developer.contoso.example/docs/issuing-physical-cards", "sklearn tutorial", "desk-top", "x" * 300,
    "Contoso card issuing API 2026", "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645 \u06a9\u062a\u0627\u0628",
    "family \U0001F468\u200d\U0001F469\u200d\U0001F467 emoji", "co\u00adoperate",
])
def test_query_problem_lets_ordinary_queries_through(q):
    assert WS.query_problem(q) == ""


def test_parse_request_only_takes_query_and_purpose():
    assert WS.parse_request(b'{"query": "  hi  ", "purpose": "Gideon.Ask web"}') == ("hi", "gideon.askweb", "")
    for bad in (b"", b"[]", b'{"query": 1}', b'{"query": "a", "model": "x"}', b"\xff"):
        assert WS.parse_request(bad)[2], bad


# ═══════════ backend call: ssh argv / stdin / remote script ═══════════
def test_query_goes_over_stdin_never_into_argv():
    """Name the Break: the query spliced into ssh's argv (visible in ps, re-parsed by the remote shell) / BatchMode lost /
    connection reuse."""
    fake = LS.FakeSsh(LS.searx_out([{"url": GOOD}]))
    q = "rm -rf ~; $(whoami) 查询"                     # CJK on purpose: non-ASCII must also stay out of argv
    WS.search(q, ssh="nas-test", url="http://127.0.0.1:18888/search", run=fake)
    (call,) = fake.calls
    assert all("whoami" not in a and "查询" not in a for a in call["argv"])
    assert json.loads(call["data"].decode("utf-8")) == {"q": q} and call["data"].endswith(b"\n")
    argv = call["argv"]
    assert argv[0] == "ssh" and "nas-test" in argv and argv[argv.index("nas-test") + 1:argv.index("nas-test") + 3] == \
        ["python3", "-c"]
    for opt in ("BatchMode=yes", "ConnectTimeout=8", "ControlMaster=no", "ControlPath=none"):
        assert opt in argv, opt
    assert call["cap_bytes"] == 2_000_000 + 4096 and call["timeout_s"] == 30.0


def test_remote_command_survives_the_remote_shell_unchanged():
    """ssh joins the argv parts after the host name with spaces and hands them to the remote shell for re-parsing.
    Name the Break: the script is not `shlex.quote`d (the remote shell splits it into dozens of words / eats quotes and `%`)."""
    url = "http://127.0.0.1:18888/search"
    argv = WS.remote_argv("nas-test", url)
    remote = " ".join(argv[argv.index("nas-test") + 1:])
    assert shlex.split(remote) == ["python3", "-c", WS.remote_script(url)]
    p = subprocess.run(["/bin/sh", "-c", "printf %s " + " ".join(argv[argv.index("nas-test") + 3:])],
                       capture_output=True, timeout=10)
    assert p.stdout.decode("utf-8") == WS.remote_script(url)


class _FakeSearx:
    """Fake SearXNG on local loopback: records each request's method / path / form and answers per `mode`."""

    def __init__(self, mode):
        self.mode, self.seen = mode, []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                outer.seen.append({"path": self.path, "form": parse_qs(self.rfile.read(n).decode("utf-8"))})
                if outer.mode == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "/elsewhere")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = (b"x" * 2_000_001) if outer.mode == "huge" else json.dumps(
                    {"results": [{"url": GOOD, "title": "t", "content": "c", "engines": ["brave"]}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST  # noqa: N815 -- following a redirect would produce a GET; record it too

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.url = "http://127.0.0.1:%d/search" % self.httpd.server_address[1]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _run_script(url: str, query: str) -> bytes:
    p = subprocess.run([sys.executable, "-I", "-c", WS.remote_script(url)], input=WS.stdin_line(query),
                       capture_output=True, timeout=60)
    assert p.returncode == 0, p.stderr[-500:]
    return p.stdout


def test_remote_script_posts_the_query_form_with_safesearch_and_never_follows_redirects():
    """Really run the fixed remote script (local python) against a fake SearXNG on local loopback. Name the Break: not a
    POST form / format=json lost / safesearch=2 lost (bing mixes in adult sites, pitfall searxng-bing-returns-off-topic-junk) /
    redirects followed / oversized answers accepted."""
    s = _FakeSearx("ok")
    try:
        out = _run_script(s.url, "中文 查询 & q=1")       # CJK on purpose: UTF-8 form encoding
        assert s.seen == [{"path": "/search", "form": {"q": ["中文 查询 & q=1"], "format": ["json"], "safesearch": ["2"]}}]
        assert WS.parse_output(0, out, "q")["results"][0]["url"] == GOOD
    finally:
        s.close()
    s = _FakeSearx("redirect")
    try:
        assert _run_script(s.url, "q").startswith(b"STATUS 302\n") and len(s.seen) == 1   # did not follow to /elsewhere
    finally:
        s.close()
    s = _FakeSearx("huge")
    try:
        assert _run_script(s.url, "q") == b"STATUS 0 too_large\n"
    finally:
        s.close()
    assert _run_script("http://127.0.0.1:%d/search" % LS.closed_port(), "q").startswith(b"STATUS 0 upstream:")


def test_remote_read_timeout_is_upstream_trouble_not_a_missing_status_line(monkeypatch):
    """The other side sent headers and stalled halfway through the body: the remote script must report
    `STATUS 0 upstream:...`. Name the Break: the body read is not wrapped (the script crashes with no status line -> reported as
    bad_shape, looking like SearXNG's format broke)."""
    monkeypatch.setattr(WS.C, "WEB_SEARCH_UPSTREAM_TIMEOUT_S", 1)
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    release = threading.Event()

    def serve():
        c, _ = srv.accept()
        c.recv(65536)
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{\"res")
        release.wait(30)
        c.close()
    threading.Thread(target=serve, daemon=True).start()
    try:
        out = _run_script("http://127.0.0.1:%d/search" % srv.getsockname()[1], "q")
        assert out.startswith(b"STATUS 0 upstream:")
        with pytest.raises(WS.SearchError) as ei:
            WS.parse_output(0, out, "q")
        assert ei.value.kind == "upstream_down"
    finally:
        release.set()
        srv.close()


def test_remote_script_reads_at_most_max_plus_one_bytes():
    """The other side announces a huge body, writes a little over 2MB and stalls (without closing). Name the Break: the
    remote `read()` has no cap (it waits until the other side closes / times out before noticing it is too large)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    release = threading.Event()

    def serve():
        c, _ = srv.accept()
        c.recv(65536)
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 50000000\r\n\r\n")
        c.sendall(b"x" * 2_000_100)
        release.wait(30)
        c.close()
    th = threading.Thread(target=serve, daemon=True)
    th.start()
    try:
        t0 = time.monotonic()
        out = _run_script("http://127.0.0.1:%d/search" % srv.getsockname()[1], "q")
        assert out == b"STATUS 0 too_large\n" and time.monotonic() - t0 < 15
    finally:
        release.set()
        srv.close()


# ═══════════ run_remote: bounded, cancellable, reaps the whole process group ═══════════
def _py(code: str):
    return [sys.executable, "-I", "-c", code]


def test_run_remote_passes_stdin_and_returns_stdout():
    rc, out = WS.run_remote(_py("import sys; sys.stdout.write(sys.stdin.read().upper())"), b"abc\n", timeout_s=20,
                            cap_bytes=100)
    assert (rc, out) == (0, b"ABC\n")


@pytest.mark.parametrize("line, cat", [
    ("Host key verification failed.", "host_key"), ("user@nas: Permission denied (publickey).", "auth"),
    ("ssh: Could not resolve hostname nas: nodename nor servname provided", "resolve"),
    ("ssh: connect to host 10.0.0.5 port 22: Connection refused", "refused"),
    ("ssh: connect to host 10.0.0.5 port 22: Operation timed out", "timeout"),
    ("ssh: connect to host 10.0.0.5 port 22: No route to host", "no_route"), ("something else", "other"),
])
def test_ssh_own_failure_is_classified_and_the_raw_line_stays_in_the_proxy_log(line, cat, capsys):
    """rc 255 = ssh itself failed: the message only carries the class (host key / auth / resolve / refused ...), the raw
    line only goes to the proxy's own stderr. Name the Break: stderr dropped entirely / the raw line (with host, address,
    remote user name) leaks into the 502 body / healthz (visible without a key)."""
    code = "import sys; sys.stderr.write('debug noise\\n' + sys.argv[1] + '\\n'); sys.exit(255)"
    with pytest.raises(WS.SearchError) as ei:
        WS.run_remote(_py(code) + [line], b"", timeout_s=20, cap_bytes=100)
    msg = str(ei.value)
    assert ei.value.kind == "ssh_unreachable" and ("reason: %s" % cat) in msg
    assert not any(x in msg for x in ("10.0", "user@", "nas", "publickey"))
    assert line in capsys.readouterr().err
    assert WS.ssh_why(b"") == ("silent", "") and len(WS.ssh_why(b"x" * 500)[1]) == 200


def test_run_remote_does_not_hang_on_a_pipe_a_descendant_still_holds():
    """ssh exited but a descendant it started still holds stderr (ProxyCommand and the like). Name the Break: waiting for
    that pipe to reach EOF / closing a stream still being read (blocks until the descendant exits; cancel and the overall
    timeout stop working)."""
    code = ("import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'], "
            "stdout=subprocess.DEVNULL); sys.stdout.write('STATUS 200\\n{}'); sys.stdout.flush()")
    t0 = time.monotonic()
    rc, out = WS.run_remote(_py(code), b"", timeout_s=30, cap_bytes=100)
    assert (rc, out) == (0, b"STATUS 200\n{}") and time.monotonic() - t0 < 4


def test_run_remote_refuses_oversized_output():
    with pytest.raises(WS.SearchError) as ei:
        WS.run_remote(_py("import sys; sys.stdout.write('x' * 5000); sys.stdout.flush(); import time; time.sleep(30)"),
                      b"", timeout_s=20, cap_bytes=1000)
    assert ei.value.kind == "too_large"


def test_run_remote_timeout_reaps_the_whole_process_group(tmp_path):
    """Name the Break: timeout kills only the direct child (ssh's children are orphaned) / no timeout, waits forever."""
    pidfile = tmp_path / "child.pid"
    code = ("import subprocess, sys, time; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            "open(%r, 'w').write(str(c.pid)); time.sleep(60)" % str(pidfile))
    t0 = time.monotonic()
    with pytest.raises(WS.SearchError) as ei:
        WS.run_remote(_py(code), b"", timeout_s=1.5, cap_bytes=100)
    assert ei.value.kind == "timeout" and time.monotonic() - t0 < 15
    child = int(pidfile.read_text())
    t_end = time.monotonic() + 5
    while time.monotonic() < t_end:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail("grandchild %d is still alive" % child)


def test_run_remote_does_not_start_after_cancel_and_stops_on_cancel(tmp_path):
    """Name the Break: ssh started although cancel is already set / cancel while running does not reap."""
    marker = tmp_path / "started"
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(WS.SearchError) as ei:
        WS.run_remote(_py("open(%r, 'w').write('x')" % str(marker)), b"", timeout_s=20, cap_bytes=100, cancel=cancel)
    assert ei.value.kind == "cancelled" and not marker.exists()
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    t0 = time.monotonic()
    with pytest.raises(WS.SearchError) as ei:
        WS.run_remote(_py("import time; time.sleep(60)"), b"", timeout_s=30, cap_bytes=100, cancel=cancel)
    assert ei.value.kind == "cancelled" and time.monotonic() - t0 < 10


# ═══════════ rate limits (pure functions) ═══════════
def test_rate_wait_s_by_hand():
    lim = ((60.0, 2), (3600.0, 3))
    assert WS.rate_wait_s([], 100.0, lim) == 0.0
    assert WS.rate_wait_s([90.0], 100.0, lim) == 0.0
    assert WS.rate_wait_s([90.0, 95.0], 100.0, lim) == 50.0               # 2 per minute: wait for the 90 stamp to leave the 60s window
    assert WS.rate_wait_s([10.0, 90.0], 100.0, lim) == 0.0                # the 10 stamp left the minute window long ago
    assert WS.rate_wait_s([10.0, 20.0, 90.0], 100.0, lim) == 3510.0      # 3 per hour: wait for the 10 stamp to leave the hour window
    assert WS.rate_wait_s([1.0, 2.0, 3.0, 4.0], 100.0, ((3600.0, 3),)) == 3502.0   # of 4 stamps, the 2nd earliest must leave the window


# ═══════════ search gate ═══════════
class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _gate(clock, *, g_min=3, g_hour=100, w_min=2, w_hour=100, pending=2, fn=None):
    backend = D.WebSearchBackend(ssh="nas-test", url="http://127.0.0.1:1/search", slots=1, per_min=g_min, per_hour=g_hour)
    rules = {n: D.WebSearchRule(max_pending=pending, per_min=w_min, per_hour=w_hour) for n in ("work", "gideon")}
    seen = []

    def default_fn(q, cancel):
        seen.append(q)
        return {"query": q, "results": [], "unresponsive_engines": [], "answers": [], "x_web_search": {}}
    return WS.Gate(backend, rules, search_fn=fn or default_fn, clock=clock), seen


def _body(q="python docs", purpose="t.search"):
    return json.dumps({"query": q, "purpose": purpose}).encode()


def test_gate_rate_limits_the_caller_and_the_whole_service():
    """Name the Break: rate limit only per caller / only service-wide / rejected requests also recorded / Retry-After is not
    "when the earliest stamp leaves the window"."""
    clk = _Clock()
    g, seen = _gate(clk)
    assert [g.handle("work", _body()).status for _ in range(2)] == [200, 200]
    clk.t += 10
    o = g.handle("work", _body())
    assert (o.status, o.reason, o.retry_after_s, o.queue) == (429, "rate_limited", 50, "rate_limited")
    assert "caller work" in o.why and "callers.work.web_search" in o.why
    assert g.handle("gideon", _body()).status == 200                       # 3rd search service-wide
    o = g.handle("gideon", _body())
    assert (o.status, o.reason) == (429, "rate_limited") and "the whole service" in o.why
    assert len(seen) == 3                                                   # none of the rejected ones were sent
    clk.t += 51
    assert g.handle("work", _body()).status == 200


def test_gate_answers_restarting_while_closing_without_searching_or_spending_quota():
    """Name the Break: a request holding a slot during shutdown still goes out over ssh / the shutdown 503 consumes quota."""
    clk = _Clock()
    g, seen = _gate(clk, w_min=1)
    o = g.handle("work", _body(), closing=lambda: True)
    assert (o.status, o.reason, o.retry_after_s) == (503, "restarting", 3) and seen == []
    assert g.handle("work", _body()).status == 200 and len(seen) == 1   # the one above did not consume the 1-per-minute quota


def test_retry_after_is_the_longest_binding_window():
    """The service-wide per-minute limit and the caller's per-hour limit both block: Retry-After must wait until both allow.
    Name the Break: only the first bucket reported (comes back after 5s and is blocked again)."""
    clk = _Clock()
    g, _ = _gate(clk, g_min=2, w_min=10, w_hour=2)
    assert [g.handle("work", _body()).status for _ in range(2)] == [200, 200]
    clk.t += 55
    o = g.handle("work", _body())
    assert (o.status, o.retry_after_s) == (429, 3545) and "caller work" in o.why


def test_gate_refuses_bad_queries_before_taking_a_slot_or_a_quota():
    clk = _Clock()
    g, seen = _gate(clk, w_min=1)
    o = g.handle("work", _body("ghp_" + "A1b2" * 6))
    assert (o.status, o.kind) == (400, "query_refused") and "ghp_" not in o.why
    assert g.handle("work", b"{}").status == 400
    assert g.handle("work", _body()).status == 200 and len(seen) == 1     # the first two did not consume quota


def test_gate_maps_backend_failures_and_keeps_the_query_out_of_status():
    errs = iter([WS.SearchError("inconclusive", "no results and some engines failed"), WS.SearchError("ssh_unreachable", "ssh unreachable")])

    def fn(q, cancel):
        raise next(errs)
    clk = _Clock()
    g, _ = _gate(clk, fn=fn)
    o = g.handle("work", _body("secret-ish topic"))
    assert (o.status, o.reason, o.kind, o.retry_after_s) == (502, "search_inconclusive", "inconclusive", None)
    o = g.handle("work", _body("secret-ish topic"))
    assert (o.status, o.reason, o.kind) == (502, "search_failed", "ssh_unreachable")
    st = g.status()
    assert st["searches_last_hour"] == 2 and st["last_error"]["kind"] == "ssh_unreachable"
    assert "secret-ish" not in json.dumps(st, ensure_ascii=False)


def test_gate_queue_full_and_closed():
    """Name the Break: a caller's in-flight searches not capped by max_pending / new ones admitted after shutdown."""
    hold, entered = threading.Event(), threading.Event()

    def fn(q, cancel):
        entered.set()
        hold.wait(10)
        return {"query": q, "results": [], "unresponsive_engines": [], "answers": [], "x_web_search": {}}
    g, _ = _gate(time.monotonic, pending=1, fn=fn)
    th = threading.Thread(target=g.handle, args=("work", _body()))
    th.start()
    try:
        assert entered.wait(5)
        o = g.handle("work", _body())
        assert (o.status, o.reason) == (429, "queue_full")
        assert g.close(why="proxy restarting", retry_after_s=3) == 0
        o = g.handle("gideon", _body())
        assert (o.status, o.reason, o.retry_after_s) == (503, "restarting", 3)
    finally:
        hold.set()
        th.join(10)


# ═══════════ proxy wiring (real proxy + injected ssh) ═══════════
def _post(base, path, body, key, *, method="POST"):
    port = int(base.split(":")[2].split("/")[0])
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        c.request(method, path, body=body, headers={"Authorization": "Bearer %s" % key, "Content-Type": "application/json"})
        r = c.getresponse()
        return r.status, json.loads(r.read() or b"{}"), r.getheader("Retry-After")
    finally:
        c.close()


@pytest.fixture
def ws_stack(tmp_path):
    made = []

    def make(*outs, callers=None, **over):
        fake = LS.FakeSsh(*outs)
        home = tmp_path / ("s%d" % len(made))
        home.mkdir()
        s = LS.Stack(home, None, engine_addr=("127.0.0.1", LS.closed_port()), callers=callers or LS.ws_callers(),
                     web_search=dict(LS.WS_BACKEND), web_search_run=fake, **over)
        made.append(s)
        return s, fake
    yield make
    for s in made:
        s.close()


def test_proxy_serves_web_search_and_logs_no_query_text(ws_stack):
    """Name the Break: path not wired / result shape changed / usage log records the query or results / the accounted model
    is not web_search:<purpose>."""
    s, fake = ws_stack(LS.searx_out([{"url": GOOD, "title": "urllib.request"}], unresponsive=[("google", "denied")]))
    status, obj, _ = _post(s.base_url, "/v1/web_search", _body("zebra-unique-term", "t.lookup"), LS.WORK_KEY)
    assert status == 200
    assert obj["results"] == [{"title": "urllib.request", "url": GOOD, "content": "c0", "engines": ["duckduckgo"]}]
    assert obj["unresponsive_engines"] == ["google:denied"] and obj["query"] == "zebra-unique-term"
    (row,) = s.usage_rows("work", 1)
    assert (row["path"], row["status"], row["model"], row["queue"]) == ("/v1/web_search", 200, "web_search:t.lookup",
                                                                         "admitted")
    raw = open(LS.U.day_path(s.usage_root, "work", P._today()), encoding="utf-8").read()
    assert "zebra" not in raw and GOOD not in raw
    assert len(fake.calls) == 1


def test_proxy_refuses_who_cannot_search(ws_stack, tmp_path):
    callers = LS.ws_callers()
    del callers["gideon"]["web_search"]
    s, fake = ws_stack(LS.searx_out([{"url": GOOD}]), callers=callers)
    assert _post(s.base_url, "/v1/web_search", _body(), "wrong-key-" + "x" * 30)[0] == 401
    assert _post(s.base_url, "/v1/web_search", _body(), LS.GIDEON_KEY)[0] == 403
    assert _post(s.base_url, "/v1/web_search", None, LS.WORK_KEY, method="GET")[0] == 405
    status, obj, _ = _post(s.base_url, "/v1/web_search", _body("Bearer abcdefghijklmnopqrstu"), LS.WORK_KEY)
    assert status == 400 and obj["error"]["kind"] == "query_refused" and "abcdefghijkl" not in obj["error"]["message"]
    assert fake.calls == []
    (tmp_path / "plain").mkdir()
    plain = LS.Stack(tmp_path / "plain", None, engine_addr=("127.0.0.1", LS.closed_port()))
    try:
        assert _post(plain.base_url, "/v1/web_search", _body(), LS.WORK_KEY)[0] == 404
    finally:
        plain.close()


def test_proxy_reports_inconclusive_and_rate_limits_with_reasons(ws_stack):
    s, _ = ws_stack(LS.searx_out([], unresponsive=[("google", "denied")]),
                    callers=LS.ws_callers(per_min=1))
    status, obj, _ = _post(s.base_url, "/v1/web_search", _body(), LS.WORK_KEY)
    assert status == 502 and obj["error"]["reason"] == "search_inconclusive" and obj["error"]["type"] == "search_error"
    status, obj, ra = _post(s.base_url, "/v1/web_search", _body(), LS.WORK_KEY)
    assert status == 429 and obj["error"]["reason"] == "rate_limited" and 55 <= int(ra) <= 60
    assert obj["error"]["message"].startswith("rate limit exceeded (HTTP 429")             # English retry marker (same as the generation path)


def test_healthz_reports_the_gate_without_query_text(ws_stack):
    s, _ = ws_stack(LS.searx_out([{"url": GOOD}]))
    _post(s.base_url, "/v1/web_search", _body("zebra-unique-term"), LS.WORK_KEY)
    port = int(s.base_url.split(":")[2].split("/")[0])
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    c.request("GET", "/healthz")
    h = json.loads(c.getresponse().read())
    c.close()
    assert h["web_search"]["searches_last_hour"] == 1 and h["web_search"]["last_error"] is None
    assert h["web_search"]["slots"] == 1
    assert "zebra" not in json.dumps(h) and "nas-test" not in json.dumps(h)   # visible without a key: backend location must not leak


def test_drain_cuts_an_in_flight_search_and_answers_restarting(ws_stack):
    """Name the Break: shutdown does not reap in-flight searches (ssh hangs until pm2 SIGKILL) / reaped ones answered as
    search_failed instead of the retryable restarting."""
    def blocking(cancel):
        assert cancel.wait(10)
        raise WS.SearchError("cancelled", "the proxy is shutting down; this search was reaped")
    s, _ = ws_stack(blocking)
    got = {}
    th = threading.Thread(target=lambda: got.update(r=_post(s.base_url, "/v1/web_search", _body(), LS.WORK_KEY)))
    th.start()
    t_end = time.monotonic() + 5
    while s.settings.active_count() == 0 and time.monotonic() < t_end:
        time.sleep(0.02)
    res = P.drain(s.settings, None, drain_s=0.2, cut_grace_s=3.0)
    th.join(10)
    status, obj, ra = got["r"]
    assert (status, obj["error"]["reason"], ra) == (503, "restarting", "3") and res["cut"] == 1


# ═══════════ deploy config / capabilities ═══════════
def test_deploy_config_web_search_shape_has_no_defaults(tmp_path):
    d = make_deploy(tmp_path, web_search=dict(LS.WS_BACKEND), callers=LS.ws_callers())
    assert d.web_search == D.WebSearchBackend("nas-test", "http://127.0.0.1:18888/search", 1, 50, 500)
    assert d.web_search_rules()["work"] == D.WebSearchRule(2, 20, 200) and d.web_search_callers() == ("work", "gideon")
    bad = [
        dict(callers=LS.ws_callers()),                                                    # rules but no backend
        dict(web_search=dict(LS.WS_BACKEND, ssh="-oProxyCommand=evil"), callers=LS.ws_callers()),
        dict(web_search=dict(LS.WS_BACKEND, ssh="nas evil"), callers=LS.ws_callers()),
        dict(web_search=dict(LS.WS_BACKEND, url="http://searx.example.com/search"), callers=LS.ws_callers()),
        dict(web_search=dict(LS.WS_BACKEND, url="https://127.0.0.1:18888/search"), callers=LS.ws_callers()),
        dict(web_search=dict(LS.WS_BACKEND, url="http://127.0.0.1:18888/search'+x"), callers=LS.ws_callers()),
        dict(web_search=dict(LS.WS_BACKEND, url="http://127.0.0.1/search"), callers=LS.ws_callers()),
        dict(web_search=dict(LS.WS_BACKEND, url="http://127.0.0.1:abc/search"), callers=LS.ws_callers()),
        dict(web_search=dict(LS.WS_BACKEND, url="http://u:p@127.0.0.1:18888/search"), callers=LS.ws_callers()),
        dict(web_search=dict(LS.WS_BACKEND, url="http://127.0.0.1:18888/se arch"), callers=LS.ws_callers()),
        dict(web_search={k: v for k, v in LS.WS_BACKEND.items() if k != "per_hour"}, callers=LS.ws_callers()),
        dict(web_search=dict(LS.WS_BACKEND, extra=1), callers=LS.ws_callers()),
        dict(web_search=dict(LS.WS_BACKEND, slots=0), callers=LS.ws_callers()),
        dict(web_search=dict(LS.WS_BACKEND, per_min=True), callers=LS.ws_callers()),
        dict(web_search=dict(LS.WS_BACKEND), callers=LS.ws_callers(per_hour=None)),
        dict(web_search=dict(LS.WS_BACKEND), callers=dict(LS.ws_callers(), **{"isolation-probe": {
            "default_priority": "interactive", "max_pending": 2, "probe": True, "web_search": dict(LS.WS_RULE)}})),
    ]
    for over in bad:
        with pytest.raises(D.ConfigError):
            D.parse(deploy_dict(**over), home=str(tmp_path))
    nobody = D.parse(deploy_dict(web_search=dict(LS.WS_BACKEND)), home=str(tmp_path))
    assert any("web_search" in p for p in D.problems(nobody))


def test_capabilities_web_search_block_by_hand(tmp_path):
    assert CAP.build(make_deploy(tmp_path))["web_search"] is None
    got = CAP.build(make_deploy(tmp_path, web_search=dict(LS.WS_BACKEND), callers=LS.ws_callers()))["web_search"]
    assert got == {"path": "/v1/web_search", "max_query_chars": 300, "max_results": 8, "max_snippet_chars": 300,
                   "max_url_chars": 500, "timeout_s": 30.0, "queue_wait_max_s": 20.0}
    assert "nas-test" not in json.dumps(got) and "18888" not in json.dumps(got)           # backend location must not leak


def test_friday_deploy_config_offers_web_search_to_work_and_gideon():
    """Name the Break: friday's deploy config lost web search / gave it to a probe caller / the backend is not the NAS."""
    repo = os.path.dirname(_T)
    d = D.load(os.path.join(repo, "deploy", "friday", "serve.json"), home="/home/x")
    assert d.web_search is not None and d.web_search.ssh == "nas" and d.web_search.url == "http://127.0.0.1:18888/search"
    assert set(d.web_search_callers()) == {"work", "gideon"} and D.problems(d) == []


def test_cli_web_search_prints_results_and_signals_failure_by_rc(ws_stack, tmp_path, capsys):
    """`local-llm web-search`: rc 0 + JSON result; backend gives no verdict -> rc 3 + failure. Name the Break: subcommand
    not wired / rc convention changed."""
    from local_llm import cli  # noqa: PLC0415
    kf = tmp_path / "work.key"
    kf.write_text(LS.WORK_KEY)
    os.chmod(kf, 0o600)
    s, _ = ws_stack(LS.searx_out([{"url": GOOD}]), LS.searx_out([], unresponsive=[("google", "denied")]))
    argv = ["web-search", "--base-url", s.base_url, "--key-file", str(kf), "--caller", "work", "--purpose", "t.cli",
            "--query", "python docs", "--budget-s", "20", "--json"]
    assert cli.main(argv) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["results"][0]["url"] == GOOD and out["advice"] == ""
    assert cli.main(argv) == 3
    out = json.loads(capsys.readouterr().out)
    assert (out["ok"], out["failure"], out["advice"]) == (False, "search_inconclusive", "fallback")


def test_usage_summary_counts_rate_limited_searches_as_rejected(ws_stack):
    s, _ = ws_stack(LS.searx_out([{"url": GOOD}]), callers=LS.ws_callers(per_min=1))
    assert _post(s.base_url, "/v1/web_search", _body(), LS.WORK_KEY)[0] == 200
    assert _post(s.base_url, "/v1/web_search", _body(), LS.WORK_KEY)[0] == 429
    s.usage_rows("work", 2)
    summ = LS.U.summarize(s.usage_root, days=1)["work"]
    assert (summ["requests"], summ["errors"], summ["rejected"]) == (2, 1, 1)


def test_cli_web_search_usage_errors_and_no_query_echo(ws_stack, tmp_path, capsys):
    from local_llm import cli  # noqa: PLC0415
    kf = tmp_path / "work.key"
    kf.write_text(LS.WORK_KEY)
    os.chmod(kf, 0o600)
    s, _ = ws_stack(LS.searx_out([{"url": GOOD}]))
    base = ["web-search", "--base-url", s.base_url, "--key-file", str(kf), "--caller", "work", "--purpose", "t.cli",
            "--budget-s", "20", "--json"]
    assert cli.main(base + ["--query", "@" + str(tmp_path / "missing.txt")]) == 2
    assert cli.main(base + ["--query", "zebra-unique-term"]) == 0
    assert "zebra" not in capsys.readouterr().out
