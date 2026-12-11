# -*- coding: utf-8 -*-
"""local_llm.client.reach -- how this host reaches the proxy: direct / SSH forward via another host / unreachable (pure criteria + one on-demand forward).

Why "forwarding": the proxy's source allowlist (deployment config `allowed_peers` + host pf) only admits a few hosts; a host outside it (e.g. the owner's laptop)
that wants to use it opens, **for this one call**, an SSH local forward via an allowlisted host (`ssh -L 127.0.0.1:<free port>:<proxy host>:<proxy port> <that host's ssh alias>`),
closed as soon as the call ends, ⛔ no long-running component. The proxy sees the forwarding host as the source (allowlisted), so neither pf nor the proxy changes.

## Criteria (pure function `plan`; by **machine name**, ⛔ not by IP)
"What this host is called, which hosts connect directly, who forwards via whom, the forwarding host's ssh alias" all belong to the **caller** (its machine inventory) and are passed in:
- host name in `direct` -> `direct`;
- host name in `forward` (machine name -> forwarding host name) -> `forward`, ssh alias from `fleet_ssh[forwarding host]`; no alias -> `blocked`;
- name unreadable -> `direct` (unknown != no: connect directly as usual);
- name readable but in neither -> `blocked`.
`blocked` = the caller **sends no request and fetches no key**, returning `not_allowlisted` immediately (sources outside the allowlist are **dropped** by pf, not answered with 403; without checking first it would waste
"connect timeout x retries + backoff" ~= 36 seconds). Forward fails to start (ssh failure / port not ready) -> returns "forward failed", the caller records `unreachable`,
⛔ no retrying the forward (again, no pointless waiting).

## Forward lifecycle (`open_forward`)
- The remote command is `cat >/dev/null` with a pipe on local stdin: closing the pipe (or this process being killed, the kernel closing the pipe) -> remote cat reads EOF and exits ->
  the ssh session ends -> the forward goes away. => even if this process is SIGKILLed, **no** orphan `ssh -L` is left behind (`-N` cannot guarantee that).
- `ControlMaster=no` / `ControlPath=none`: do not piggyback on connection sharing from the ssh config -- with sharing, `-L` hangs off the persistent master and does not go away after use.
- `ExitOnForwardFailure=yes`: if the local port cannot be bound, ssh exits immediately (the free port was grabbed in the meantime; retry once with another port).
- Ready = the local port accepts connections (ssh only listens after authentication).
"""
from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import sys
import time
import urllib.parse
from typing import Callable, Dict, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Tuple

KIND_DIRECT, KIND_FORWARD, KIND_BLOCKED = "direct", "forward", "blocked"
#: The two values of `Endpoint.failure` (callers map them to their own failure classes: blocked -> `not_allowlisted`, forward_failed -> `unreachable`).
EP_BLOCKED, EP_FORWARD_FAILED = "blocked", "forward_failed"

#: ssh connect timeout (seconds; same number as other `ssh -o ConnectTimeout` uses in the repo).
CONNECT_TIMEOUT_S = 8
#: Max wait for the forward to become ready (seconds): ssh connect + auth + start listening. Laptop -> server direct, usually under 1 second.
READY_TIMEOUT_S = 15.0
#: Readiness probe interval (seconds).
READY_POLL_S = 0.1
#: How long to wait for ssh to exit on its own when closing the forward (seconds), then terminate -> kill.
CLOSE_WAIT_S = 3.0
#: Keepalive during long streaming calls (seconds x count): if the server side disappears, ssh exits and the caller reads a cut stream (TRANSIENT) instead of hanging until the budget runs out.
SERVER_ALIVE_INTERVAL_S = 15
SERVER_ALIVE_COUNT_MAX = 3
#: Max number of port changes when the local port is taken (ssh reports it cannot bind).
BIND_TRIES = 2


class Route(NamedTuple):
    kind: str                 # KIND_DIRECT | KIND_FORWARD | KIND_BLOCKED
    machine: str = ""         # this host's machine name ("" if unreadable)
    via: str = ""             # forwarding host's machine name (forward)
    ssh_alias: str = ""       # forwarding host's ssh alias (forward)
    why: str = ""             # human-readable explanation (for blocked, the sentence given to the caller)
    base_url: str = ""        # where to connect for direct (empty = the caller's configured address)


class Endpoint(NamedTuple):
    base_url: str             # where this call connects (empty on failure)
    failure: str = ""         # "" | EP_BLOCKED | EP_FORWARD_FAILED
    detail: str = ""
    via: str = ""             # which host forwarded it (direct = "")


class ForwardError(RuntimeError):
    pass


# ── Criteria (pure) ───────────────────────────────────────────────────────────────
def plan(machine: Optional[str], fleet_ssh: Mapping[str, Optional[str]], *,
         direct: Sequence[str], forward: Mapping[str, str]) -> Route:
    """This host's machine name + each host's ssh alias -> which path to take (pure; both tables come from the caller, ⛔ this library knows no hosts)."""
    direct = tuple(direct)
    name = str(machine or "").strip()
    if not name:
        return Route(KIND_DIRECT, why="this host's machine name is unreadable -> connect directly as usual (unknown != no)")
    if name in direct:
        return Route(KIND_DIRECT, machine=name)
    if name in forward:
        via = forward[name]
        alias = str(fleet_ssh.get(via) or "").strip()
        if not alias:
            return Route(KIND_BLOCKED, machine=name, via=via,
                         why="host %s must forward via %s, but the machine inventory has no ssh alias for %s -- cannot forward" % (name, via, via))
        return Route(KIND_FORWARD, machine=name, via=via, ssh_alias=alias)
    return Route(KIND_BLOCKED, machine=name,
                 why="host %s is not on the direct-connect list (%s) and has no registered forward -- the server host's allowlist will drop its packets; run it on %s instead"
                     % (name, "/".join(direct), " / ".join(direct)))


