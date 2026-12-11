# -*- coding: utf-8 -*-
"""Locks for pitfall cards (server side), each matching a `docs/pitfalls/<topic>.md`:

- `proxy-listens-on-the-lan-address-only.md`: the proxy only listens on the deploy config's LAN address; the host itself cannot reach `127.0.0.1:<proxy port>`
  (measured 2026-10-25) => the proxy binds `lan_addr` and every address it hands out is `lan_addr`; the engine is the one that listens only on loopback.
- `cancel-vs-result-needs-the-setter-in-the-same-lock.md`: preemption (the scheduler thread flips "preempted") and "register the engine-disconnect callback" (forwarding thread)
  must be under the same lock -- with preemption injected line by line, a preemption before any line must disconnect **exactly** once (zero = the preempted request keeps burning the engine).
- `qwen-reads-repeated-digits-one-short.md`: pitfalls measured into a model profile (misreading repeated digits in images, unreliable counting, same request same output) must reach
  callers verbatim via `/v1/capabilities`.

Expectations hand-written; no real services (the proxy's `serve` is replaced by a stub that records the bind address and never really binds 10.0.0.9).
"""
from __future__ import annotations

import inspect
import os
import sys
import threading

_T = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_T), "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from helpers import make_deploy  # noqa: E402
from local_llm.client import capabilities as CCAPS  # noqa: E402
from local_llm.serve import capabilities as CAP  # noqa: E402
from local_llm.serve import config as C  # noqa: E402
from local_llm.serve import proxy as PX  # noqa: E402
from local_llm.serve import sched as S  # noqa: E402

LAN = "10.0.0.9"


def test_proxy_binds_only_the_lan_address_and_advertises_it(tmp_path, monkeypatch):
    """Name the Break: the proxy rebinds to 0.0.0.0 / 127.0.0.1 (a local caller copying 127.0.0.1 works, another machine does not; or the LAN cannot connect) -> red;
    any handed-out address (base / healthz / capabilities / embeddings) is loopback -> red; the engine no longer listens on loopback only -> red."""
    d = make_deploy(tmp_path, lan_addr=LAN, allowed_peers={"friday": LAN, "server": "10.0.0.6"})
    bound = []

    def fake_serve(settings, bind):
        bound.append(bind)
        raise OSError("test: no real bind")
    monkeypatch.setattr(PX, "serve", fake_serve)
    assert PX.main(d) == 3
    assert bound == [(LAN, 18080)]
    assert d.base_url() == "http://10.0.0.9:18080/v1" and d.health_url() == "http://10.0.0.9:18080/healthz"
    assert d.capabilities_url() == "http://10.0.0.9:18080/v1/capabilities"
    assert d.embed_url() == "http://10.0.0.9:18080/v1/embeddings"
    assert C.ENGINE_HOST == "127.0.0.1" and d.engine_url() == "http://127.0.0.1:18081"


def _set_cancel_body_lines():
    lines, first = inspect.getsourcelines(S.Ticket.set_cancel)
    return range(first + 1, first + len(lines))


def _race(line_no):
    """Preempt this ticket from another thread **before** line `line_no` of `Ticket.set_cancel` runs -> `(disconnect count, whether this line was injected)`.
    If the preempting thread cannot get the lock (the registrant holds it), let it block while the registrant proceeds, and reap it at the end."""
    t = S.Ticket(1, "work", C.PRIORITY_BACKGROUND, True, 0.0)
    cuts, started = [], []
    code = S.Ticket.set_cancel.__code__

    def local(frame, event, arg):
        if event == "line" and frame.f_lineno == line_no and not started:
            th = threading.Thread(target=t._preempt, daemon=True)  # noqa: SLF001 -- this is exactly what scheduler preemption calls
            started.append(th)
            th.start()
            th.join(0.2)
        return local

    def tracer(frame, event, arg):
        return local if frame.f_code is code else None
    prev = sys.gettrace()
    sys.settrace(tracer)
    try:
        t.set_cancel(lambda: cuts.append(1))
    finally:
        sys.settrace(prev)
    for th in started:
        th.join(5)
        assert not th.is_alive()
    assert t.preempted == bool(started)
    return len(cuts), bool(started)


def test_preempt_racing_the_cutter_registration_cuts_exactly_once():
    """Name the Break: `set_cancel` first reads "preempted?" and registers the callback outside the lock (or the read and the registration are not under the preemption lock) -> preempted between read and registration:
    the preemptor sees no callback and the registrant thinks it was not preempted -> zero disconnects (the preempted background request keeps computing on the engine, the interactive tier waits) -> red."""
    injected = 0
    for ln in _set_cancel_body_lines():
        n, hit = _race(ln)
        if hit:
            injected += 1
            assert n == 1, "preempted before line %d: disconnected %d times" % (ln, n)
        else:
            assert n == 0
    assert injected >= 3                                    # really injected line by line (guards against the function body changing and injection collapsing)


def test_model_caveats_reach_callers_through_capabilities(tmp_path):
    """Name the Break: the capabilities endpoint drops caveats / the client drops them when parsing / any measured pitfall removed from the profile -> red."""
    got = CAP.build(make_deploy(tmp_path))["model"]["caveats"]
    parsed = CCAPS.parse(CAP.build(make_deploy(tmp_path))).caveats
    assert tuple(got) == parsed and len(parsed) == 3
    for must in ("repeated digits", "Counting", "seed"):
        assert sum(must in c for c in parsed) == 1, must
