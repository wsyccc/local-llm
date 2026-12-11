# -*- coding: utf-8 -*-
"""`local_llm.client.reach` -- how this host reaches the proxy: direct / on-demand SSH forward via an allowlisted host / unreachable. Ported from the dev harness's
`tests/test_localllm_reach.py`: the machine tables (which connect directly, who forwards via whom, each host's ssh alias) are now **passed in by the caller** (⛔ the library knows no hosts).

⛔ Not a single real ssh is started: the forward lifecycle is tested with a fake ssh (a small python program written to tmp, injected via `open_forward(popen=…)`) --
like real ssh it listens on the local port given by `-L`, only exits after reading stdin to EOF, and writes "how I exited" to a state directory.
Client-via-forward tests: the "forwarded port" = the port of a **real proxy** on loopback (fake forward); the caller's configured address is a port nobody listens on -- actually connecting to it goes red.
"""
from __future__ import annotations

import contextlib
import os
import signal
import socket
import subprocess
import sys
import textwrap
import threading

_T = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.join(os.path.dirname(_T), "src")
for _p in (_SRC, _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

import llmstack as LS  # noqa: E402
from local_llm.client import core as CL  # noqa: E402
from local_llm.client import reach as R  # noqa: E402

MSGS = [{"role": "user", "content": "hello"}]
#: The caller's own machine table (example: three direct hosts, the laptop forwards via server).
DIRECT = ("server", "rusty", "friday")
FORWARD = {"mac": "server"}
FLEET_SSH = {"mac": None, "server": "server-remote", "rusty": "rusty", "friday": "friday"}


# ═══════════ Criteria (pure) ═══════════
def test_plan_routes_by_declared_machine_name_not_by_address():
    """Expected values hand-written. Goes red if: the laptop goes back to direct (hitting pf drops again) / an unregistered host is treated as direct (36 seconds wasted) /
    an unreadable name is treated as unreachable (unknown != no) / the decision ignores the caller's tables."""
    got = {m: R.plan(m, FLEET_SSH, direct=DIRECT, forward=FORWARD) for m in ("server", "rusty", "friday", "mac", "nas", "")}
    assert {m: r.kind for m, r in got.items()} == {
        "server": "direct", "rusty": "direct", "friday": "direct", "mac": "forward", "nas": "blocked", "": "direct"}
    assert (got["mac"].via, got["mac"].ssh_alias, got["mac"].machine) == ("server", "server-remote", "mac")
    assert "nas" in got["nas"].why and "server" in got["nas"].why
    nohop = R.plan("mac", {"server": None}, direct=DIRECT, forward=FORWARD)   # forwarding host has no ssh alias -> cannot forward = unreachable
    assert nohop.kind == "blocked" and "ssh" in nohop.why and "server" in nohop.why
    assert R.plan("mac", FLEET_SSH, direct=("mac",), forward=FORWARD).kind == "direct"   # the table is the caller's: same host, different table -> direct


def test_forward_argv_cannot_outlive_its_caller():
    """The forward command line is the "close after use, nothing long-running" mechanism. Goes red if: switched to `-N` (ssh becomes a persistent orphan when the caller is SIGKILLed) /
    piggybacks on ControlMaster (`-L` hangs off the persistent master) / ExitOnForwardFailure removed / listens on 0.0.0.0 (others on the LAN could borrow the forward)."""
    argv = R.forward_argv("server-remote", 40123, ("10.0.0.9", 18080))
    opts = {argv[i + 1] for i, a in enumerate(argv) if a == "-o"}
    assert {"ControlMaster=no", "ControlPath=none", "ExitOnForwardFailure=yes", "BatchMode=yes"} <= opts
    assert "-N" not in argv and argv[argv.index("-L") + 1] == "127.0.0.1:40123:10.0.0.9:18080"
    assert argv[-2:] == ["server-remote", "cat >/dev/null"]       # remote reads stdin: once the local pipe closes (incl. being killed), the session ends


def test_forward_url_health_url_and_target_keep_the_proxy_path():
    assert R.forward_url(40123, "http://10.0.0.9:18080/v1") == "http://127.0.0.1:40123/v1"
    assert R.health_url("http://127.0.0.1:40123/v1") == "http://127.0.0.1:40123/healthz"
    assert R.target_of("http://10.0.0.9:18080/v1") == ("10.0.0.9", 18080)
    assert R.target_of("http://proxy.lan/v1") == ("proxy.lan", 80)


def test_endpoint_never_raises():
    """blocked -> no connection; direct -> the caller's configured address (or the route's own); forward fails to start -> `forward_failed` (⛔ not raised)."""
    with R.endpoint(R.Route(R.KIND_BLOCKED, why="unreachable"), base_url="http://h:1/v1") as ep:
        assert (ep.base_url, ep.failure, ep.detail) == ("", R.EP_BLOCKED, "unreachable")
    with R.endpoint(R.Route(R.KIND_DIRECT), base_url="http://h:1/v1") as ep:
        assert (ep.base_url, ep.failure) == ("http://h:1/v1", "")
    with R.endpoint(R.fixed("http://127.0.0.1:2/v1"), base_url="http://h:1/v1") as ep:
        assert ep.base_url == "http://127.0.0.1:2/v1"

    @contextlib.contextmanager
    def broken(alias, *, target):
        raise FileNotFoundError("ssh not installed")
        yield 0  # pragma: no cover
    fwd = R.Route(R.KIND_FORWARD, machine="mac", via="server", ssh_alias="server-remote")
    with R.endpoint(fwd, base_url="http://h:1/v1", opener=broken) as ep:
        assert ep.failure == R.EP_FORWARD_FAILED and ep.via == "server" and "ssh not installed" in ep.detail


# ═══════════ Forward lifecycle (fake ssh) ═══════════
_FAKE_SSH = textwrap.dedent('''\
    import os, socket, sys, threading
    state = sys.argv[1]; argv = sys.argv[2:]
    def mark(name, text=""):
        with open(os.path.join(state, name), "a", encoding="utf-8") as fh:
            fh.write(text + "\\n")
    mode = open(os.path.join(state, "mode"), encoding="utf-8").read().strip()
    mark("calls", " ".join(argv))
    port = int(argv[argv.index("-L") + 1].split(":")[1])
    if mode == "bindfail_once" and not os.path.exists(os.path.join(state, "tried")):
        mark("tried")
        sys.stderr.write("bind [127.0.0.1]:%d: Address already in use\\n" % port); sys.exit(255)
    if mode == "authfail":
        sys.stderr.write("user@10.0.0.6: Permission denied (publickey).\\n"); sys.exit(255)
    if mode != "hang":
        srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", port)); srv.listen(16)
        def acc():
            while True:
                c, _ = srv.accept(); c.close()
        threading.Thread(target=acc, daemon=True).start()
        mark("listening", str(port))
    sys.stdin.read()            # like remote `cat >/dev/null`: leaves only on EOF (local pipe closed / caller died)
    mark("eof")
''')


@pytest.fixture
def fake_ssh(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    prog = tmp_path / "fake_ssh.py"
    prog.write_text(_FAKE_SSH, encoding="utf-8")
    procs = []

    def popen(argv, **kw):
        p = subprocess.Popen([sys.executable, "-I", str(prog), str(state), *argv], **kw)
        procs.append(p)
        return p

    def use(mode):
        (state / "mode").write_text(mode, encoding="utf-8")
        return popen
    use.state, use.procs, use.prog = state, procs, prog
    yield use
    for p in procs:
        if p.poll() is None:
            p.kill()
            p.wait()


def _lines(state, name):
    p = state / name
    return p.read_text(encoding="utf-8").splitlines() if p.exists() else []


def test_forward_is_open_only_inside_the_with_and_closes_by_eof_not_by_kill(fake_ssh):
    """Goes red if: leaving the with block does not close it (forward persists) / closing terminates directly without closing stdin first (remote cat would not end normally) / the port is handed out before ready."""
    popen = fake_ssh("ok")
    with R.open_forward("server-remote", target=("10.0.0.9", 18080), popen=popen) as port:
        socket.create_connection(("127.0.0.1", port), timeout=5).close()      # already listening when handed out
        assert fake_ssh.procs[0].poll() is None and _lines(fake_ssh.state, "eof") == []
    assert fake_ssh.procs[0].returncode == 0 and _lines(fake_ssh.state, "eof") == [""]   # left on its own after EOF, not killed
    assert "127.0.0.1:%d:10.0.0.9:18080" % port in _lines(fake_ssh.state, "calls")[0]


def test_forward_retries_once_with_another_port_when_the_port_was_taken(fake_ssh):
    """A free port was grabbed by someone else in the instant between "we release it -> ssh binds it". Goes red if: no retry -> an occasional port race makes one call unusable."""
    popen = fake_ssh("bindfail_once")
    with R.open_forward("server-remote", target=("10.0.0.9", 18080), popen=popen) as port:
        assert port > 0
    assert len(fake_ssh.procs) == 2


def test_forward_that_fails_for_another_reason_is_not_retried(fake_ssh):
    """Auth failure / unknown alias != port race: retrying only keeps the caller waiting longer. Goes red if: it retries unconditionally."""
    popen = fake_ssh("authfail")
    with pytest.raises(R.ForwardError) as ei:
        with R.open_forward("server-remote", target=("10.0.0.9", 18080), popen=popen):
            pass
    assert "Permission denied" in str(ei.value) and len(fake_ssh.procs) == 1


def test_forward_that_never_gets_ready_is_given_up_and_closed(fake_ssh):
    """Goes red if: the readiness wait has no cap (caller left hanging until the budget runs out) / the ssh is not reaped when giving up (left running)."""
    popen = fake_ssh("hang")
    with pytest.raises(R.ForwardError) as ei:
        with R.open_forward("server-remote", target=("10.0.0.9", 18080), popen=popen, ready_timeout_s=0.5):
            pass
    assert "not ready" in str(ei.value)
    assert fake_ssh.procs[0].poll() is not None and _lines(fake_ssh.state, "eof") == [""]


def test_a_caller_killed_mid_call_leaves_no_tunnel_behind(fake_ssh, tmp_path):
    """Close after use, nothing long-running -- also when the caller is SIGKILLed (finally never runs): the kernel closes the stdin pipe it held, remote cat reads EOF,
    and ssh exits too. Goes red if: the forward switches to `-N` / no stdin pipe -> the fake ssh never reads EOF and the eof marker never appears."""
    fake_ssh("ok")
    child = tmp_path / "caller.py"
    child.write_text(textwrap.dedent('''\
        import subprocess, sys, time
        sys.path.insert(0, sys.argv[1])
        from local_llm.client import reach as R
        def popen(argv, **kw):
            return subprocess.Popen([sys.executable, "-I", sys.argv[2], sys.argv[3], *argv], **kw)
        with R.open_forward("server-remote", target=("10.0.0.9", 18080), popen=popen) as port:
            print(port, flush=True)
            time.sleep(120)
    '''), encoding="utf-8")
    p = subprocess.Popen([sys.executable, "-I", str(child), _SRC, str(fake_ssh.prog), str(fake_ssh.state)],
                         stdout=subprocess.PIPE, text=True)
    try:
        assert int(p.stdout.readline()) > 0                   # forward is already open
        assert _lines(fake_ssh.state, "eof") == []
        os.kill(p.pid, signal.SIGKILL)
        p.wait()
        done = threading.Event()
        for _ in range(200):                                  # bounded polling waits for a fact (not a criterion)
            if _lines(fake_ssh.state, "eof"):
                done.set()
                break
            done.wait(0.05)
        assert _lines(fake_ssh.state, "eof") == [""]
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()


# ═══════════ Client via forward (fake forward = hand out this host's real proxy port) ═══════════
_FWD = R.Route(R.KIND_FORWARD, machine="mac", via="server", ssh_alias="server-remote")
NOBODY_PORT = LS.closed_port()
NOBODY = "http://127.0.0.1:%d/v1" % NOBODY_PORT


def _opener(events, port):
    @contextlib.contextmanager
    def op(alias, *, target):
        events.append(("open", alias, target))
        try:
            yield port
        finally:
            events.append(("close", alias, target))
    return op


@pytest.fixture
def proxy(tmp_path):
    e = LS.FakeEngine([LS.ok_json("sure")])
    s = LS.Stack(tmp_path, e)
    yield s, e
    s.close()
    e.close()


def test_client_on_a_forward_route_talks_through_the_forward_and_closes_it(proxy):
    """Both capabilities and generation go through the forwarded port; the forward's remote target = the caller's configured proxy address. Expected order hand-written: open forward -> request -> close forward.
    Goes red if: the forward path still connects to the caller's configured LAN address (nobody listens here) / the forward is not closed after the call / wrong target."""
    s, e = proxy
    events = []
    port = int(s.base_url.rsplit(":", 1)[1].split("/")[0])
    k = LS.Kit()
    r = k.client(NOBODY, route=lambda: _FWD, opener=_opener(events, port)).chat(
        MSGS, purpose="t.fwd", max_tokens=20, budget_s=30, priority="interactive")
    assert r.ok and r.text == "sure" and len(e.seen) == 1 and e.seen[0]["path"] == "/v1/chat/completions"
    target = ("127.0.0.1", NOBODY_PORT)
    assert events == [("open", "server-remote", target), ("close", "server-remote", target)]


def test_client_forward_that_cannot_open_is_unreachable_at_once_and_sends_nothing(proxy):
    """Forward fails to start (forwarding host unreachable / ssh auth failure) -> return immediately, ⛔ no repeated attempts within the budget.
    Goes red if: the exception from starting the forward propagates (the client contract is never raise) / falls back to direct / fetches the key."""
    _s, e = proxy

    @contextlib.contextmanager
    def broken(alias, *, target):
        raise R.ForwardError("ssh exited (rc=255): Permission denied (publickey)")
        yield 0  # pragma: no cover
    k = LS.Kit()
    r = k.client(NOBODY, route=lambda: _FWD, opener=broken).chat(MSGS, purpose="t.fwd", max_tokens=20, budget_s=60,
                                                                 priority="interactive")
    assert not r.ok and r.failure == CL.FAIL_UNREACHABLE and r.attempts == [] and k.slept == [] and k.key_calls == []
    assert "server" in r.detail and "Permission denied" in r.detail and e.seen == []


def test_client_blocked_route_is_not_allowlisted_without_fetching_a_key():
    """A host that neither connects directly nor has a registered forward -> no request, no key, no backoff (outside the allowlist pf drops packets; without checking first it would wait "connect timeout x retries" for nothing)."""
    k = LS.Kit()
    r = k.client(NOBODY, route=lambda: R.plan("nas", {}, direct=DIRECT, forward=FORWARD)).chat(
        MSGS, purpose="t.blk", max_tokens=20, budget_s=60, priority="interactive")
    assert r.failure == "not_allowlisted" and r.advice == CL.ADVICE_FALLBACK and k.key_calls == [] and r.attempts == []
    assert k.slept == [] and "nas" in r.detail
    assert "not_allowlisted" in CL.CONFIG_FAILURES and "not_allowlisted" not in CL.TRANSIENT


def test_explicit_base_url_is_never_routed():
    """Caller gave no `route` = connect to its configured address, no machine check. Goes red if: the default route checks the host name / starts a forward."""
    rt = CL.Client(base_url="http://127.0.0.1:9/v1/", key=lambda force=False: "k", caller="me").route()
    assert rt.kind == "direct" and rt.base_url == "http://127.0.0.1:9/v1"
    fx = R.fixed("http://127.0.0.1:9/v1")
    assert (fx.kind, fx.base_url, fx.ssh_alias) == ("direct", "http://127.0.0.1:9/v1", "")
