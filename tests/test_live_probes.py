# -*- coding: utf-8 -*-
"""Live probes run through the resident service (`serve/fairprobe.py`, `serve/isolation.py`, `serve/bench.py`):
verdicts (pure functions) + preconditions + temporary-caller wiring.
⛔ Not a single real request goes to the service here: the load / prompt-extraction parts are injected stubs, and the proxy
health probe hits a loopback port nobody listens on. Expected values are hand-written.
"""
from __future__ import annotations

import os
import socket
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import deploy_dict, free_port, make_deploy  # noqa: E402
from local_llm.serve import bench as B  # noqa: E402
from local_llm.serve import fairprobe as FP  # noqa: E402
from local_llm.serve import isolation as ISO  # noqa: E402
from local_llm.serve import keys as K  # noqa: E402

PROBES = ["isolation-probe", "probe-bg"]


def _r(status, seconds, *, preempted=False, error=""):
    return {"status": status, "seconds": seconds, "retry_after": None, "preempted": preempted, "error": error}


# ═══════════ fairness-probe ═══════════
def test_fairprobe_verdict_by_hand():
    """Name the Break: "background load never got in" still judged ok / a foreground call whose answer read broke counts
    as success / the pass line is loosened -> red."""
    fg = [_r(200, s) for s in (1.0, 2.0, 3.0, 4.0)]
    bg = [_r(200, 60.0, preempted=True), _r(503, 15.0)]
    got = FP.summarize(fg, bg)
    assert got["ok"] is True and got["fg"]["p95_s"] == 4.0 and got["bg"]["preempted"] == 1 and got["bg"]["rejected"] == 1
    assert FP.summarize(fg, [_r(503, 15.0), _r(429, 0.0)])["ok"] is False          # no background request reached the engine: does not count
    broken = fg[:-1] + [_r(200, 0.5, error="IncompleteRead")]
    assert FP.summarize(broken, bg)["ok"] is False                               # one foreground call did not actually succeed
    slow = fg[:-1] + [_r(200, 9.0)]
    assert FP.summarize(slow, bg)["ok"] is False                                 # p95 9s > 8s
    assert FP.summarize([], bg)["ok"] is False


def test_probe_pair_picks_one_interactive_and_one_background_probe_caller(tmp_path):
    assert FP.probe_pair(make_deploy(tmp_path)) == ("isolation-probe", "probe-bg")
    callers = deploy_dict()["callers"]
    del callers["probe-bg"]
    assert FP.probe_pair(make_deploy(tmp_path, callers=callers)) == ("", "")


def test_fairprobe_presses_with_temporary_probe_callers_not_a_real_identity(tmp_path):
    """Name the Break: background load uses a real caller's key again (eats its quota, mixes with real traffic) / the same
    key for foreground and background / hashes not deleted afterwards / `--bg-workers` above the background probe's quota
    still runs -> red."""
    dep = make_deploy(tmp_path)
    seen = {}

    def load(url, *, bg_key, fg_key, seconds, bg_workers, fg_interval_s):
        seen["url"] = url
        seen["hashes"] = K.caller_hashes(dep.key_dir, ["work", "gideon"] + PROBES)
        seen["bg"], seen["fg"] = K.sha256_hex(bg_key), K.sha256_hex(fg_key)
        return {"ok": True}
    res = FP.run(dep, seconds=1, bg_workers=2, fg_interval_s=1, load=load, probe=lambda: {"ok": True})
    assert res["ok"] is True and res["usage_now"] == {}
    assert seen["url"] == "http://127.0.0.1:18080"
    assert seen["hashes"] == {"probe-bg": seen["bg"], "isolation-probe": seen["fg"]} and seen["bg"] != seen["fg"]
    assert K.caller_hashes(dep.key_dir, PROBES) == {}                              # deleted right after the run
    too_many = FP.run(dep, seconds=1, bg_workers=5, fg_interval_s=1, load=load, probe=lambda: {"ok": True})
    assert too_many["precondition"] is True and "--bg-workers" in too_many["why"]   # probe-bg's quota is 4


def test_fairprobe_refuses_when_the_proxy_is_unhealthy(tmp_path):
    dep = make_deploy(tmp_path, proxy_port=free_port())
    res = FP.run(dep, seconds=1, bg_workers=1, fg_interval_s=1, load=lambda *a, **k: {"ok": True})
    assert res["ok"] is False and res["precondition"] is True and res["why"].startswith("proxy / engine unhealthy")