def fixed(base_url: str) -> Route:
    """The caller gave an explicit address (a test fake / local loopback) -> connect to it, no machine check."""
    return Route(KIND_DIRECT, why="address specified by the caller", base_url=base_url)


def forward_url(local_port: int, base_url: str) -> str:
    """Replace host:port of the proxy URL with the local forward port, keeping the path (pure)."""
    u = urllib.parse.urlsplit(base_url)
    return urllib.parse.urlunsplit((u.scheme or "http", "127.0.0.1:%d" % int(local_port), u.path, u.query, ""))


#: The proxy's own health path (same as the server's `local_llm.serve.proxy`).
HEALTH_PATH = "/healthz"


def health_url(base_url: str) -> str:
    """The address used this time -> the same proxy's `/healthz` (pure)."""
    u = urllib.parse.urlsplit(base_url)
    return urllib.parse.urlunsplit((u.scheme or "http", u.netloc, HEALTH_PATH, "", ""))


def target_of(base_url: str) -> Tuple[str, int]:
    """The caller's configured proxy URL -> `(host, port)` (the forward's remote target; pure)."""
    u = urllib.parse.urlsplit(base_url)
    return (u.hostname or "", int(u.port or 80))


def forward_argv(ssh_alias: str, local_port: int, target: Tuple[str, int]) -> List[str]:
    """The command line that starts the forward (pure; see the module docstring for why each option is there)."""
    host, port = target
    return ["ssh", "-T",
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=%d" % CONNECT_TIMEOUT_S,
            "-o", "ExitOnForwardFailure=yes", "-o", "ControlMaster=no", "-o", "ControlPath=none",
            "-o", "ServerAliveInterval=%d" % SERVER_ALIVE_INTERVAL_S,
            "-o", "ServerAliveCountMax=%d" % SERVER_ALIVE_COUNT_MAX, "-o", "LogLevel=ERROR",
            "-L", "127.0.0.1:%d:%s:%d" % (int(local_port), host, int(port)),
            ssh_alias, "cat >/dev/null"]


def _bind_failed(stderr: str) -> bool:
    s = (stderr or "").lower()
    return "address already in use" in s or "cannot listen" in s or "bind" in s


# ── IO ───────────────────────────────────────────────────────────────────────
def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


@contextlib.contextmanager
def open_forward(ssh_alias: str, *, target: Tuple[str, int],
                 popen: Callable[..., "subprocess.Popen"] = subprocess.Popen,
                 ready_timeout_s: float = READY_TIMEOUT_S) -> Iterator[int]:
    """Open a local forward to `target` (proxy host, port) -> yield the local port; closed on leaving the with block. Cannot start -> `ForwardError`."""
    last = ""
    for _ in range(BIND_TRIES):
        port = free_port()
        proc = popen(forward_argv(ssh_alias, port, target), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                     stderr=subprocess.PIPE)
        try:
            ok, last = _wait_ready(proc, port, ready_timeout_s)
            if ok:
                yield port
                return
        finally:
            _close(proc)
        if not _bind_failed(last):
            break
    raise ForwardError(last or "forward did not start")


def _wait_ready(proc, port: int, timeout_s: float) -> Tuple[bool, str]:
    deadline = time.monotonic() + float(timeout_s)
    while True:
        rc = proc.poll()
        if rc is not None:
            err = ""
            try:
                err = (proc.stderr.read() or b"").decode("utf-8", "replace").strip()
            except Exception:  # noqa: BLE001
                pass
            return False, "ssh exited (rc=%s)%s" % (rc, ": " + err.splitlines()[-1][:200] if err else "")
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            return True, ""
        except OSError:
            pass
        if time.monotonic() >= deadline:
            return False, "forward not ready within %.0f seconds (ssh still connecting / auth failed?)" % timeout_s
        time.sleep(READY_POLL_S)


def _close(proc) -> None:
    """Close the forward: close stdin (remote cat reads EOF -> session ends) -> wait for it to exit -> still alive: terminate -> kill. ⛔ No orphans."""
    try:
        if proc.stdin:
            proc.stdin.close()
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.wait(timeout=CLOSE_WAIT_S)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    try:
        if proc.stderr:
            proc.stderr.close()
    except Exception:  # noqa: BLE001
        pass


@contextlib.contextmanager
def endpoint(route: Route, *, base_url: str,
             opener: Optional[Callable[..., "contextlib.AbstractContextManager[int]"]] = None) -> Iterator[Endpoint]:
    """Per `route`, where this call connects (`base_url` = the caller's configured proxy URL); for forward, the forward is open during the with block and closed on exit.
    ⛔ Never raises (forward cannot start -> failure). `opener(ssh_alias, target=…)` defaults to `open_forward`."""
    opener = opener or open_forward
    if route.kind == KIND_BLOCKED:
        yield Endpoint("", EP_BLOCKED, route.why)
        return
    if route.kind != KIND_FORWARD:
        yield Endpoint(route.base_url or base_url)
        return
    with contextlib.ExitStack() as stack:
        try:
            port = stack.enter_context(opener(route.ssh_alias, target=target_of(base_url)))
        except Exception as e:  # noqa: BLE001 -- ForwardError / ssh not installed …: all mean "cannot forward this time"
            yield Endpoint("", EP_FORWARD_FAILED,
                           "forwarding to the proxy via %s (ssh %s) failed to start: %s" % (route.via, route.ssh_alias, e), route.via)
            return
        yield Endpoint(forward_url(port, base_url), via=route.via)
