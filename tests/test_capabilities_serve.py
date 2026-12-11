# -*- coding: utf-8 -*-
"""`GET /v1/capabilities` (`serve/capabilities.py` + the proxy route): every **public fact** a caller needs, in one place.

- content comes from the model profile + engine profile (window, thinking field / levels, and vision follow the **engine profile**) + protocol constants;
- ⛔ no keys, no caller list, no allowlisted addresses, no local paths;
- answered without a key but still behind the source allowlist; never asks the engine, never records usage.
Expected values are hand-written (⛔ build()'s output is never used as the expectation).
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import local_llm  # noqa: E402
from helpers import deploy_dict, free_port, make_deploy  # noqa: E402
from local_llm.serve import capabilities as CAP  # noqa: E402
from local_llm.serve import deploycfg as D  # noqa: E402
from local_llm.serve import proxy as PX  # noqa: E402

KA = "alpha-key-" + "a" * 40

#: A deployment whose caller names / addresses are very "visible" (easy to search the answer for leaks).
DISTINCT = dict(lan_addr="10.77.0.9", allowed_peers={"peer-zeta": "10.77.0.5", "self": "10.77.0.9", "lo": "127.0.0.1"},
                callers={"caller-alpha": {"default_priority": "interactive", "max_pending": 2,
                                          "embed": {"input_types": ["document"], "default": "document", "max_pending": 1}},
                         "caller-beta-probe": {"default_priority": "background", "max_pending": 1, "probe": True}})


def test_build_reports_the_model_and_resident_profile_facts_by_hand(tmp_path):
    """Name the Break: window / thinking field / levels not taken from the model profile (hard-coded) / vision judged by the model instead of the engine profile -> red."""
    got = CAP.build(make_deploy(tmp_path))
    assert got["api_version"] == 1 and got["server_version"] == local_llm.__version__
    m = got["model"]
    assert (m["id"], m["context_window"], m["vision"], m["speculative"], m["engine_profile"]) == \
        ("qwen3.8-27b-8bit", 65536, True, True, "vlm-dflash2")
    assert m["thinking"] == {"switch_field": "enable_thinking", "effort_field": "reasoning_effort",
                             "efforts": ["low", "medium", "xhigh"], "effort_implies_on": True, "default_on": False,
                             "ignored_fields": ["chat_template_kwargs"]}
    assert len(m["caveats"]) == 3 and all(isinstance(c, str) and c for c in m["caveats"])
    assert got["priorities"] == ["interactive", "background", "batch"]
    assert (got["priority_header"], got["queue_budget_header"]) == ("X-Qwen-Priority", "X-Qwen-Max-Queue-S")
    assert got["queue_wait_max_s"] == {"interactive": 10.0, "background": 15.0, "batch": 30.0} and got["engine_slots"] == 1
    assert got["reasons"] == ["queue_full", "queue_timeout", "preempted", "restarting", "engine_down", "engine_cut",
                              "rate_limited", "search_failed", "search_inconclusive"]
    assert got["embed"] == {"model": "qwen3-embedding-0.6b", "dim": 1024, "mrl": True, "max_inputs": 32,
                            "max_chars": 16000, "max_tokens": 1024, "priorities": ["query", "batch"],
                            "priority_header": "X-Embed-Priority", "input_types": ["query", "document"]}
    json.dumps(got)                                                     # the whole thing is JSON-serializable


@pytest.mark.parametrize("profile, vision, speculative", [("dspark-dflash2", False, True), ("dspark-baseline", False, False),
                                                          ("vlm", True, False), ("vlm-dflash2", True, True)])
def test_vision_and_speculation_follow_the_engine_profile(tmp_path, profile, vision, speculative):
    """Same model, the mlx-dspark profile cannot see images (measured). Name the Break: vision taken as "can the model see" -> dspark profile claims vision -> red."""
    m = CAP.build(make_deploy(tmp_path, engine_profile=profile))["model"]
    assert (m["vision"], m["speculative"], m["engine_profile"]) == (vision, speculative, profile)


def test_no_embed_model_means_embed_is_null(tmp_path):
    d = deploy_dict()
    del d["embed_model"]
    assert CAP.build(D.parse(d, home=str(tmp_path)))["embed"] is None


def test_build_leaks_no_callers_addresses_keys_or_paths(tmp_path):
    """⛔ Public facts only. Name the Break: caller list / allowlist / key dir put into the capabilities answer -> anyone off the allowlist learns who uses it with one request -> red."""
    dep = make_deploy(tmp_path, **DISTINCT)
    text = json.dumps(CAP.build(dep), ensure_ascii=False)
    for secret_ish in ("caller-alpha", "caller-beta-probe", "peer-zeta", "10.77.0.5", "10.77.0.9", str(tmp_path),
                       "sha256", "testhost", "t-engine"):
        assert secret_ish not in text, secret_ish


# ═══════════ through the proxy ═══════════
def _serve(tmp_path, allowed=None):
    dep = make_deploy(tmp_path, **DISTINCT)
    settings = PX.Settings(deploy=dep, engine=("127.0.0.1", free_port()), engine_key="EK",   # nobody listens on the engine port
                           keyring=PX.KeyRing.static({"caller-alpha": KA}), usage_root=str(tmp_path / "usage"),
                           allowed=allowed)
    srv = PX.serve(settings, ("127.0.0.1", 0))
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return srv, settings


def _get(addr, path, headers=None):
    conn = http.client.HTTPConnection(*addr, timeout=10)
    conn.request("GET", path, headers=headers or {})
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    return r.status, raw


def test_capabilities_are_served_without_a_key_and_without_asking_the_engine(tmp_path):
    """Nobody on the engine port: capabilities still answer 200 (⛔ never asks the engine); answered with no key / a garbage key; not in the usage log.
    Name the Break: the capabilities path requires a key (401) / asks the engine (no answer when the engine is down) / records usage -> red."""
    srv, _settings = _serve(tmp_path)
    try:
        st, raw = _get(srv.server_address, "/v1/capabilities")
        assert st == 200
        j = json.loads(raw)
        assert j["model"]["context_window"] == 65536 and j["model"]["thinking"]["efforts"] == ["low", "medium", "xhigh"]
        assert j["model"]["vision"] is True and j["embed"]["dim"] == 1024
        st2, _ = _get(srv.server_address, "/v1/capabilities/", {"Authorization": "Bearer nonsense"})
        assert st2 == 200
    finally:
        srv.shutdown()
        srv.server_close()
    assert not os.path.exists(tmp_path / "usage" / "usage")


def test_capabilities_still_go_through_the_source_whitelist(tmp_path):
    """Name the Break: the capabilities path bypasses the source allowlist -> machines off the allowlist can probe the model / levels -> red."""
    srv, _settings = _serve(tmp_path, allowed=("10.77.0.5",))
    try:
        st, raw = _get(srv.server_address, "/v1/capabilities")
    finally:
        srv.shutdown()
        srv.server_close()
    assert st == 403 and b"context_window" not in raw
    denied = [json.loads(x) for d, _s, fs in os.walk(tmp_path / "usage" / "denied") for f in fs
              for x in open(os.path.join(d, f), encoding="utf-8") if x.strip()]
    assert [(r["path"], r["status"]) for r in denied] == [("/v1/capabilities", 403)]


def test_capabilities_url_points_at_the_proxy(tmp_path):
    assert make_deploy(tmp_path, **DISTINCT).capabilities_url() == "http://10.77.0.9:18080/v1/capabilities"