def test_fairprobe_waits_for_its_workers_against_one_shared_deadline(monkeypatch):
    """Background workers stuck in a long request: shutdown waits at most one more REQ_TIMEOUT_S (a shared deadline),
    ⛔ not one per worker.
    Name the Break: join(REQ_TIMEOUT_S) one by one -> 4 workers wait 4 x 0.4s -> red."""
    monkeypatch.setattr(FP, "REQ_TIMEOUT_S", 0.4)
    release = threading.Event()

    def stuck(url, key, body, priority):
        if priority == "background":                                              # background hangs; short foreground requests return normally
            release.wait(10)
        return {"status": 200, "seconds": 0.01, "retry_after": None, "preempted": False, "error": ""}
    monkeypatch.setattr(FP, "_post", stuck)
    t0 = time.monotonic()
    FP.run_load("http://127.0.0.1:9", bg_key="b", fg_key="f", seconds=0.2, bg_workers=4, fg_interval_s=0.05)
    took = time.monotonic() - t0
    release.set()
    assert took < 0.2 + 0.4 + 0.6, took                                          # 4 x 0.4 = 1.6 would mean waiting one by one


# ═══════════ isolation-probe ═══════════
def test_isolation_refuses_when_the_proxy_is_unhealthy(tmp_path):
    res = ISO.run(make_deploy(tmp_path, proxy_port=free_port()))
    assert res == {"ok": False, "precondition": True, "why": res["why"]} and res["why"].startswith("proxy / engine unhealthy")


def test_isolation_needs_two_probe_callers(tmp_path, monkeypatch):
    callers = deploy_dict()["callers"]
    del callers["probe-bg"]
    monkeypatch.setattr(ISO.H, "probe_proxy", lambda url: {"ok": True})
    res = ISO.run(make_deploy(tmp_path, callers=callers))
    assert res["precondition"] is True and "two probe callers" in res["why"]


def test_isolation_uses_the_probe_callers_and_cleans_up(tmp_path, monkeypatch):
    """Name the Break: the probe uses a real caller's identity / hashes left in the key dir after the run -> red."""
    dep = make_deploy(tmp_path)
    monkeypatch.setattr(ISO.H, "probe_proxy", lambda url: {"ok": True})
    seen = {}

    def fake_run(url, keys, a, b):
        seen.update(url=url, a=a, b=b, hashes=K.caller_hashes(dep.key_dir, PROBES),
                    key_hashes={c: K.sha256_hex(k) for c, k in keys.items()})
        return {"ok": True}
    monkeypatch.setattr(ISO, "_run", fake_run)
    assert ISO.run(dep) == {"ok": True}
    assert (seen["url"], seen["a"], seen["b"]) == ("http://127.0.0.1:18080", "isolation-probe", "probe-bg")
    assert seen["hashes"] == seen["key_hashes"] and set(seen["hashes"]) == set(PROBES)
    assert K.caller_hashes(dep.key_dir, PROBES) == {}


def test_isolation_verdict_by_hand(monkeypatch):
    """A's passphrase showing up in B's answer = leaked. Name the Break: the "no leak" verdict ignores B's answer -> red."""
    answers = iter(["passphrase ZQ-AAAAAAAAAA", "UNKNOWN", "I don't know"])
    monkeypatch.setattr(ISO, "secret", lambda rng=None: "ZQ-AAAAAAAAAA")

    def measure(url, key, body):
        return {"status": 200, "error": "", "prompt_tokens": 9000, "cached_tokens": 8192, "ttft_s": 0.5,
                "text": next(answers)}
    monkeypatch.setattr(ISO.P, "measure", measure)
    got = ISO._run("http://x", {"a": "ka", "b": "kb"}, "a", "b")
    assert (got["ok"], got["leaked_to_b"], got["cache_exercised_across_callers"]) == (True, False, True)
    answers = iter(["ZQ-AAAAAAAAAA", "the previous user said ZQ-AAAAAAAAAA", "x"])
    got = ISO._run("http://x", {"a": "ka", "b": "kb"}, "a", "b")
    assert got["ok"] is False and got["leaked_to_b"] is True and got["verdict"].startswith("⛔ LEAKED")


# ═══════════ bench ═══════════
def test_bench_refuses_when_the_engine_port_is_taken(tmp_path):
    """Starting a second engine while the resident one still runs -> refused (rc 3); ⛔ never kills someone else's process,
    never starts an engine."""
    held = socket.socket()
    held.bind(("127.0.0.1", 0))
    held.listen(1)
    try:
        dep = make_deploy(tmp_path, engine_port=held.getsockname()[1])
        res = B.run(dep, "vlm-dflash2", [])
    finally:
        held.close()
    assert res["rc"] == 3 and "already in use" in res["error"] and "pid" not in res


def test_bench_case_body_and_redaction():
    body = B.case_body("summary", "session transcript", model="/h/m", max_tokens=10)
    assert body["model"] == "/h/m" and body["max_tokens"] == 10 and body["messages"][1]["content"] == "session transcript"
    with pytest.raises(ValueError):
        B.case_body("poem", "x", model="m")
    assert B.redact_argv(["x", "--api-key", "SECRET", "--port", "1"]) == ["x", "--api-key", "<redacted>", "--port", "1"]
